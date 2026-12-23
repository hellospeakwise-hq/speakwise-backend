"""Tests for speaker wallets and Stellar gifts."""

from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from gifts.choices import GiftStatusChoices
from gifts.models import SpeakerGift, SpeakerWallet
from gifts.services.stellar import (
    PaymentVerificationError,
    is_valid_stellar_public_key,
    verify_payment_transaction,
)
from profiles.models.speaker_models import SpeakerExperiences, SpeakerProfile

User = get_user_model()

VALID_STELLAR_KEY_1 = "GAAACAQDAQCQMBYIBEFAWDANBYHRAEISCMKBKFQXDAMRUGY4DUPB7JZX"
VALID_STELLAR_KEY_2 = "GBBD47IF6LWK7P7MDEVSCWR7DPUWV3NY3DTQEVFL4NAT4AQH3ZLLFLA5"

READY_STATUS = {
    "is_funded": True,
    "usdc_trustline_enabled": True,
    "balances": {"XLM": "5.0000000", "USDC": "1.0000000"},
}
XLM_ONLY_STATUS = {
    "is_funded": True,
    "usdc_trustline_enabled": False,
    "balances": {"XLM": "5.0000000", "USDC": "0.0000000"},
}
UNFUNDED_STATUS = {
    "is_funded": False,
    "usdc_trustline_enabled": False,
    "balances": {"XLM": "0.0000000", "USDC": "0.0000000"},
}


def _horizon_response(status_code=200, payload=None):
    """Build a fake requests.Response for Horizon calls."""
    resp = MagicMock()
    resp.status_code = status_code
    resp.ok = 200 <= status_code < 400
    resp.json.return_value = payload or {}
    return resp


class VerifyPaymentTransactionTests(TestCase):
    """Unit tests for Horizon transaction verification (requests mocked)."""

    def _mock_get(self, memo_type="text", memo="sw-abc12345", to=VALID_STELLAR_KEY_1):
        tx = {"successful": True, "memo_type": memo_type, "memo": memo}
        ops = {
            "_embedded": {
                "records": [
                    {
                        "type": "payment",
                        "to": to,
                        "asset_type": "native",
                        "amount": "10.0000000",
                    }
                ]
            }
        }

        def fake_get(url, **kwargs):
            if url.endswith("/operations"):
                return _horizon_response(200, ops)
            return _horizon_response(200, tx)

        return fake_get

    @patch("gifts.services.stellar.requests.get")
    def test_accepts_matching_memo(self, mock_get):
        """A payment with the gift's text memo verifies."""
        mock_get.side_effect = self._mock_get()
        result = verify_payment_transaction(
            tx_hash="d" * 64,
            destination=VALID_STELLAR_KEY_1,
            asset_code="XLM",
            min_amount=Decimal("5"),
            expected_memo="sw-abc12345",
        )
        self.assertEqual(result["amount"], Decimal("10.0000000"))

    @patch("gifts.services.stellar.requests.get")
    def test_rejects_wrong_or_missing_memo(self, mock_get):
        """Someone else's payment to the speaker cannot be claimed for a gift."""
        for memo_type, memo in [("text", "sw-other999"), ("none", None)]:
            mock_get.side_effect = self._mock_get(memo_type=memo_type, memo=memo)
            with self.assertRaises(PaymentVerificationError):
                verify_payment_transaction(
                    tx_hash="d" * 64,
                    destination=VALID_STELLAR_KEY_1,
                    asset_code="XLM",
                    min_amount=Decimal("5"),
                    expected_memo="sw-abc12345",
                )

    @patch("gifts.services.stellar.requests.get")
    def test_rejects_wrong_destination(self, mock_get):
        """A payment to a different account does not verify."""
        mock_get.side_effect = self._mock_get(to=VALID_STELLAR_KEY_2)
        with self.assertRaises(PaymentVerificationError):
            verify_payment_transaction(
                tx_hash="d" * 64,
                destination=VALID_STELLAR_KEY_1,
                asset_code="XLM",
                min_amount=Decimal("5"),
                expected_memo="sw-abc12345",
            )


class StellarKeyValidationTests(TestCase):
    """Tests for pure-Python Stellar StrKey validation."""

    def test_valid_public_keys(self):
        """Valid G... Ed25519 public keys pass checksum validation."""
        self.assertTrue(is_valid_stellar_public_key(VALID_STELLAR_KEY_1))
        self.assertTrue(is_valid_stellar_public_key(VALID_STELLAR_KEY_2))

    def test_invalid_public_keys(self):
        """Malformed, wrong-prefix, or bad-checksum keys are rejected."""
        self.assertFalse(is_valid_stellar_public_key(""))
        self.assertFalse(is_valid_stellar_public_key("not-a-key"))
        # Corrupted last character (checksum mismatch)
        self.assertFalse(is_valid_stellar_public_key(VALID_STELLAR_KEY_1[:-1] + "A"))
        # Secret seed prefix instead of G
        self.assertFalse(is_valid_stellar_public_key("S" + VALID_STELLAR_KEY_1[1:]))


