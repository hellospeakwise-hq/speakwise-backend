"""Models for speaker wallets and gifts."""

import uuid

from django.conf import settings
from django.db import models

from base.models import TimeStampedModel
from gifts.choices import (
    GiftAssetChoices,
    GiftPaymentMethodChoices,
    GiftStatusChoices,
    WalletProviderChoices,
)


class SpeakerWallet(TimeStampedModel):
    """Non-custodial Stellar wallet linked to a speaker profile."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    speaker = models.OneToOneField(
        "profiles.SpeakerProfile",
        on_delete=models.CASCADE,
        related_name="stellar_wallet",
    )
    public_key = models.CharField(
        max_length=56,
        unique=True,
        help_text="Stellar G... public key for receiving gifts.",
    )
    wallet_provider = models.CharField(
        max_length=20,
        choices=WalletProviderChoices.choices,
        default=WalletProviderChoices.EXTERNAL,
    )
    is_funded = models.BooleanField(
        default=False,
        help_text="Whether the account is funded on Stellar Horizon (>= 1 XLM).",
    )
    usdc_trustline_enabled = models.BooleanField(
        default=False,
        help_text="Whether the wallet has an active Stellar USDC trustline.",
    )
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        """Meta options for SpeakerWallet."""

        verbose_name = "Speaker Wallet"
        verbose_name_plural = "Speaker Wallets"

    def __str__(self):
        """Return string representation."""
        return f"{self.speaker} ({self.public_key[:8]}...)"


class SpeakerGift(TimeStampedModel):
    """A gift sent from an attendee or supporter to a speaker."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    speaker = models.ForeignKey(
        "profiles.SpeakerProfile",
        on_delete=models.CASCADE,
        related_name="gifts_received",
    )
    talk = models.ForeignKey(
        "profiles.SpeakerExperiences",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gifts",
    )
    sender_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="gifts_sent",
    )
    sender_name = models.CharField(max_length=120, blank=True, default="")
    message = models.TextField(blank=True, default="")
    payment_method = models.CharField(
        max_length=30,
        choices=GiftPaymentMethodChoices.choices,
        default=GiftPaymentMethodChoices.STELLAR_DIRECT,
    )
    asset_code = models.CharField(
        max_length=12,
        choices=GiftAssetChoices.choices,
        default=GiftAssetChoices.USDC,
    )
    amount = models.DecimalField(max_digits=18, decimal_places=7)
    destination = models.CharField(
        max_length=56,
        blank=True,
        default="",
        help_text="Stellar address the sender was asked to pay when the intent was created.",
    )
    fiat_amount = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True
    )
    fiat_currency = models.CharField(max_length=10, blank=True, default="")
    tx_hash = models.CharField(max_length=64, unique=True, null=True, blank=True)
    external_ref = models.CharField(
        max_length=128, blank=True, default="", db_index=True
    )
    status = models.CharField(
        max_length=20,
        choices=GiftStatusChoices.choices,
        default=GiftStatusChoices.PENDING,
        db_index=True,
    )

    class Meta:
        """Meta options for SpeakerGift."""

        verbose_name = "Speaker Gift"
        verbose_name_plural = "Speaker Gifts"
        ordering = ["-created_at"]

    @property
    def memo(self) -> str:
        """Return deterministic short memo for Stellar payment matching."""
        return f"sw-{str(self.id)[:8]}"

    def __str__(self):
        """Return string representation."""
        return f"{self.amount} {self.asset_code} -> {self.speaker} ({self.status})"
