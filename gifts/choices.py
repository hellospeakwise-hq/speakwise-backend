"""Choices for speaker gifts and wallets."""

from django.db import models
from django.utils.translation import gettext_lazy as _


class WalletProviderChoices(models.TextChoices):
    """Supported Stellar wallet ownership modes."""

    EXTERNAL = "external", _("External")
    MANAGED = "managed", _("Managed")


class GiftPaymentMethodChoices(models.TextChoices):
    """Supported payment rails for speaker gifts."""

    STELLAR_DIRECT = "stellar_direct", _("Stellar Direct")
    SEEVCASH_MOMO = "seevcash_momo", _("SeevCash Mobile Money")
    ANCHOR_SEP24 = "anchor_sep24", _("Mobile Money via Stellar Anchor")


class GiftAssetChoices(models.TextChoices):
    """Supported Stellar assets for gifts."""

    USDC = "USDC", _("USDC")
    XLM = "XLM", _("XLM")


class GiftStatusChoices(models.TextChoices):
    """Lifecycle status for a speaker gift."""

    PENDING = "pending", _("Pending")
    PROCESSING = "processing", _("Processing")
    COMPLETED = "completed", _("Completed")
    FAILED = "failed", _("Failed")
