"""Views for speaker wallets and gifts."""

import uuid
from datetime import timedelta
from decimal import Decimal

from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from base.pagination import paginate_api_view
from gifts.choices import GiftPaymentMethodChoices, GiftStatusChoices
from gifts.models import SpeakerGift, SpeakerWallet
from gifts.serializers import (
    SpeakerGiftSerializer,
    SpeakerWalletSerializer,
    SpeakerWalletUpdateSerializer,
    StellarGiftIntentSerializer,
    StellarGiftVerifySerializer,
)
from gifts.services.anchor import (
    ANCHOR_FAILED_STATUSES,
    AnchorError,
    forward_to_speaker,
    get_deposit,
    get_relay_keypair,
    is_mobile_money_enabled,
    start_deposit,
)
from gifts.services.stellar import (
    HorizonUnavailableError,
    PaymentVerificationError,
    fetch_account_status,
    find_payment_by_memo,
    get_horizon_url,
    get_network,
    get_network_passphrase,
    get_usdc_issuer,
    verify_payment_transaction,
)
from profiles.models.speaker_models import (
    SpeakerExperiences,
    SpeakerProfile,
    get_speaker_profile,
)

ZERO_BALANCES = {"XLM": "0.0000000", "USDC": "0.0000000"}
# How long a cached "not ready" wallet status is trusted before re-checking
# Horizon from public endpoints.
WALLET_STATUS_MAX_AGE = timedelta(minutes=5)
# A relay forward that has been "processing" this long without a matching
# on-chain payment is assumed to have failed and may be retried.
FORWARD_STALE_AFTER = timedelta(minutes=2)
SMALLEST_AMOUNT = Decimal("0.0000001")


def _get_speaker_by_slug_or_id(identifier: str) -> SpeakerProfile | None:
    """Resolve a SpeakerProfile by slug or UUID string."""
    try:
        val = uuid.UUID(identifier)
        return SpeakerProfile.objects.filter(Q(slug=identifier) | Q(id=val)).first()
    except (ValueError, AttributeError):
        return SpeakerProfile.objects.filter(slug=identifier).first()


def _refresh_wallet_status(wallet: SpeakerWallet) -> dict | None:
    """Refresh funding/trustline flags from Horizon; return balances or None."""
    try:
        horizon_status = fetch_account_status(wallet.public_key)
    except HorizonUnavailableError:
        return None
    wallet.is_funded = horizon_status["is_funded"]
    wallet.usdc_trustline_enabled = horizon_status["usdc_trustline_enabled"]
    wallet.verified_at = timezone.now()
    wallet.save(
        update_fields=[
            "is_funded",
            "usdc_trustline_enabled",
            "verified_at",
            "updated_at",
        ]
    )
    return horizon_status["balances"]


def _wallet_needs_refresh(wallet: SpeakerWallet) -> bool:
    """Return True if a not-ready wallet's cached status is stale."""
    if wallet.is_funded and wallet.usdc_trustline_enabled:
        return False
    if not wallet.verified_at:
        return True
    return timezone.now() - wallet.verified_at > WALLET_STATUS_MAX_AGE


def _gift_destination(gift: SpeakerGift) -> str | None:
    """Return the address the sender was told to pay for this gift."""
    if gift.destination:
        return gift.destination
    wallet = getattr(gift.speaker, "stellar_wallet", None)
    return wallet.public_key if wallet else None


def _gift_is_expired(gift: SpeakerGift) -> bool:
    """Return True if a pending gift intent is older than the configured TTL."""
    ttl = timedelta(hours=getattr(settings, "STELLAR_GIFT_INTENT_TTL_HOURS", 24))
    return timezone.now() - gift.created_at > ttl


