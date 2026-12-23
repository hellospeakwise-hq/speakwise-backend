"""users tests."""

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core import mail
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from profiles.models import OrganizationProfile, SpeakerProfile
from users.models import User
from users.serializers import LoginProfilesSerializer
from users.services.auth_services import LOGIN_LOCKOUT_MAX_ATTEMPTS


class TestUserModel(TestCase):
    """test user model."""

    def setUp(self):
        """Test setup."""
        self.user = User.objects.create(
            username="testuser",
            email="test@mail.com",
            password="PASSWORD",
        )

    def test_user_creation(self):
        """Test user creation."""
        assert self.user.username == "testuser"
        assert self.user.email == "test@mail.com"


class UserLoginProfileDataTests(TestCase):
    """Tests that login responses detect and return the user's profiles."""

    def setUp(self):
        """Set up a client, login endpoint, and a user for testing."""
        cache.clear()
        self.client = APIClient()
        self.login_url = reverse("users:login")
        self.user = User.objects.create(
            username="profile_login_user",
            email="profile_login@example.com",
            is_email_verified=True,
        )
        self.user.set_password("password123")
        self.user.save()

    def _login(self) -> dict:
        """POST valid credentials and return the response data."""
        response = self.client.post(
            self.login_url,
            {"email": "profile_login@example.com", "password": "password123"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_login_returns_speaker_profile_data(self):
        """A user's speaker profile is returned in the login response."""
        SpeakerProfile.objects.create(user_account=self.user, organization="Acme")
        profiles = self._login()["profile"]
        self.assertIsNotNone(profiles["speaker_profile"])
        self.assertEqual(
            str(profiles["speaker_profile"]["user_account"]), str(self.user.id)
        )
        self.assertEqual(profiles["speaker_profile"]["organization"], "Acme")
        self.assertNotIn("organization_profiles", profiles)
        self.assertNotIn("organization_profile", profiles)

    def test_login_returns_organization_profile_data(self):
        """An owned organization is returned in the login response."""
        organization = OrganizationProfile.objects.create(
            name="Acme Org", owner=self.user
        )
        profiles = self._login()["profile"]
        self.assertEqual(len(profiles["organization_profiles"]), 1)
        self.assertEqual(profiles["organization_profiles"][0]["name"], "Acme Org")
        self.assertEqual(
            profiles["organization_profiles"][0]["id"], str(organization.id)
        )
        self.assertNotIn("speaker_profile", profiles)

    def test_login_returns_all_owned_organizations_oldest_first(self):
        """Every owned organization is listed, ordered by creation time."""
        newer = OrganizationProfile.objects.create(name="Newer Org", owner=self.user)
        older = OrganizationProfile.objects.create(name="Older Org", owner=self.user)
        OrganizationProfile.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=2)
        )
        OrganizationProfile.objects.filter(pk=newer.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        OrganizationProfile.objects.create(name="Someone Else's Org")
        profiles = self._login()["profile"]
        names = [org["name"] for org in profiles["organization_profiles"]]
        self.assertEqual(names, ["Older Org", "Newer Org"])

    def test_login_keeps_deprecated_single_organization_key(self):
        """The old organization_profile key still holds the oldest organization."""
        older = OrganizationProfile.objects.create(name="First Org", owner=self.user)
        OrganizationProfile.objects.create(name="Second Org", owner=self.user)
        OrganizationProfile.objects.filter(pk=older.pk).update(
            created_at=timezone.now() - timedelta(days=1)
        )
        profiles = self._login()["profile"]
        self.assertEqual(profiles["organization_profile"]["name"], "First Org")
        self.assertEqual(
            profiles["organization_profile"], profiles["organization_profiles"][0]
        )

    def test_login_returns_speaker_and_organization_profiles_together(self):
        """A speaker who owns organizations gets both reported."""
        SpeakerProfile.objects.create(user_account=self.user, organization="Acme")
        OrganizationProfile.objects.create(name="Speaker's Org", owner=self.user)
        profiles = self._login()["profile"]
        self.assertEqual(profiles["speaker_profile"]["organization"], "Acme")
        self.assertEqual(
            [org["name"] for org in profiles["organization_profiles"]],
            ["Speaker's Org"],
        )
        self.assertEqual(profiles["organization_profile"]["name"], "Speaker's Org")

    def test_login_returns_no_profiles_when_user_has_none(self):
        """A user without any profiles gets an empty profiles object."""
        user = User.objects.create(
            username="bareuser",
            email="bare@example.com",
            is_email_verified=True,
        )
        user.set_password("password123")
        user.save()

        response = self.client.post(
            self.login_url,
            {"email": "bare@example.com", "password": "password123"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        profiles = response.data["profile"]
        self.assertEqual(profiles, {})

    def test_token_refresh_via_standard_and_alias_urls(self):
        """Token refresh works on /api/users/auth/token/refresh/ and /api/auth/refresh/."""
        login_data = self._login()
        refresh_token = login_data["refresh"]

        # Standard URL: /api/users/auth/token/refresh/
        refresh_url = reverse("users:token-refresh")
        response = self.client.post(
            refresh_url, {"refresh": refresh_token}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)

        # Main project URL: /api/auth/refresh/
        new_refresh = response.data.get("refresh", refresh_token)
        main_url = reverse("auth-refresh")
        response = self.client.post(main_url, {"refresh": new_refresh}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("access", response.data)


class LoginProfilesSerializerTests(TestCase):
    """Direct tests for LoginProfilesSerializer's organization handling."""

    def setUp(self):
        """Create two users who each own one organization."""
        self.alice = User.objects.create(username="alice", email="alice@example.com")
        self.bob = User.objects.create(username="bob", email="bob@example.com")
        OrganizationProfile.objects.create(name="Alice Org", owner=self.alice)
        OrganizationProfile.objects.create(name="Bob Org", owner=self.bob)

    def test_many_users_never_share_organizations(self):
        """Serializing several users at once keeps each user's orgs separate."""
        data = LoginProfilesSerializer([self.alice, self.bob], many=True).data
        self.assertEqual(
            [org["name"] for org in data[0]["organization_profiles"]], ["Alice Org"]
        )
        self.assertEqual(
            [org["name"] for org in data[1]["organization_profiles"]], ["Bob Org"]
        )
        self.assertEqual(data[1]["organization_profile"]["name"], "Bob Org")

    def test_organizations_are_fetched_in_a_single_query(self):
        """Both organization keys share one query, CFPs included (no N+1)."""
        for name in ("Alice Org 2", "Alice Org 3"):
            OrganizationProfile.objects.create(name=name, owner=self.alice)
        # One query for the speaker profile lookup, one for all organizations.
        with self.assertNumQueries(2):
            data = LoginProfilesSerializer(self.alice).data
        self.assertEqual(len(data["organization_profiles"]), 3)


class TestPasswordReset(TestCase):
    """Test password reset views."""

    def setUp(self):
        """Test setup."""
        cache.clear()
        self.client = APIClient()
        self.user = User.objects.create(
            username="testuser",
            email="test@mail.com",
        )
        self.user.set_password("oldpassword123")
        self.user.save()
        # Ensure email backend is set to locmem for testing
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"

    def test_password_reset_request_success(self):
        """Test sending a password reset email with a valid email."""
        response = self.client.post(
            reverse("users:password_reset_request"),
            {"email": "test@mail.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["detail"], "Password reset email sent successfully."
        )
        self.assertEqual(len(mail.outbox), 1)
        email = mail.outbox[0]
        self.assertEqual(email.subject, "Password Reset Request - SpeakWise")
        self.assertEqual(email.to, ["test@mail.com"])
        assert f"{settings.FRONTEND_URL}/reset-password?" in email.body

    def test_password_reset_request_unknown_email_is_non_committal(self):
        """Unknown emails get the same success response, but no email goes out."""
        response = self.client.post(
            reverse("users:password_reset_request"),
            {"email": "invalid@mail.com"},
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.data["detail"], "Password reset email sent successfully."
        )
        self.assertEqual(len(mail.outbox), 0)

    def test_password_reset_confirm_success(self):
        """Test confirming a password reset with valid email and token."""
        token_generator = PasswordResetTokenGenerator()
        token = token_generator.make_token(self.user)

        response = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "test@mail.com",
                "token": token,
                "new_password": "newpassword123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["detail"], "Password reset successfully.")

        self.user.refresh_from_db()
        assert self.user.check_password("newpassword123")

    def test_password_reset_confirm_invalid_email(self):
        """Test confirming a password reset with an invalid email."""
        token_generator = PasswordResetTokenGenerator()
        token = token_generator.make_token(self.user)

        response = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "invalid@mail.com",
                "token": token,
                "new_password": "newpassword123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        assert "No user is associated with this email address." in str(response.data)

    def test_password_reset_confirm_invalid_token(self):
        """Test confirming a password reset with an invalid token."""
        response = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "test@mail.com",
                "token": "invalid-token",
                "new_password": "newpassword123",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        assert "Invalid or expired token." in str(response.data)

    def test_password_reset_confirm_rejects_weak_password(self):
        """Common passwords are rejected by the project's password policy."""
        token_generator = PasswordResetTokenGenerator()
        token = token_generator.make_token(self.user)

        response = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "test@mail.com",
                "token": token,
                "new_password": "password",
            },
            format="json",
        )
        self.assertEqual(response.status_code, 400)
        self.user.refresh_from_db()
        self.assertFalse(self.user.check_password("password"))

    def test_password_reset_clears_failed_login_lockout(self):
        """Resetting the password clears any active failed-login lockout."""
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])

        # Trigger the 3-attempt login lockout before resetting
        for _ in range(3):
            failed = self.client.post(
                reverse("users:login"),
                {"email": "test@mail.com", "password": "wrongpassword"},
                format="json",
            )
            self.assertEqual(failed.status_code, 400)

        token = PasswordResetTokenGenerator().make_token(self.user)
        reset_res = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "test@mail.com",
                "token": token,
                "new_password": "newpassword123",
            },
            format="json",
        )
        self.assertEqual(reset_res.status_code, 200)

        login_res = self.client.post(
            reverse("users:login"),
            {"email": "test@mail.com", "password": "newpassword123"},
            format="json",
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertIn("access", login_res.data)

    def test_password_reset_and_login_case_insensitive_email(self):
        """Password reset and login work regardless of email casing."""
        self.user.is_email_verified = True
        self.user.save(update_fields=["is_email_verified"])

        token = PasswordResetTokenGenerator().make_token(self.user)
        reset_res = self.client.post(
            reverse("users:password_reset_confirm"),
            {
                "email": "Test@Mail.com",
                "token": token,
                "new_password": "newpassword123",
            },
            format="json",
        )
        self.assertEqual(reset_res.status_code, 200)

        login_res = self.client.post(
            reverse("users:login"),
            {"email": "TEST@mail.com", "password": "newpassword123"},
            format="json",
        )
        self.assertEqual(login_res.status_code, 200)
        self.assertIn("access", login_res.data)


class TestUserRegistrationPasswordPolicy(TestCase):
    """Registration enforces the project password policy."""

    def setUp(self):
        """Set up the registration endpoint."""
        cache.clear()
        self.client = APIClient()
        self.register_url = reverse("users:register")

    def _register(self, password: str):
        """POST a registration with the given password."""
        return self.client.post(
            self.register_url,
            {
                "email": "pw@example.com",
                "username": "pwuser",
                "password": password,
            },
            format="json",
        )

    def test_registration_rejects_weak_password(self):
        """A common password is rejected with a 400."""
        response = self._register("password")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_registration_rejects_numeric_password(self):
        """A purely numeric password is rejected with a 400."""
        response = self._register("12345678")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email="pw@example.com").exists())

    def test_registration_accepts_strong_password(self):
        """A strong password still registers successfully."""
        response = self._register("StrongPass123!")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(User.objects.filter(email="pw@example.com").exists())


