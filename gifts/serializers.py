"""Serializers for speaker wallets and gifts."""

from decimal import Decimal

from rest_framework import serializers

from gifts.choices import GiftAssetChoices
from gifts.models import SpeakerGift, SpeakerWallet
from gifts.services.stellar import is_valid_stellar_public_key


class SpeakerWalletSerializer(serializers.ModelSerializer):
    """Serializer for a speaker's Stellar wallet."""

    class Meta:
        """Meta options for SpeakerWalletSerializer."""

        model = SpeakerWallet
        fields = [
            "id",
            "public_key",
            "wallet_provider",
            "is_funded",
            "usdc_trustline_enabled",
            "verified_at",
            "created_at",
            "updated_at",
        ]
        read_only_fields = [
            "id",
            "wallet_provider",
            "is_funded",
            "usdc_trustline_enabled",
            "verified_at",
            "created_at",
            "updated_at",
        ]


class SpeakerWalletUpdateSerializer(serializers.Serializer):
    """Validate a Stellar public key submitted by a speaker."""

    public_key = serializers.CharField(max_length=56)

    def validate_public_key(self, value: str) -> str:
        """Normalize and validate Stellar G... Ed25519 public key."""
        cleaned = value.strip()
        if not is_valid_stellar_public_key(cleaned):
            raise serializers.ValidationError(
                "Enter a valid Stellar public address starting with 'G'."
            )
        return cleaned


class StellarGiftIntentSerializer(serializers.Serializer):
    """Input serializer for creating a direct Stellar gift intent."""

    speaker_slug = serializers.CharField(max_length=255)
    talk_id = serializers.UUIDField(required=False, allow_null=True)
    asset_code = serializers.ChoiceField(
        choices=GiftAssetChoices.choices,
        default=GiftAssetChoices.USDC,
    )
    amount = serializers.DecimalField(
        max_digits=18,
        decimal_places=7,
        min_value=Decimal("0.01"),
    )
    sender_name = serializers.CharField(
        max_length=120, required=False, allow_blank=True, default=""
    )
    message = serializers.CharField(
        max_length=1000, required=False, allow_blank=True, default=""
    )


class StellarGiftVerifySerializer(serializers.Serializer):
    """Input serializer for verifying a Stellar gift transaction hash."""

    gift_id = serializers.UUIDField()
    tx_hash = serializers.CharField(min_length=64, max_length=64)

    def validate_tx_hash(self, value: str) -> str:
        """Normalize transaction hash to lowercase hex."""
        cleaned = value.strip().lower()
        try:
            int(cleaned, 16)
        except ValueError as exc:
            raise serializers.ValidationError(
                "Transaction hash must be a 64-character hex string."
            ) from exc
        return cleaned


class SpeakerGiftSerializer(serializers.ModelSerializer):
    """Serializer for speaker gift records."""

    memo = serializers.CharField(read_only=True)
    talk_topic = serializers.CharField(
        source="talk.topic", read_only=True, default=None
    )

    class Meta:
        """Meta options for SpeakerGiftSerializer."""

        model = SpeakerGift
        fields = [
            "id",
            "speaker",
            "talk",
            "talk_topic",
            "sender_name",
            "message",
            "payment_method",
            "asset_code",
            "amount",
            "fiat_amount",
            "fiat_currency",
            "tx_hash",
            "memo",
            "status",
            "created_at",
        ]
        read_only_fields = fields
