"""speaker request admin."""

from django.contrib import admin

from speakerrequests.models import SpeakerEmailRequests, SpeakerRequest


@admin.register(SpeakerRequest)
class SpeakerRequestAdmin(admin.ModelAdmin):
    """SpeakerRequest admin."""

    list_display = ("speaker", "event", "status")
    search_fields = ("speaker", "status", "event")
    list_filter = (
        "speaker_id",
        "proposed_session_type",
        "proposed_duration",
        "response_deadline",
        "status",
    )


@admin.register(SpeakerEmailRequests)
class SpeakerEmailRequestsAdmin(admin.ModelAdmin):
    """Speaker email request admin."""

    list_display = ("request_to", "status", "event")
    search_fields = ("request_to", "status", "event")
    list_filter = ("request_to", "status", "event")
    ordering = ("request_to", "status", "event")