class TestUserLoginFailure(TestCase):
    """Failed logins return a generic message and lock the account."""

    def setUp(self):
        """Set up a user and the login endpoint."""
        cache.clear()
        self.client = APIClient()
        self.login_url = reverse("users:login")
        self.user = User.objects.create(username="loginuser", email="login@example.com")
        self.user.set_password("password123")
        self.user.save()

    def _login(self, email: str, password: str):
        """POST login credentials and return the response."""
        return self.client.post(
            self.login_url,
            {"email": email, "password": password},
            format="json",
        )

    def test_wrong_password_returns_generic_message(self):
        """A bad password returns a generic 400 instead of a redirect."""
        response = self._login("login@example.com", "wrongpass")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unable to log in", str(response.data))

    def test_unknown_email_returns_generic_message(self):
        """An unknown email is indistinguishable from a wrong password."""
        response = self._login("nobody@example.com", "whatever")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Unable to log in", str(response.data))

    def test_login_is_locked_after_max_failed_attempts(self):
        """Enough failed attempts lock the account even for the right password."""
        for _ in range(LOGIN_LOCKOUT_MAX_ATTEMPTS):
            self._login("login@example.com", "wrongpass")
        response = self._login("login@example.com", "password123")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class TestUsersListView(TestCase):
    """The user list is restricted to staff and paginated."""

    def setUp(self):
        """Set up a normal user, a staff user, and the list endpoint."""
        cache.clear()
        self.client = APIClient()
        self.url = reverse("users:user-list")
        self.normal = User.objects.create(username="normal", email="normal@example.com")
        self.staff = User.objects.create(
            username="staff", email="staff@example.com", is_staff=True
        )

    def test_unauthenticated_user_is_rejected(self):
        """Anonymous requests are rejected."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_authenticated_non_staff_user_is_forbidden(self):
        """Regular authenticated users cannot list the user table."""
        self.client.force_authenticate(user=self.normal)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_staff_user_gets_paginated_results(self):
        """Staff can list users and receive the paginated envelope."""
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("results", response.data)
        usernames = [user["username"] for user in response.data["results"]]
        self.assertIn("normal", usernames)
        self.assertIn("staff", usernames)


class RetrieveUpdateAuthenticatedUserViewTest(TestCase):
    """Test cases for RetrieveUpdateAuthenticatedUserView."""

    def setUp(self):
        """Set up test user and client."""
        cache.clear()
        mail.outbox.clear()
        settings.EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
        self.client = APIClient()
        self.user = User.objects.create(
            username="testuser",
            email="test@example.com",
            is_email_verified=True,
        )
        self.user.set_password("testpass123")
        self.user.save()
        self.client.force_authenticate(user=self.user)
        self.url = reverse("users:retrieve_update_authenticated_user")

    def test_get_authenticated_user(self):
        """Test retrieving authenticated user details."""
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Ensure expected fields from UserSerializer are present
        self.assertEqual(response.data["email"], self.user.email)
        self.assertEqual(response.data["username"], self.user.username)
        self.assertEqual(response.data["first_name"], self.user.first_name)
        self.assertEqual(response.data["last_name"], self.user.last_name)
        self.assertEqual(response.data.get("nationality"), self.user.nationality)

    def test_get_unauthenticated(self):
        """Test retrieving user details without authentication."""
        self.client.force_authenticate(user=None)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_update_authenticated_user(self):
        """Test updating authenticated user details."""
        update_data = {
            "first_name": "Updated",
            "last_name": "Name",
            "nationality": "Uganda",
        }
        response = self.client.patch(self.url, update_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, update_data["first_name"])
        self.assertEqual(self.user.last_name, update_data["last_name"])
        self.assertEqual(self.user.nationality, update_data["nationality"])

    def test_email_change_requires_otp_reverification(self):
        """Changing the email resets verification and OTPs the new address."""
        data = {"email": "new@example.com", "password": "newpass123"}
        response = self.client.patch(self.url, data, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, "new@example.com")
        self.assertFalse(self.user.is_email_verified)
        self.assertEqual(response.data["is_email_verified"], False)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["new@example.com"])

    def test_update_without_email_change_keeps_verification(self):
        """Updating other fields does not trip re-verification."""
        response = self.client.patch(
            self.url, {"first_name": "Updated", "nationality": "Uganda"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertTrue(self.user.is_email_verified)
        self.assertEqual(len(mail.outbox), 0)

    def test_update_invalid_data(self):
        """Test updating user with invalid data."""
        # username is required and must be non-empty; send invalid username
        invalid_data = {"username": ""}
        response = self.client.patch(self.url, invalid_data, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_update_unauthenticated(self):
        """Test updating user details without authentication."""
        self.client.force_authenticate(user=None)
        response = self.client.patch(
            self.url, {"user": {"first_name": "X"}}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_update_with_speaker_profile(self):
        """Test updating user details along with speaker profile."""
        self.client.force_authenticate(self.user)
        sp = SpeakerProfile.objects.filter(user_account=self.user).first()
        payload = {
            "first_name": "Speaker",
            "last_name": "One",
            "speaker": {
                "id": sp.id if sp else None,
                "organization": "Acme Org",
                "short_bio": "Hello world",
                "user_account": self.user.id,
            },
        }

        response = self.client.patch(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check user updated
        self.user.refresh_from_db()
        self.assertEqual(self.user.first_name, "Speaker")
        self.assertEqual(self.user.last_name, "One")


class TestRegistrationBotProtection(TestCase):
    """Registration is throttled and gated behind a Turnstile check."""

    def setUp(self):
        """Set up the registration endpoint."""
        cache.clear()
        self.client = APIClient()
        self.url = reverse("users:register")

    def _payload(self, n=1, **extra):
        """Return a valid registration payload."""
        return {
            "email": f"bot{n}@example.com",
            "username": f"bot{n}",
            "password": "StrongPass123!",
            **extra,
        }

    @override_settings(TURNSTILE_SECRET_KEY="secret")
    def test_missing_turnstile_token_is_rejected(self):
        """With Turnstile configured, a request without a token is refused."""
        response = self.client.post(self.url, self._payload(), format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email="bot1@example.com").exists())

    @override_settings(TURNSTILE_SECRET_KEY="secret")
    @mock.patch("users.services.turnstile_services.requests.post")
    def test_invalid_turnstile_token_is_rejected(self, post):
        """A token Cloudflare rejects does not create an account."""
        post.return_value.json.return_value = {"success": False}
        response = self.client.post(
            self.url, self._payload(turnstile_token="bad"), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(User.objects.filter(email="bot1@example.com").exists())

    @override_settings(TURNSTILE_SECRET_KEY="secret")
    @mock.patch("users.services.turnstile_services.requests.post")
    def test_valid_turnstile_token_registers(self, post):
        """A token Cloudflare accepts lets registration proceed."""
        post.return_value.json.return_value = {"success": True}
        response = self.client.post(
            self.url, self._payload(turnstile_token="good"), format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_settings(TURNSTILE_SECRET_KEY="secret")
    def test_mobile_client_header_bypasses_turnstile(self):
        """Native mobile app requests bypass Turnstile via client platform header."""
        response = self.client.post(
            self.url,
            self._payload(turnstile_token=None),
            format="json",
            headers={"x-client-platform": "mobile-app"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(User.objects.filter(email="bot1@example.com").exists())

    @override_settings(TURNSTILE_SECRET_KEY="secret")
    def test_mobile_user_agent_bypasses_turnstile(self):
        """Native mobile app requests bypass Turnstile via User-Agent."""
        response = self.client.post(
            self.url,
            self._payload(n=2, turnstile_token=None),
            format="json",
            headers={"user-agent": "SpeakWise-Mobile/1.0.0 (iOS)"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(User.objects.filter(email="bot2@example.com").exists())

    def test_registration_is_throttled_per_ip(self):
        """The sixth signup within the hour from one IP is throttled."""
        statuses = [
            self.client.post(self.url, self._payload(n), format="json").status_code
            for n in range(6)
        ]
        self.assertEqual(statuses[:5], [status.HTTP_201_CREATED] * 5)
        self.assertEqual(statuses[5], status.HTTP_429_TOO_MANY_REQUESTS)


class PurgeFixtureMixin:
    """Builds a mix of stale, recent, verified and protected accounts."""

    def _user(self, name, days_old, **fields):
        """Create a user that joined ``days_old`` days ago."""
        user = User.objects.create(username=name, email=f"{name}@example.com", **fields)
        User.objects.filter(pk=user.pk).update(
            date_joined=timezone.now() - timedelta(days=days_old)
        )
        return user

    def setUp(self):
        """Create a mix of accounts."""
        self.stale = self._user("stale", 30)
        self.recent = self._user("recent", 1)
        self.verified = self._user("verified", 30, is_email_verified=True)
        self.logged_in = self._user("loggedin", 30, last_login=timezone.now())
        self.staff = self._user("staff", 30, is_staff=True)
        self.organizer = self._user("organizer", 30)
        OrganizationProfile.objects.create(owner=self.organizer, name="Org")


class TestPurgeUnverifiedUsers(PurgeFixtureMixin, TestCase):
    """purge_unverified_users only removes stale, never-used signups."""

    def test_dry_run_deletes_nothing(self):
        """Without --delete no account is removed."""
        call_command("purge_unverified_users")
        self.assertEqual(User.objects.count(), 6)

    def test_delete_removes_only_stale_unverified(self):
        """With --delete only the stale, unverified, never-used account goes."""
        with mock.patch(
            "users.management.commands.purge_unverified_users.Path"
        ) as path:
            path.return_value.open = mock.mock_open()
            call_command("purge_unverified_users", "--delete", "--yes")
        remaining = set(User.objects.values_list("username", flat=True))
        self.assertEqual(
            remaining, {"recent", "verified", "loggedin", "staff", "organizer"}
        )

    def test_delete_aborts_without_confirmation(self):
        """Answering anything but 'yes' leaves every account in place."""
        with (
            mock.patch("users.management.commands.purge_unverified_users.Path") as path,
            mock.patch("builtins.input", return_value="no"),
            self.assertRaises(CommandError),
        ):
            path.return_value.open = mock.mock_open()
            call_command("purge_unverified_users", "--delete")
        self.assertEqual(User.objects.count(), 6)


@override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {
            "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        },
    }
)
class TestPurgeUnverifiedAdminView(PurgeFixtureMixin, TestCase):
    """The admin purge page previews first and only deletes on confirm."""

    def setUp(self):
        """Add a superuser and a plain staff user on top of the base accounts."""
        super().setUp()
        self.superuser = User.objects.create_superuser(
            username="root", email="root@example.com", password="pass12345"
        )
        self.url = reverse("admin:users_user_purge_unverified")

    def test_preview_lists_stale_accounts_without_deleting(self):
        """GET shows the matching accounts and removes nothing."""
        self.client.force_login(self.superuser)
        response = self.client.get(self.url)
        self.assertContains(response, "stale@example.com")
        self.assertNotContains(response, "recent@example.com")
        self.assertTrue(User.objects.filter(pk=self.stale.pk).exists())

    def test_confirm_deletes_and_returns_csv_backup(self):
        """POST with confirm deletes stale accounts and downloads a CSV."""
        self.client.force_login(self.superuser)
        response = self.client.post(self.url, {"days": 30, "confirm": "yes"})
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn("stale@example.com", response.content.decode())
        self.assertFalse(User.objects.filter(pk=self.stale.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.organizer.pk).exists())
        self.assertTrue(User.objects.filter(pk=self.recent.pk).exists())

    def test_post_without_confirm_does_not_delete(self):
        """A POST lacking the confirm flag only re-renders the preview."""
        self.client.force_login(self.superuser)
        self.client.post(self.url, {"days": 30})
        self.assertTrue(User.objects.filter(pk=self.stale.pk).exists())

    def test_non_superuser_staff_cannot_purge(self):
        """Staff who are not superusers are redirected and nothing is deleted."""
        self.client.force_login(self.staff)
        self.client.post(self.url, {"days": 30, "confirm": "yes"})
        self.assertTrue(User.objects.filter(pk=self.stale.pk).exists())


class TestDeleteAuthenticatedUserView(TestCase):
    """Ensure authenticated users can permanently delete their own account."""

    def setUp(self):
        """Create a test user and obtain the delete endpoints."""
        self.user = User.objects.create_user(
            username="delete_me",
            email="deleteme@example.com",
            password="StrongPassword123!",
            is_email_verified=True,
        )
        self.me_url = reverse("users:retrieve_update_authenticated_user")
        self.alias_url = reverse("users:delete-account")

    def test_unauthenticated_delete_is_rejected(self):
        """Anonymous requests cannot delete an account."""
        response = self.client.delete(self.me_url)
        self.assertEqual(response.status_code, 401)
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())

    def test_authenticated_user_can_delete_via_me_endpoint(self):
        """Authenticated user can permanently delete their account via DELETE /users/me/."""
        from rest_framework.test import APIClient

        api_client = APIClient()
        api_client.force_authenticate(user=self.user)
        response = api_client.delete(self.me_url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())

    def test_authenticated_user_can_delete_via_alias_endpoint(self):
        """Authenticated user can delete their account via DELETE /users/auth/delete-account/."""
        from rest_framework.test import APIClient

        api_client = APIClient()
        api_client.force_authenticate(user=self.user)
        response = api_client.delete(self.alias_url)
        self.assertEqual(response.status_code, 204)
        self.assertFalse(User.objects.filter(pk=self.user.pk).exists())
