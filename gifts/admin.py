"""Admin configuration for gifts app."""

from django.contrib import admin

from gifts.models import SpeakerGift, SpeakerWallet


@admin.register(SpeakerWallet)
class SpeakerWalletAdmin(admin.ModelAdmin):
    """Admin for SpeakerWallet."""

    list_display = (
        "speaker",
        "public_key",
        "wallet_provider",
        "is_funded",
        "usdc_trustline_enabled",
    )
    search_fields = ("speaker__user_account__username", "public_key")
    list_filter = ("wallet_provider", "is_funded", "usdc_trustline_enabled")


@admin.register(SpeakerGift)
class SpeakerGiftAdmin(admin.ModelAdmin):
    """Admin for SpeakerGift."""

    list_display = (
        "speaker",
        "amount",
        "asset_code",
        "payment_method",
        "status",
        "created_at",
    )
    search_fields = (
        "speaker__user_account__username",
        "sender_name",
        "tx_hash",
        "external_ref",
    )
    list_filter = ("status", "asset_code", "payment_method")
