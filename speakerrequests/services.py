"""Speaker request services."""

from django.conf import settings

from speakerrequests.choices import RequestStatusChoices
from speakerrequests.models import SpeakerEmailRequests, SpeakerRequest
from speakerrequests.tasks import (
    send_request_accepted_email,
    send_request_declined_email,
    send_speaker_email_request_email,
)


def send_speaker_request_updated_email(speaker_request: SpeakerRequest) -> None:
    """Speaker request updated email."""
    speaker_user = speaker_request.speaker.user_account
    speaker_name = speaker_user.first_name or speaker_user.username
    organizer_email = "admin@speakwise.live"
    requester_name = "Admin"
    event_name = speaker_request.event.title
    event_date = (
        speaker_request.event.start_date_time.strftime("%B %-d, %Y")
        if speaker_request.event.start_date_time
        else ""
    )
    event_location = (
        speaker_request.event.location.venue if speaker_request.event.location else ""
    )
    dashboard_url = f"{settings.FRONTEND_URL}/dashboard/organizer"
    speaker_profile_url = (
        f"{settings.FRONTEND_URL}/spea" f"kers/{speaker_request.speaker.id}"
    )
    discover_url = f"{settings.FRONTEND_URL}/speakers"

    if speaker_request.status == RequestStatusChoices.ACCEPTED.value:
        send_request_accepted_email.enqueue(
            organizer_email=organizer_email,
            requester_name=requester_name,
            speaker_name=speaker_name,
            speaker_title="",
            event_name=event_name,
            event_date=event_date,
            event_location=event_location,
            speaker_profile_url=speaker_profile_url,
            dashboard_url=dashboard_url,
        )
    else:
        send_request_declined_email.enqueue(
            organizer_email=organizer_email,
            requester_name=requester_name,
            speaker_name=speaker_name,
            event_name=event_name,
            discover_url=discover_url,
        )


def send_email_request(email_request: SpeakerEmailRequests) -> None:
    """Speaker request sent email."""
    recipient = email_request.request_to.email
    sender = email_request.request_from.email
    send_speaker_email_request_email.enqueue(
        speaker_email=recipient.email,
        speaker_name=recipient.first_name or recipient.username,
        requester_name=sender.first_name or sender.username,
        requester_email=sender.email,
        event_name=email_request.event,
        event_location=email_request.location,
        message=email_request.message,
        request_id=str(email_request.id),
    )