def _check_wallet_can_receive(speaker, asset_code: str):
    """Return (wallet, error Response or None) for a new gift intent."""
    wallet = getattr(speaker, "stellar_wallet", None)
    if not wallet:
        return None, Response(
            {"detail": "This speaker has not set up a gift wallet yet."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Use live Horizon state when reachable; fall back to cached flags.
    _refresh_wallet_status(wallet)

    if not wallet.is_funded:
        return None, Response(
            {
                "detail": "This speaker's Stellar wallet is not activated yet, "
                "so it cannot receive payments."
            },
            status=status.HTTP_400_BAD_REQUEST,
        )
    if asset_code == "USDC" and not wallet.usdc_trustline_enabled:
        return None, Response(
            {"detail": "Speaker wallet is not yet enabled for USDC gifts."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return wallet, None


def _complete_gift(gift_id, verified: dict) -> tuple[SpeakerGift | None, str | None]:
    """Atomically mark a gift completed; return (gift, error_message)."""
    try:
        with transaction.atomic():
            gift = SpeakerGift.objects.select_for_update().get(pk=gift_id)
            if gift.status == GiftStatusChoices.COMPLETED:
                if gift.tx_hash == verified["tx_hash"]:
                    return gift, None
                return None, "This gift has already been completed."
            if (
                SpeakerGift.objects.filter(tx_hash=verified["tx_hash"])
                .exclude(pk=gift.pk)
                .exists()
            ):
                return None, "This transaction has already been claimed."
            gift.tx_hash = verified["tx_hash"]
            gift.amount = verified["amount"]
            gift.status = GiftStatusChoices.COMPLETED
            gift.save(update_fields=["tx_hash", "amount", "status", "updated_at"])
            return gift, None
    except IntegrityError:
        return None, "This transaction has already been claimed."


def _set_status(gift_id, new_status, only_from: tuple) -> bool:
    """Atomically move a gift to new_status if it is currently in only_from."""
    with transaction.atomic():
        gift = SpeakerGift.objects.select_for_update().get(pk=gift_id)
        if gift.status not in only_from:
            return False
        gift.status = new_status
        gift.save(update_fields=["status", "updated_at"])
        return True


def _advance_anchor_gift(gift: SpeakerGift) -> SpeakerGift:
    """Move a mobile-money gift forward: anchor deposit -> relay -> speaker."""
    relay = get_relay_keypair()
    if relay is None or not gift.destination or not gift.external_ref:
        return gift

    # 1. Already forwarded? Look for the relay's payment carrying this memo.
    #    This makes retries safe after timeouts or crashes mid-forward.
    try:
        forwarded = find_payment_by_memo(
            destination=gift.destination,
            memo=gift.memo,
            asset_code=gift.asset_code,
            min_amount=SMALLEST_AMOUNT,
            source=relay.public_key,
        )
    except HorizonUnavailableError:
        return gift
    if forwarded:
        completed, _ = _complete_gift(gift.pk, forwarded)
        return completed or gift

    if (
        gift.status == GiftStatusChoices.PROCESSING
        and timezone.now() - gift.updated_at < FORWARD_STALE_AFTER
    ):
        return gift  # another request is forwarding right now

    # 2. Has the anchor delivered the deposit to the relay?
    try:
        record = get_deposit(gift.external_ref)
    except AnchorError:
        return gift
    anchor_status = record.get("status")
    if anchor_status in ANCHOR_FAILED_STATUSES:
        _set_status(
            gift.pk,
            GiftStatusChoices.FAILED,
            (GiftStatusChoices.PENDING, GiftStatusChoices.PROCESSING),
        )
        gift.refresh_from_db()
        return gift
    if anchor_status != "completed":
        if _gift_is_expired(gift):
            _set_status(gift.pk, GiftStatusChoices.FAILED, (GiftStatusChoices.PENDING,))
            gift.refresh_from_db()
        return gift

    try:
        amount = Decimal(str(record.get("amount_out") or gift.amount))
    except ArithmeticError:
        amount = gift.amount

    # 3. Claim the forward so only one request sends the payment.
    if not _set_status(
        gift.pk,
        GiftStatusChoices.PROCESSING,
        (GiftStatusChoices.PENDING, GiftStatusChoices.PROCESSING),
    ):
        gift.refresh_from_db()
        return gift

    try:
        tx_hash = forward_to_speaker(
            destination=gift.destination,
            asset_code=gift.asset_code,
            amount=amount,
            memo=gift.memo,
        )
    except AnchorError:
        # Definitively rejected by Stellar; release so a later poll can retry.
        _set_status(gift.pk, GiftStatusChoices.PENDING, (GiftStatusChoices.PROCESSING,))
        gift.refresh_from_db()
        return gift
    except HorizonUnavailableError:
        # Unknown outcome: stay "processing"; the memo lookup resolves it.
        gift.refresh_from_db()
        return gift

    completed, _ = _complete_gift(gift.pk, {"tx_hash": tx_hash, "amount": amount})
    return completed or gift


class SpeakerWalletView(APIView):
    """Manage the authenticated speaker's Stellar wallet."""

    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Gifts"], responses={200: SpeakerWalletSerializer})
    def get(self, request):
        """Return the speaker's linked wallet and live Horizon balances."""
        speaker = get_speaker_profile(request.user)
        if not speaker:
            return Response(
                {"detail": "Speaker profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        wallet = getattr(speaker, "stellar_wallet", None)
        if not wallet:
            return Response(
                {
                    "wallet": None,
                    "balances": dict(ZERO_BALANCES),
                    "network": get_network(),
                },
                status=status.HTTP_200_OK,
            )

        balances = _refresh_wallet_status(wallet) or dict(ZERO_BALANCES)
        data = SpeakerWalletSerializer(wallet).data
        data["balances"] = balances
        data["network"] = get_network()
        return Response(data, status=status.HTTP_200_OK)

    @extend_schema(
        tags=["Gifts"],
        request=SpeakerWalletUpdateSerializer,
        responses={200: SpeakerWalletSerializer},
    )
    def put(self, request):
        """Link or update the authenticated speaker's Stellar public key."""
        speaker = get_speaker_profile(request.user)
        if not speaker:
            return Response(
                {"detail": "Speaker profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        serializer = SpeakerWalletUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        public_key = serializer.validated_data["public_key"]

        existing_owner = (
            SpeakerWallet.objects.filter(public_key=public_key)
            .exclude(speaker=speaker)
            .exists()
        )
        if existing_owner:
            return Response(
                {
                    "public_key": [
                        "This Stellar address is already linked to another speaker."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        is_funded = False
        usdc_trustline_enabled = False
        balances = dict(ZERO_BALANCES)
        verified_at = None

        try:
            horizon_status = fetch_account_status(public_key)
            is_funded = horizon_status["is_funded"]
            usdc_trustline_enabled = horizon_status["usdc_trustline_enabled"]
            balances = horizon_status["balances"]
            verified_at = timezone.now()
        except HorizonUnavailableError:
            pass

        try:
            wallet, _created = SpeakerWallet.objects.update_or_create(
                speaker=speaker,
                defaults={
                    "public_key": public_key,
                    "is_funded": is_funded,
                    "usdc_trustline_enabled": usdc_trustline_enabled,
                    "verified_at": verified_at,
                },
            )
        except IntegrityError:
            return Response(
                {
                    "public_key": [
                        "This Stellar address is already linked to another speaker."
                    ]
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        data = SpeakerWalletSerializer(wallet).data
        data["balances"] = balances
        data["network"] = get_network()
        return Response(data, status=status.HTTP_200_OK)


class SpeakerGiftOptionsView(APIView):
    """Public: tell the profile page whether (and how) a speaker accepts gifts."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "gift_status"

    @extend_schema(tags=["Gifts"])
    def get(self, request, identifier):
        """Return which assets the speaker's wallet can currently receive."""
        speaker = _get_speaker_by_slug_or_id(identifier)
        if not speaker:
            return Response(
                {"detail": "Speaker not found."}, status=status.HTTP_404_NOT_FOUND
            )

        wallet = getattr(speaker, "stellar_wallet", None)
        if wallet and _wallet_needs_refresh(wallet):
            _refresh_wallet_status(wallet)

        is_funded = bool(wallet and wallet.is_funded)
        return Response(
            {
                "accepts_gifts": is_funded,
                "accepts_xlm": is_funded,
                "accepts_usdc": bool(is_funded and wallet.usdc_trustline_enabled),
                "accepts_mobile_money": bool(is_funded and is_mobile_money_enabled()),
                "network": get_network(),
            },
            status=status.HTTP_200_OK,
        )


class StellarGiftIntentView(APIView):
    """Create a pending direct Stellar gift intent for a speaker."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "gift_intent"

    @extend_schema(tags=["Gifts"], request=StellarGiftIntentSerializer)
    def post(self, request):
        """Create a pending gift and return Stellar payment instructions."""
        serializer = StellarGiftIntentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        speaker = _get_speaker_by_slug_or_id(validated["speaker_slug"])
        if not speaker:
            return Response(
                {"detail": "Speaker not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        asset_code = validated["asset_code"]
        wallet, error = _check_wallet_can_receive(speaker, asset_code)
        if error:
            return error

        talk = None
        talk_id = validated.get("talk_id")
        if talk_id:
            talk = get_object_or_404(SpeakerExperiences, pk=talk_id, speaker=speaker)

        gift = SpeakerGift.objects.create(
            speaker=speaker,
            talk=talk,
            sender_user=request.user if request.user.is_authenticated else None,
            sender_name=validated.get("sender_name") or "Anonymous",
            message=validated.get("message", ""),
            payment_method=GiftPaymentMethodChoices.STELLAR_DIRECT,
            asset_code=asset_code,
            amount=validated["amount"],
            destination=wallet.public_key,
            status=GiftStatusChoices.PENDING,
        )

        return Response(
            {
                "gift_id": str(gift.id),
                "destination": gift.destination,
                "asset_code": gift.asset_code,
                "asset_issuer": get_usdc_issuer()
                if gift.asset_code == "USDC"
                else None,
                "amount": str(gift.amount),
                "memo": gift.memo,
                "network": get_network(),
                "network_passphrase": get_network_passphrase(),
                "horizon_url": get_horizon_url(),
            },
            status=status.HTTP_201_CREATED,
        )


class MobileMoneyGiftIntentView(APIView):
    """Start a mobile-money gift through the configured SEP-24 anchor."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "gift_intent"

    @extend_schema(tags=["Gifts"], request=StellarGiftIntentSerializer)
    def post(self, request):
        """Open an anchor deposit and return its hosted page URL."""
        if not is_mobile_money_enabled():
            return Response(
                {"detail": "Mobile money gifts are not available right now."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = StellarGiftIntentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        validated = serializer.validated_data

        speaker = _get_speaker_by_slug_or_id(validated["speaker_slug"])
        if not speaker:
            return Response(
                {"detail": "Speaker not found."}, status=status.HTTP_404_NOT_FOUND
            )

        asset_code = validated["asset_code"]
        wallet, error = _check_wallet_can_receive(speaker, asset_code)
        if error:
            return error

        talk = None
        if validated.get("talk_id"):
            talk = get_object_or_404(
                SpeakerExperiences, pk=validated["talk_id"], speaker=speaker
            )

        try:
            deposit = start_deposit(asset_code, validated["amount"])
        except AnchorError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        gift = SpeakerGift.objects.create(
            speaker=speaker,
            talk=talk,
            sender_user=request.user if request.user.is_authenticated else None,
            sender_name=validated.get("sender_name") or "Anonymous",
            message=validated.get("message", ""),
            payment_method=GiftPaymentMethodChoices.ANCHOR_SEP24,
            asset_code=asset_code,
            amount=validated["amount"],
            destination=wallet.public_key,
            external_ref=deposit["id"],
            status=GiftStatusChoices.PENDING,
        )
        return Response(
            {
                "gift_id": str(gift.id),
                "interactive_url": deposit["url"],
                "asset_code": gift.asset_code,
                "amount": str(gift.amount),
                "memo": gift.memo,
                "network": get_network(),
                "test_mode": get_network() == "testnet",
            },
            status=status.HTTP_201_CREATED,
        )


class StellarGiftVerifyView(APIView):
    """Verify a submitted Stellar transaction hash against Horizon."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "gift_verify"

    @extend_schema(
        tags=["Gifts"],
        request=StellarGiftVerifySerializer,
        responses={200: SpeakerGiftSerializer},
    )
    def post(self, request):
        """Confirm on-chain payment and mark the gift completed."""
        serializer = StellarGiftVerifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        gift_id = serializer.validated_data["gift_id"]
        tx_hash = serializer.validated_data["tx_hash"]

        gift = get_object_or_404(SpeakerGift, pk=gift_id)

        if gift.payment_method == GiftPaymentMethodChoices.ANCHOR_SEP24:
            return Response(
                {"detail": "Mobile money gifts are confirmed automatically."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if gift.status == GiftStatusChoices.COMPLETED:
            if gift.tx_hash == tx_hash:
                return Response(
                    SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK
                )
            return Response(
                {"detail": "This gift has already been completed."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if SpeakerGift.objects.filter(tx_hash=tx_hash).exclude(pk=gift.pk).exists():
            return Response(
                {"tx_hash": ["This transaction has already been claimed."]},
                status=status.HTTP_400_BAD_REQUEST,
            )

        destination = _gift_destination(gift)
        if not destination:
            return Response(
                {"detail": "Speaker wallet not found."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            verified = verify_payment_transaction(
                tx_hash=tx_hash,
                destination=destination,
                asset_code=gift.asset_code,
                min_amount=gift.amount,
                expected_memo=gift.memo,
            )
        except PaymentVerificationError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except HorizonUnavailableError as exc:
            return Response(
                {"detail": str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE
            )

        completed, error = _complete_gift(gift.pk, verified)
        if error:
            return Response({"detail": error}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            SpeakerGiftSerializer(completed).data, status=status.HTTP_200_OK
        )


class StellarGiftStatusView(APIView):
    """Poll Horizon by memo to auto-confirm a pending Stellar gift."""

    permission_classes = [AllowAny]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "gift_status"

    @extend_schema(tags=["Gifts"], responses={200: SpeakerGiftSerializer})
    def get(self, request, gift_id):
        """Return gift status, auto-completing if found on Stellar Horizon."""
        gift = get_object_or_404(SpeakerGift, pk=gift_id)

        if gift.payment_method == GiftPaymentMethodChoices.ANCHOR_SEP24:
            if gift.status in (
                GiftStatusChoices.PENDING,
                GiftStatusChoices.PROCESSING,
            ):
                gift = _advance_anchor_gift(gift)
            return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)

        if gift.status != GiftStatusChoices.PENDING:
            return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)

        if _gift_is_expired(gift):
            gift.status = GiftStatusChoices.FAILED
            gift.save(update_fields=["status", "updated_at"])
            return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)

        destination = _gift_destination(gift)
        if not destination:
            return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)

        try:
            verified = find_payment_by_memo(
                destination=destination,
                memo=gift.memo,
                asset_code=gift.asset_code,
                min_amount=gift.amount,
            )
        except HorizonUnavailableError:
            return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)

        if verified:
            completed, _error = _complete_gift(gift.pk, verified)
            if completed:
                gift = completed

        return Response(SpeakerGiftSerializer(gift).data, status=status.HTTP_200_OK)


class SpeakerGiftListView(APIView):
    """List completed gifts received by the authenticated speaker."""

    permission_classes = [IsAuthenticated]

    @extend_schema(tags=["Gifts"], responses={200: SpeakerGiftSerializer(many=True)})
    def get(self, request):
        """Return paginated completed gifts and asset totals for the speaker."""
        speaker = get_speaker_profile(request.user)
        if not speaker:
            return Response(
                {"detail": "Speaker profile not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        gifts = SpeakerGift.objects.filter(
            speaker=speaker, status=GiftStatusChoices.COMPLETED
        ).select_related("talk")
        response = paginate_api_view(request, gifts, SpeakerGiftSerializer)

        totals = (
            gifts.values("asset_code")
            .annotate(total=Sum("amount"))
            .order_by("asset_code")
        )
        summary = {"USDC": "0.0000000", "XLM": "0.0000000"}
        for row in totals:
            total_val = row["total"] or Decimal("0")
            summary[row["asset_code"]] = f"{total_val:.7f}"

        response.data["summary"] = summary
        return response
