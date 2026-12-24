"""Step-up re-authentication before a secret that works outside Waldur is revealed.

The API token is what every sign-in returns, so holding it, or a session, is
not enough to take a resource API key or an initial password: the request needs
a grant for the reveal. A personal access token issued with the reveal scope
and an OIDC access token go through without one; staff impersonating the user
never do. Once used, a reveal grant keeps revealing the same kind of secret for
REAUTHENTICATION_REVEAL_REUSE_SECONDS from that first use.
"""

from datetime import timedelta
from typing import Any, cast

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test
from rest_framework.authtoken.models import Token
from rest_framework.reverse import reverse

from waldur_core.configuration.testing import override_config
from waldur_core.core import encryption
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.models import ReauthenticationGrant
from waldur_core.core.tests.helpers import ApiTestCaseHost, create_pat, reauthenticated
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.fixtures import MarketplaceFixture

PASSWORD = "Correct-Horse-Battery-9"
PASSWORD_URL = "/api/reauthentication/password/"
IMPERSONATED_USER_HEADER = settings.WALDUR_CORE["REQUEST_HEADER_IMPERSONATED_USER_UUID"]
REVEAL_API_KEY = ReauthenticationAction.REVEAL_API_KEY
REVEAL_INITIAL_PASSWORD = ReauthenticationAction.REVEAL_INITIAL_PASSWORD


def create_api_key(resource, user, secret):
    """An OK key assigned to ``user``, so it is theirs to reveal."""
    return models.ResourceApiKey.objects.create(
        resource=resource,
        client_id=f"cid-{secret}",
        key_ciphertext=encryption.encrypt_value(secret),
        state=models.ResourceApiKey.States.OK,
        user=user,
    )


def create_offering_user(user, secret):
    """As in test_offering_user_initial_password: an account on an offering
    with offering users, which its own user finds."""
    offering = factories.OfferingFactory(
        shared=True,
        plugin_options={"service_provider_can_create_offering_user": True},
    )
    return models.OfferingUser.objects.create(
        offering=offering,
        user=user,
        username=f"{offering.uuid.hex}@example.org",
        initial_password_ciphertext=encryption.encrypt_value(secret),
    )


def initial_password_reveal_url(offering_user):
    return (
        factories.OfferingUserFactory.get_url(offering_user)
        + "reveal_initial_password/"
    )


