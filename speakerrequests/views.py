"""speaker request views."""

from typing import cast
from uuid import UUID

from django.db.models import Q
from django.db.models.query import QuerySet
from django.http.response import Http404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from base.pagination import paginate_api_view
from base.permissions import IsSuperUser
from speakerrequests.choices import RequestStatusChoices
from speakerrequests.filters import EmailRequestsFilter, SpeakerRequestFilter
from speakerrequests.models import SpeakerEmailRequests, SpeakerRequest
from speakerrequests.serializers import (
    EmailRequestsSerializer,
    SpeakerRequestSerializer,
)
from speakerrequests.services import (
    send_email_request,
    send_speaker_request_updated_email,
)
from speakerrequests.tasks import (
    send_speaker_org_request_email,
)
from users.models import User


class SpeakerRequestListView(APIView):
    """View to list and create speaker requests.

    This view allows organizers to list all their speaker requests and create new ones.
    """

    permission_classes = [IsAuthenticated]
    serializer_class = SpeakerRequestSerializer

    @extend_schema(responses=SpeakerRequestSerializer(many=True))
    def get(self, request):
        """Get all speaker requests.

        Args:
            request: The HTTP request object.

        Returns:
            Response: A list of speaker requests.
        """
        speaker_requests = SpeakerRequest.objects.filter(
            speaker__user_account=request.user
        ).select_related("speaker__user_account", "event")
        return paginate_api_view(request, speaker_requests, SpeakerRequestSerializer)

    @extend_schema(request=SpeakerRequestSerializer)
    def post(self, request):
        """Create a new speaker request.

        Args:
            request: The HTTP request object containing the speaker request data.

        Returns:
            Response: The created speaker request data.
        """
        serializer = SpeakerRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Check for duplicate request (same speaker, event)
        speaker = serializer.validated_data.get("speaker")
        event = serializer.validated_data.get("event")

        if SpeakerRequest.objects.filter(speaker=speaker, event=event).exists():
            return Response(
                {
                    "detail": "A speaker request for this speaker and event already exists."
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer.save()

        req = serializer.instance
        speaker_user = req.speaker.user_account
        send_speaker_org_request_email.enqueue(
            speaker_email=speaker_user.email,
            speaker_name=speaker_user.first_name or speaker_user.username,
            organization_name="SpeakWise",
            organizer_name="Admin",
            event_name=req.event.title,
            event_date=req.event.start_date_time.strftime("%B %-d, %Y")
            if req.event.start_date_time
            else "",
            message=req.message,
            request_id=UUID(req.id),
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class SPeakerRequestDetailView(APIView):
    """View to retrieve, update, and delete a specific speaker request.

    This view allows superusers to manage individual speaker requests.
    """

    permission_classes = [IsAuthenticated, IsSuperUser]
    serializer_class = SpeakerRequestSerializer

    def get_object(self, pk):
        """Get object by pk."""
        try:
            return SpeakerRequest.objects.get(pk=pk)
        except SpeakerRequest.DoesNotExist as err:
            raise Http404 from err

    @extend_schema(responses=SpeakerRequestSerializer)
    def get(self, request, pk=None):
        """Retrieve a specific speaker request by ID.

        Args:
            request: The HTTP request object.
            pk: The primary key of the speaker request.

        Returns:
            Response: The speaker request data.
        """
        speaker_request = self.get_object(pk)
        serializer = SpeakerRequestSerializer(speaker_request)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(request=SpeakerRequestSerializer, responses=SpeakerRequestSerializer)
    def patch(self, request, pk=None):
        """Update a specific speaker request.

        Args:
            request: The HTTP request object containing the update data.
            pk: The primary key of the speaker request.

        Returns:
            Response: The updated speaker request data.
        """
        speaker_request = self.get_object(pk)
        serializer = SpeakerRequestSerializer(
            speaker_request, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(serializer.data, status=status.HTTP_200_OK)

    @extend_schema(responses={204: None})
    def delete(self, request, pk=None):
        """Delete a specific speaker request.

        Args:
            request: The HTTP request object.
            pk: The primary key of the speaker request.

        Returns:
            Response: HTTP 204 No Content.
        """
        speaker_request = self.get_object(pk)
        speaker_request.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SpeakerRequestsListView(APIView):
    """View to list incoming speaker requests for a speaker.

    This view allows speakers to see all requests sent to them.
    """

    permission_classes = [IsAuthenticated]

    def get_objects(self, speaker):
        """Get speaker requests by speaker."""
        try:
            return SpeakerRequest.objects.filter(
                speaker__user_account=speaker
            ).select_related("speaker__user_account", "event")
        except SpeakerRequest.DoesNotExist as err:
            raise Http404 from err

    @extend_schema(responses=SpeakerRequestSerializer(many=True))
    def get(self, request, pk=None):
        """Get all incoming speaker requests for the authenticated speaker (paginated).

        Args:
            request: The HTTP request object.
            pk: Ignored.

        Returns:
            Response: A list of incoming speaker requests.
        """
        speaker_requests = self.get_objects(request.user)
        speaker_requests_filter = SpeakerRequestFilter(
            request.GET, queryset=speaker_requests
        )
        return paginate_api_view(
            request, speaker_requests_filter.qs, SpeakerRequestSerializer
        )


class SpeakerRequestAcceptView(APIView):
    """View to accept or decline a speaker request.

    This view allows speakers to respond to a request.
    """

    permission_classes = [IsAuthenticated]

    @extend_schema(request=SpeakerRequestSerializer, responses=SpeakerRequestSerializer)
    def patch(self, request, pk=None):
        """Respond to a speaker request (accepted or decline).

        Args:
            request: The HTTP request object containing the status update.
            pk: The primary key of the speaker request.

        Returns:
            Response: The updated speaker request data.
        """
        speaker_request = get_object_or_404(SpeakerRequest, pk=pk)
        if speaker_request.speaker.user_account != request.user:
            return Response(
                "User not authorised to perform this action",
                status=status.HTTP_401_UNAUTHORIZED,
            )

        current_status = speaker_request.status
        if current_status != RequestStatusChoices.PENDING.value:
            return Response(
                "You can only update requests that are in PENDING status.",
                status=status.HTTP_400_BAD_REQUEST,
            )

        serializer = SpeakerRequestSerializer(
            speaker_request, data=request.data, partial=True
        )
        serializer.is_valid(raise_exception=True)
        updated_request = serializer.save()

        send_speaker_request_updated_email(updated_request)

        return Response(serializer.data, status=status.HTTP_200_OK)


@extend_schema(
    request=EmailRequestsSerializer,
    responses=EmailRequestsSerializer,
    tags=["speaker email-request"],
)
class SpeakerEmailRequestListView(APIView):
    """Speaker request sent via email."""

    permission_classes = [IsAuthenticated]

    def get_object(self, user):
        """Get email requests sent or received by the user."""
        try:
            return SpeakerEmailRequests.objects.filter(
                Q(request_from=user) | Q(request_to=user)
            )
        except SpeakerEmailRequests.DoesNotExist:
            return NotFound

    def get(self, request):
        """Return request sent or received by the authenticated user (paginated)."""
        email_requests = self.get_object(request.user)
        email_request_filter = EmailRequestsFilter(
            request.GET, queryset=cast("QuerySet", email_requests)
        )
        return paginate_api_view(
            request, email_request_filter.qs, EmailRequestsSerializer
        )

    def post(self, request):
        """Create a new request sent via email."""
        # reconstruct request data
        speaker_id = request.data.get("speaker_id")
        if not speaker_id:
            return Response(
                "Speaker is required.",
                status=status.HTTP_400_BAD_REQUEST,
            )

        target_user = User.objects.get(pk=speaker_id)
        request.data["request_to"] = target_user.id
        request.data["request_from"] = request.user.id

        # validate and save request data
        serializer = EmailRequestsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        email_request = serializer.save()

        # send the request via email if the recipient exists
        send_email_request(email_request)

        return Response(serializer.data, status=status.HTTP_201_CREATED)


@extend_schema(
    request=EmailRequestsSerializer,
    responses={200: None},
    tags=["speaker email-request"],
)
class SpeakerEmailRequestDetailView(APIView):
    """Detail view of Speaker request sent through email."""

    permission_classes = [IsAuthenticated]

    def patch(self, request, pk=None):
        """Update status of a specific speaker request."""
        email_request = get_object_or_404(SpeakerEmailRequests, pk=pk)
        new_status = request.data.get("status")
        if new_status != email_request.status:
            email_request.status = new_status
            email_request.save()
            return Response(
                EmailRequestsSerializer(email_request).data,
                status=status.HTTP_200_OK,
            )

        return Response("Error updating status", status=status.HTTP_400_BAD_REQUEST)