class SpeakerWalletAndGiftAPITests(TestCase):
    """Integration tests for speaker wallet and direct Stellar gift endpoints."""

    def setUp(self):
        """Set up speaker, another user, and talk experience."""
        cache.clear()
        self.client = APIClient()
        self.speaker_user = User.objects.create(
            username="ada_speaker",
            email="ada@example.com",
            is_email_verified=True,
        )
        self.speaker = SpeakerProfile.objects.create(
            user_account=self.speaker_user,
            organization="SpeakWise",
        )
        self.other_user = User.objects.create(
            username="bob_speaker",
            email="bob@example.com",
            is_email_verified=True,
        )
        self.other_speaker = SpeakerProfile.objects.create(
            user_account=self.other_user,
            organization="OtherOrg",
        )
        self.talk = SpeakerExperiences.objects.create(
            speaker=self.speaker,
            event_name="PyCon Africa",
            event_date="2026-10-01",
            topic="Stellar for Speakers",
        )
        self.wallet_url = reverse("gifts:wallet")
        self.intent_url = reverse("gifts:stellar-intent")
        self.verify_url = reverse("gifts:stellar-verify")
        self.my_gifts_url = reverse("gifts:my-gifts")

    def test_get_wallet_when_unconfigured(self):
        """Unconfigured speaker receives null wallet and zero balances."""
        self.client.force_authenticate(user=self.speaker_user)
        res = self.client.get(self.wallet_url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertIsNone(res.data["wallet"])
        self.assertEqual(res.data["balances"]["USDC"], "0.0000000")

    @patch("gifts.views.fetch_account_status")
    def test_link_and_fetch_wallet(self, mock_fetch):
        """Speaker can link a valid Stellar key and read Horizon balances."""
        mock_fetch.return_value = {
            "is_funded": True,
            "usdc_trustline_enabled": True,
            "balances": {"XLM": "5.0000000", "USDC": "42.5000000"},
        }
        self.client.force_authenticate(user=self.speaker_user)
        res = self.client.put(
            self.wallet_url, {"public_key": VALID_STELLAR_KEY_1}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.data["public_key"], VALID_STELLAR_KEY_1)
        self.assertTrue(res.data["is_funded"])
        self.assertTrue(res.data["usdc_trustline_enabled"])
        self.assertEqual(res.data["balances"]["USDC"], "42.5000000")

        get_res = self.client.get(self.wallet_url)
        self.assertEqual(get_res.status_code, status.HTTP_200_OK)
        self.assertEqual(get_res.data["public_key"], VALID_STELLAR_KEY_1)

    def test_link_invalid_wallet_rejected(self):
        """Invalid Stellar public key returns 400."""
        self.client.force_authenticate(user=self.speaker_user)
        res = self.client.put(
            self.wallet_url, {"public_key": "G_INVALID_KEY"}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("public_key", res.data)

    @patch("gifts.views.fetch_account_status")
    def test_duplicate_wallet_across_speakers_rejected(self, mock_fetch):
        """Two speakers cannot link the same Stellar public key."""
        mock_fetch.return_value = {
            "is_funded": True,
            "usdc_trustline_enabled": True,
            "balances": {"XLM": "2.0000000", "USDC": "0.0000000"},
        }
        SpeakerWallet.objects.create(
            speaker=self.other_speaker, public_key=VALID_STELLAR_KEY_1
        )
        self.client.force_authenticate(user=self.speaker_user)
        res = self.client.put(
            self.wallet_url, {"public_key": VALID_STELLAR_KEY_1}, format="json"
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("public_key", res.data)

    @patch("gifts.views.fetch_account_status", return_value=XLM_ONLY_STATUS)
    def test_create_intent_requires_wallet_and_usdc_trustline(self, _mock_fetch):
        """Intent fails cleanly when speaker lacks a wallet or USDC trustline."""
        payload = {
            "speaker_slug": self.speaker.slug,
            "asset_code": "USDC",
            "amount": "10.00",
        }
        res = self.client.post(self.intent_url, payload, format="json")
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        # Wallet funded for XLM, but no USDC trustline yet
        SpeakerWallet.objects.create(
            speaker=self.speaker,
            public_key=VALID_STELLAR_KEY_1,
            is_funded=True,
            usdc_trustline_enabled=False,
        )
        res_usdc = self.client.post(self.intent_url, payload, format="json")
        self.assertEqual(res_usdc.status_code, status.HTTP_400_BAD_REQUEST)

        # XLM gift intent succeeds even without USDC trustline
        res_xlm = self.client.post(
            self.intent_url,
            {**payload, "asset_code": "XLM"},
            format="json",
        )
        self.assertEqual(res_xlm.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res_xlm.data["destination"], VALID_STELLAR_KEY_1)
        self.assertIsNone(res_xlm.data["asset_issuer"])

    @patch("gifts.views.fetch_account_status", return_value=READY_STATUS)
    @patch("gifts.views.verify_payment_transaction")
    def test_intent_and_verify_gift_flow(self, mock_verify, _mock_fetch):
        """Full direct Stellar USDC gift intent + Horizon verification + listing."""
        SpeakerWallet.objects.create(
            speaker=self.speaker,
            public_key=VALID_STELLAR_KEY_1,
            is_funded=True,
            usdc_trustline_enabled=True,
        )

        intent_res = self.client.post(
            self.intent_url,
            {
                "speaker_slug": self.speaker.slug,
                "talk_id": str(self.talk.id),
                "asset_code": "USDC",
                "amount": "15.00",
                "sender_name": "Kwame",
                "message": "Awesome session!",
            },
            format="json",
        )
        self.assertEqual(intent_res.status_code, status.HTTP_201_CREATED)
        gift_id = intent_res.data["gift_id"]
        self.assertTrue(intent_res.data["memo"].startswith("sw-"))
        self.assertIn("network_passphrase", intent_res.data)
        self.assertIn("horizon_url", intent_res.data)
        self.assertEqual(
            SpeakerGift.objects.get(pk=gift_id).destination, VALID_STELLAR_KEY_1
        )

        tx_hash = "a" * 64
        mock_verify.return_value = {
            "tx_hash": tx_hash,
            "amount": Decimal("15.0000000"),
            "asset_code": "USDC",
            "memo": intent_res.data["memo"],
        }

        verify_res = self.client.post(
            self.verify_url,
            {"gift_id": gift_id, "tx_hash": tx_hash},
            format="json",
        )
        self.assertEqual(verify_res.status_code, status.HTTP_200_OK)
        self.assertEqual(verify_res.data["status"], GiftStatusChoices.COMPLETED)
        self.assertEqual(verify_res.data["tx_hash"], tx_hash)
        self.assertEqual(
            mock_verify.call_args.kwargs["expected_memo"], intent_res.data["memo"]
        )

        # Idempotent repeat verify returns 200
        repeat_res = self.client.post(
            self.verify_url,
            {"gift_id": gift_id, "tx_hash": tx_hash},
            format="json",
        )
        self.assertEqual(repeat_res.status_code, status.HTTP_200_OK)

        # Speaker sees completed gift + summary in /api/gifts/me/
        self.client.force_authenticate(user=self.speaker_user)
        list_res = self.client.get(self.my_gifts_url)
        self.assertEqual(list_res.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_res.data["results"]), 1)
        self.assertEqual(list_res.data["summary"]["USDC"], "15.0000000")

    @patch("gifts.views.verify_payment_transaction")
    def test_verify_rejects_mismatched_transaction(self, mock_verify):
        """Verification errors from Horizon return 400 and keep gift pending."""
        SpeakerWallet.objects.create(
            speaker=self.speaker,
            public_key=VALID_STELLAR_KEY_1,
            is_funded=True,
            usdc_trustline_enabled=True,
        )
        gift = SpeakerGift.objects.create(
            speaker=self.speaker,
            asset_code="USDC",
            amount=Decimal("20.00"),
        )
        mock_verify.side_effect = PaymentVerificationError(
            "No matching payment operation found."
        )
        res = self.client.post(
            self.verify_url,
            {"gift_id": str(gift.id), "tx_hash": "b" * 64},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        gift.refresh_from_db()
        self.assertEqual(gift.status, GiftStatusChoices.PENDING)

    @patch("gifts.views.find_payment_by_memo")
    def test_status_endpoint_auto_completes_when_memo_found(self, mock_find):
        """Polling status auto-completes the gift when Horizon finds the memo."""
        SpeakerWallet.objects.create(
            speaker=self.speaker,
            public_key=VALID_STELLAR_KEY_1,
            is_funded=True,
            usdc_trustline_enabled=True,
        )
        gift = SpeakerGift.objects.create(
            speaker=self.speaker,
            asset_code="XLM",
            amount=Decimal("10.00"),
        )
        status_url = reverse("gifts:stellar-status", kwargs={"gift_id": gift.id})

        mock_find.return_value = None
        pending_res = self.client.get(status_url)
        self.assertEqual(pending_res.status_code, status.HTTP_200_OK)
        self.assertEqual(pending_res.data["status"], GiftStatusChoices.PENDING)

        tx_hash = "c" * 64
        mock_find.return_value = {
            "tx_hash": tx_hash,
            "amount": Decimal("10.0000000"),
            "asset_code": "XLM",
            "memo": gift.memo,
        }
        done_res = self.client.get(status_url)
        self.assertEqual(done_res.status_code, status.HTTP_200_OK)
        self.assertEqual(done_res.data["status"], GiftStatusChoices.COMPLETED)
        self.assertEqual(done_res.data["tx_hash"], tx_hash)

    @patch("gifts.views.fetch_account_status", return_value=UNFUNDED_STATUS)
    def test_intent_rejected_for_unfunded_wallet(self, _mock_fetch):
        """Payments to an unactivated account would fail, so no intent is made."""
        SpeakerWallet.objects.create(
            speaker=self.speaker, public_key=VALID_STELLAR_KEY_1, is_funded=True
        )
        res = self.client.post(
            self.intent_url,
            {"speaker_slug": self.speaker.slug, "asset_code": "XLM", "amount": "5"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(SpeakerGift.objects.count(), 0)

    @patch("gifts.views.verify_payment_transaction")
    def test_verify_uses_destination_from_intent(self, mock_verify):
        """Changing the wallet later does not break in-flight gifts."""
        SpeakerWallet.objects.create(
            speaker=self.speaker, public_key=VALID_STELLAR_KEY_2, is_funded=True
        )
        gift = SpeakerGift.objects.create(
            speaker=self.speaker,
            asset_code="XLM",
            amount=Decimal("5"),
            destination=VALID_STELLAR_KEY_1,
        )
        mock_verify.return_value = {
            "tx_hash": "e" * 64,
            "amount": Decimal("5"),
            "asset_code": "XLM",
            "memo": gift.memo,
        }
        res = self.client.post(
            self.verify_url,
            {"gift_id": str(gift.id), "tx_hash": "e" * 64},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(
            mock_verify.call_args.kwargs["destination"], VALID_STELLAR_KEY_1
        )

    @patch("gifts.views.find_payment_by_memo")
    def test_status_marks_expired_intent_failed(self, mock_find):
        """Old pending intents stop polling Horizon and are marked failed."""
        SpeakerWallet.objects.create(
            speaker=self.speaker, public_key=VALID_STELLAR_KEY_1, is_funded=True
        )
        gift = SpeakerGift.objects.create(
            speaker=self.speaker, asset_code="XLM", amount=Decimal("5")
        )
        SpeakerGift.objects.filter(pk=gift.pk).update(
            created_at=timezone.now() - timedelta(hours=25)
        )
        res = self.client.get(
            reverse("gifts:stellar-status", kwargs={"gift_id": gift.id})
        )
        self.assertEqual(res.data["status"], GiftStatusChoices.FAILED)
        mock_find.assert_not_called()

    @patch("gifts.views.fetch_account_status", return_value=XLM_ONLY_STATUS)
    def test_speaker_gift_options(self, _mock_fetch):
        """Public options endpoint reports which assets a speaker accepts."""
        url = reverse("gifts:speaker-options", kwargs={"identifier": self.speaker.slug})
        res = self.client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(res.data["accepts_gifts"])

        SpeakerWallet.objects.create(
            speaker=self.speaker, public_key=VALID_STELLAR_KEY_1
        )
        res = self.client.get(url)
        self.assertTrue(res.data["accepts_gifts"])
        self.assertTrue(res.data["accepts_xlm"])
        self.assertFalse(res.data["accepts_usdc"])


class MobileMoneyGiftTests(TestCase):
    """Anchor (SEP-24) gift flow: deposit -> relay -> speaker. Network mocked."""

    def setUp(self):
        """Create a speaker with a funded wallet and a relay keypair."""
        from stellar_sdk import Keypair

        from gifts.choices import GiftPaymentMethodChoices

        cache.clear()
        self.client = APIClient()
        user = User.objects.create(
            username="momo_speaker", email="momo@example.com", is_email_verified=True
        )
        self.speaker = SpeakerProfile.objects.create(user_account=user)
        SpeakerWallet.objects.create(
            speaker=self.speaker,
            public_key=VALID_STELLAR_KEY_1,
            is_funded=True,
            usdc_trustline_enabled=True,
        )
        self.relay = Keypair.random()
        self.method = GiftPaymentMethodChoices.ANCHOR_SEP24
        self.intent_url = reverse("gifts:momo-intent")

        patches = [
            patch("gifts.views.get_relay_keypair", return_value=self.relay),
            patch("gifts.views.fetch_account_status", return_value=READY_STATUS),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _gift(self, **kwargs):
        defaults = {
            "speaker": self.speaker,
            "asset_code": "USDC",
            "amount": Decimal("5"),
            "payment_method": self.method,
            "destination": VALID_STELLAR_KEY_1,
            "external_ref": "anchor-tx-1",
        }
        defaults.update(kwargs)
        return SpeakerGift.objects.create(**defaults)

    def _status(self, gift):
        return self.client.get(
            reverse("gifts:stellar-status", kwargs={"gift_id": gift.id})
        )

    @patch("gifts.views.is_mobile_money_enabled", return_value=False)
    def test_intent_rejected_when_disabled(self, _enabled):
        """Without a relay configured, mobile money is unavailable."""
        res = self.client.post(
            self.intent_url,
            {"speaker_slug": self.speaker.slug, "asset_code": "USDC", "amount": "5"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    @patch("gifts.views.is_mobile_money_enabled", return_value=True)
    @patch("gifts.views.start_deposit")
    def test_intent_opens_anchor_deposit(self, mock_start, _enabled):
        """An intent stores the anchor transaction id and returns its page URL."""
        mock_start.return_value = {"id": "anchor-tx-9", "url": "https://anchor/page"}
        res = self.client.post(
            self.intent_url,
            {"speaker_slug": self.speaker.slug, "asset_code": "USDC", "amount": "5"},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        self.assertEqual(res.data["interactive_url"], "https://anchor/page")
        gift = SpeakerGift.objects.get(pk=res.data["gift_id"])
        self.assertEqual(gift.external_ref, "anchor-tx-9")
        self.assertEqual(gift.destination, VALID_STELLAR_KEY_1)

    @patch("gifts.views.forward_to_speaker")
    @patch("gifts.views.get_deposit")
    @patch("gifts.views.find_payment_by_memo", return_value=None)
    def test_forwards_once_when_anchor_completes(self, _find, mock_deposit, mock_fwd):
        """Completed deposits are forwarded to the speaker exactly once."""
        gift = self._gift()

        mock_deposit.return_value = {"status": "pending_user_transfer_start"}
        self.assertEqual(self._status(gift).data["status"], GiftStatusChoices.PENDING)
        mock_fwd.assert_not_called()

        mock_deposit.return_value = {"status": "completed", "amount_out": "4.9"}
        mock_fwd.return_value = "f" * 64
        res = self._status(gift)
        self.assertEqual(res.data["status"], GiftStatusChoices.COMPLETED)
        self.assertEqual(res.data["tx_hash"], "f" * 64)
        self.assertEqual(Decimal(res.data["amount"]), Decimal("4.9"))
        self.assertEqual(mock_fwd.call_args.kwargs["memo"], gift.memo)

        self._status(gift)
        self.assertEqual(mock_fwd.call_count, 1)

    @patch("gifts.views.forward_to_speaker")
    @patch("gifts.views.get_deposit")
    @patch("gifts.views.find_payment_by_memo")
    def test_existing_forward_is_detected(self, mock_find, mock_deposit, mock_fwd):
        """If the relay already paid (e.g. after a timeout), it is not paid twice."""
        gift = self._gift(status=GiftStatusChoices.PROCESSING)
        mock_find.return_value = {"tx_hash": "1" * 64, "amount": Decimal("5")}
        res = self._status(gift)
        self.assertEqual(res.data["status"], GiftStatusChoices.COMPLETED)
        self.assertEqual(mock_find.call_args.kwargs["source"], self.relay.public_key)
        mock_fwd.assert_not_called()
        mock_deposit.assert_not_called()

    @patch("gifts.views.get_deposit", return_value={"status": "error"})
    @patch("gifts.views.find_payment_by_memo", return_value=None)
    def test_anchor_failure_marks_gift_failed(self, _find, _deposit):
        """Anchor errors mark the gift failed."""
        gift = self._gift()
        self.assertEqual(self._status(gift).data["status"], GiftStatusChoices.FAILED)

    def test_manual_verify_not_allowed(self):
        """Mobile money gifts can't be completed with an arbitrary tx hash."""
        gift = self._gift()
        res = self.client.post(
            reverse("gifts:stellar-verify"),
            {"gift_id": str(gift.id), "tx_hash": "2" * 64},
            format="json",
        )
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