class GuardedRevealMixin(ApiTestCaseHost):
    """What holds for every reveal. A subclass names the secret, its owner,
    the reveal's URL and action, and how to make its stored value unreadable."""

    action: ReauthenticationAction
    other_action: ReauthenticationAction
    secret: str
    revealed_event: str

    def make_secret(self):
        raise NotImplementedError

    def make_secret_unreadable(self):
        raise NotImplementedError

    def url(self):
        raise NotImplementedError

    def other_url(self):
        raise NotImplementedError

    def setUp(self):
        super().setUp()
        # The login lockout counters live in the cache.
        cache.clear()
        self.fixture = MarketplaceFixture()
        self.user = self.fixture.admin
        self.user.set_password(PASSWORD)
        self.user.save()
        self.make_secret()
        self.sign_in(self.user)

    def tearDown(self):
        cache.clear()
        super().tearDown()

    def sign_in(self, user, **credentials):
        token, _ = Token.objects.get_or_create(user=user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}", **credentials)

    def reveal(self, **headers):
        return self.client.post(self.url(), **headers)

    def password_grant(self, action=None):
        response = self.client.post(
            PASSWORD_URL,
            {"action": str(action or self.action), "password": PASSWORD},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return {"HTTP_X_REAUTHENTICATION_GRANT": response.data["grant"]}

    def revealed(self):
        return Event.objects.filter(event_type=self.revealed_event)

    def assert_challenge(self, response, methods=("password",)):
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data["code"], "reauthentication_required")
        self.assertEqual(response.data["action"], str(self.action))
        self.assertEqual(response.data["methods"], list(methods))
        # The client may keep the grant it gets for this long.
        self.assertEqual(response.data["reuse_seconds"], 600)
        self.assertEqual(
            response["WWW-Authenticate"],
            'Token error="insufficient_user_authentication"',
        )
        self.assertNotIn(self.secret, str(response.data))
        self.assertFalse(self.revealed().exists())

    def refusals(self):
        return Event.objects.filter(event_type=EventType.REAUTHENTICATION_REFUSED)

    def test_the_api_token_alone_gets_the_challenge(self):
        response = self.reveal()

        self.assert_challenge(response)

    def test_a_request_without_a_grant_is_not_recorded_as_refused(self):
        # HomePort sends a kept grant only after the first request is
        # challenged, so every reuse starts with a request that carries none.
        # Recording each of those would fill the user's log with refusals that
        # were never real.
        self.reveal()
        grant = self.password_grant()
        self.reveal(**grant)

        self.assertFalse(self.refusals().exists())
        self.assertEqual(
            Event.objects.filter(
                event_type=EventType.REAUTHENTICATION_GRANT_USED
            ).count(),
            1,
        )

    def test_a_grant_that_is_not_valid_is_recorded_as_refused(self):
        self.assert_challenge(self.reveal(HTTP_X_REAUTHENTICATION_GRANT="not-a-grant"))

        refusal = self.refusals().get()
        self.assertEqual(refusal.context["reauthentication_action"], str(self.action))
        self.assertEqual(
            refusal.context["reauthentication_refusal"],
            "the re-authentication grant is not valid for it",
        )

    def test_a_session_alone_gets_the_challenge(self):
        self.client.credentials()
        self.client.force_login(self.user)

        self.assert_challenge(self.reveal())

    def test_confirming_the_password_reveals_it(self):
        grant = self.password_grant()

        response = self.reveal(**grant)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.secret, str(response.data))
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(self.revealed().count(), 1)
        used = Event.objects.get(event_type=EventType.REAUTHENTICATION_GRANT_USED)
        self.assertEqual(used.context["reauthentication_action"], str(self.action))

    def assert_challenge_after_reveals(self, response, revealed=1):
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(response.data["action"], str(self.action))
        self.assertEqual(self.revealed().count(), revealed)

    def test_the_grant_keeps_revealing_within_the_reuse_window(self):
        # A reload of the inference playground, or a second key, within the
        # window asks nothing; each reveal is still recorded.
        grant = self.password_grant()

        self.assertEqual(self.reveal(**grant).status_code, status.HTTP_200_OK)
        response = self.reveal(**grant)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.secret, str(response.data))
        self.assertEqual(self.revealed().count(), 2)
        self.assertEqual(
            Event.objects.filter(
                event_type=EventType.REAUTHENTICATION_GRANT_USED
            ).count(),
            2,
        )

    @override_config(
        REAUTHENTICATION_REVEAL_REUSE_SECONDS=600,
        REAUTHENTICATION_GRANT_LIFETIME_SECONDS=300,
    )
    def test_the_window_runs_from_the_first_use_and_reuse_does_not_extend_it(self):
        start = timezone.now()
        with freeze_time(start):
            grant = self.password_grant()
        # Used after its lifetime would have left it 1 minute: the window,
        # not the lifetime, now says how long it works.
        with freeze_time(start + timedelta(minutes=4)):
            self.assertEqual(self.reveal(**grant).status_code, status.HTTP_200_OK)
        with freeze_time(start + timedelta(minutes=13)):
            self.assertEqual(self.reveal(**grant).status_code, status.HTTP_200_OK)
        # 10 minutes after the first use, although it was used 1 minute ago.
        with freeze_time(start + timedelta(minutes=14, seconds=1)):
            self.assert_challenge_after_reveals(self.reveal(**grant), revealed=2)

    @override_config(REAUTHENTICATION_GRANT_LIFETIME_SECONDS=300)
    def test_an_unused_grant_still_expires_with_its_lifetime(self):
        start = timezone.now()
        with freeze_time(start):
            grant = self.password_grant()
        with freeze_time(start + timedelta(minutes=5, seconds=1)):
            self.assert_challenge(self.reveal(**grant))

    @override_config(REAUTHENTICATION_REVEAL_REUSE_SECONDS=0)
    def test_a_window_of_zero_makes_the_grant_single_use(self):
        grant = self.password_grant()

        self.assertEqual(self.reveal(**grant).status_code, status.HTTP_200_OK)

        response = self.reveal(**grant)
        self.assert_challenge_after_reveals(response)
        # So the challenge tells the client there is nothing to keep.
        self.assertEqual(response.data["reuse_seconds"], 0)

    @override_config(REAUTHENTICATION_REVEAL_REUSE_SECONDS=-5)
    def test_a_negative_window_means_no_reuse(self):
        grant = self.password_grant()

        self.assertEqual(self.reveal(**grant).status_code, status.HTTP_200_OK)

        response = self.reveal(**grant)
        self.assert_challenge_after_reveals(response)
        self.assertEqual(response.data["reuse_seconds"], 0)

    def test_a_used_grant_never_reveals_the_other_secret(self):
        grant = reauthenticated(self.user, self.other_action)
        self.assertEqual(
            self.client.post(self.other_url(), **grant).status_code,
            status.HTTP_200_OK,
        )

        self.assert_challenge(self.reveal(**grant))

    def test_a_grant_for_the_other_reveal_is_refused(self):
        self.assert_challenge(
            self.reveal(**reauthenticated(self.user, self.other_action))
        )

    def test_a_reveal_that_fails_leaves_the_grant_unused(self):
        self.make_secret_unreadable()
        grant = self.password_grant()

        response = self.reveal(**grant)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertTrue(
            ReauthenticationGrant.objects.filter(
                user=self.user, action=self.action, used_at__isnull=True
            ).exists()
        )

    def test_staff_impersonating_the_user_are_refused_even_with_its_grant(self):
        grant = reauthenticated(self.user, self.action)
        self.sign_in(
            self.fixture.staff, **{IMPERSONATED_USER_HEADER: self.user.uuid.hex}
        )

        response = self.reveal(**grant)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("impersonating", str(response.data))
        self.assertFalse(self.revealed().exists())

    def test_an_oidc_access_token_reveals_it_without_a_grant(self):
        # With OIDC_ACCESS_TOKEN_ENABLED it is what HomePort signs in with, and
        # it cannot obtain a grant.
        self.client.credentials()
        self.client.force_authenticate(self.user, token=cast(Any, {"sub": "homeport"}))

        response = self.reveal()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.secret, str(response.data))

    def test_a_user_who_signs_in_only_through_an_identity_provider_is_waived(self):
        self.user.registration_method = "keycloak"
        self.user.set_unusable_password()
        self.user.save()

        response = self.reveal()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.secret, str(response.data))
        waived = Event.objects.get(event_type=EventType.REAUTHENTICATION_WAIVED)
        self.assertEqual(waived.context["reauthentication_action"], str(self.action))

    def test_a_local_account_without_a_method_is_not_waived(self):
        # Its password was removed: a token holder must not get through by
        # taking the user's method away.
        self.user.set_unusable_password()
        self.user.save()

        self.assert_challenge(self.reveal(), methods=())
        self.assertFalse(
            Event.objects.filter(event_type=EventType.REAUTHENTICATION_WAIVED).exists()
        )
        # Nothing the user could confirm would let it through: a real refusal.
        self.assertEqual(
            self.refusals().get().context["reauthentication_refusal"],
            "the user has no method to confirm their identity with",
        )


