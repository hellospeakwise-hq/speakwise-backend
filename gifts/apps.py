"""Application configuration for gifts app."""

from django.apps import AppConfig


class GiftsConfig(AppConfig):
    """Configuration for SpeakWise speaker gifts and Stellar wallets."""

    default_auto_field = "django.db.models.BigAutoField"
    name = "gifts"