class ApiKeyRevealReauthenticationTest(GuardedRevealMixin, test.APITestCase):
    action = REVEAL_API_KEY
    other_action = REVEAL_INITIAL_PASSWORD
    secret = "sk-assigned-1"
    revealed_event = EventType.MARKETPLACE_RESOURCE_API_KEY_REVEALED

    def make_secret(self):
        self.key = create_api_key(self.fixture.resource, self.user, self.secret)

    def make_secret_unreadable(self):
        self.key.key_ciphertext = "gAAAAnot-a-real-token"
        self.key.save(update_fields=["key_ciphertext"])

    def url(self):
        return reverse(
            "marketplace-resource-api-key-reveal", kwargs={"uuid": self.key.uuid.hex}
        )

    def other_url(self):
        return initial_password_reveal_url(
            create_offering_user(self.user, "Other-initial.1")
        )

    def test_the_deprecated_get_is_guarded_too(self):
        self.assert_challenge(self.client.get(self.url()))

        response = self.client.get(
            self.url(), **reauthenticated(self.user, self.action)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_config(PAT_ENABLED=True)
    def test_an_access_token_issued_for_the_reveal_needs_no_grant(self):
        # The CI/CD flow: creating the token needed a grant already, and it
        # carries no scope but the reveal.
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(
            self.user, scopes=[PermissionEnum.REVEAL_RESOURCE_API_KEY.value]
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.reveal()

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["api_key"], self.secret)


class InitialPasswordRevealReauthenticationTest(GuardedRevealMixin, test.APITestCase):
    action = REVEAL_INITIAL_PASSWORD
    other_action = REVEAL_API_KEY
    secret = "Xk3-initial.Wa1"
    revealed_event = EventType.MARKETPLACE_OFFERING_USER_INITIAL_PASSWORD_REVEALED

    def make_secret(self):
        self.offering_user = create_offering_user(self.user, self.secret)

    def make_secret_unreadable(self):
        self.offering_user.initial_password_ciphertext = "gAAAAnot-a-real-token"
        self.offering_user.save(update_fields=["initial_password_ciphertext"])

    def url(self):
        return initial_password_reveal_url(self.offering_user)

    def other_url(self):
        key = create_api_key(self.fixture.resource, self.user, "sk-other-1")
        return reverse(
            "marketplace-resource-api-key-reveal", kwargs={"uuid": key.uuid.hex}
        )

    def test_a_get_is_not_a_reveal(self):
        response = self.client.get(
            self.url(), **reauthenticated(self.user, self.action)
        )

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertFalse(self.revealed().exists())

    @override_config(PAT_ENABLED=True)
    def test_an_access_token_is_refused_even_with_a_grant(self):
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(self.user, scopes=[])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        response = self.reveal(**reauthenticated(self.user, self.action))

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.revealed().exists())
