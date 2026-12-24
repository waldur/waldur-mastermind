from typing import Any, cast

from django.db import connection
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time
from rest_framework import status, test
from rest_framework.authtoken.models import Token

from waldur_core.core.tests.helpers import create_pat
from waldur_core.logging import models as logging_models
from waldur_core.structure.tests import factories, fixtures
from waldur_core.users import models


class CookieConsentTest(test.APITestCase):
    """A person gives, refuses and withdraws their own cookie consent."""

    def setUp(self):
        self.fixture = fixtures.UserFixture()
        self.user = self.fixture.user
        self.me_url = factories.UserFactory.get_list_url("me")
        self.url = factories.UserFactory.get_list_url("me/cookie-consent")

    def decide(self, analytics):
        return self.client.put(self.url, {"analytics": analytics}, format="json")

    def consent_events(self, user=None):
        return logging_models.Event.objects.filter(
            event_type="cookie_consent_updated",
            context__affected_user_uuid=(user or self.user).uuid.hex,
        )

    def test_me_reports_no_decision_before_the_person_decides(self):
        self.client.force_authenticate(self.user)

        response = self.client.get(self.me_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["cookie_consent"],
            {"analytics": None, "version": "", "modified": None},
        )

    def test_person_accepts_analytics(self):
        self.client.force_authenticate(self.user)

        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["analytics"], True)
        self.assertEqual(response.data["version"], "")
        self.assertIsNotNone(response.data["modified"])
        self.assertIs(models.CookieConsent.objects.get(user=self.user).analytics, True)
        self.assertIs(
            self.client.get(self.me_url).data["cookie_consent"]["analytics"], True
        )

    def test_person_refuses_analytics(self):
        self.client.force_authenticate(self.user)

        response = self.decide(False)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["analytics"], False)
        self.assertIs(models.CookieConsent.objects.get(user=self.user).analytics, False)
        self.assertIs(
            self.client.get(self.me_url).data["cookie_consent"]["analytics"], False
        )

    def test_person_withdraws_consent(self):
        self.client.force_authenticate(self.user)
        self.decide(True)

        response = self.decide(False)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["analytics"], False)
        consent = models.CookieConsent.objects.get(user=self.user)
        self.assertIs(consent.analytics, False)
        self.assertIs(
            self.client.get(self.me_url).data["cookie_consent"]["analytics"], False
        )

    def test_person_decides_with_their_own_api_token(self):
        # How the portal calls it: the user's Waldur API token, not a session.
        token, _ = Token.objects.get_or_create(user=self.user)
        self.client.credentials(HTTP_AUTHORIZATION="Token " + token.key)

        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(models.CookieConsent.objects.get(user=self.user).analytics, True)

    def test_decision_must_be_yes_or_no(self):
        self.client.force_authenticate(self.user)

        for payload in ({}, {"analytics": None}):
            response = self.client.put(self.url, payload, format="json")
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_null_cannot_wipe_a_decision(self):
        # "Not asked" is not something a person can go back to.
        self.client.force_authenticate(self.user)
        self.decide(True)

        response = self.decide(None)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIs(models.CookieConsent.objects.get(user=self.user).analytics, True)

    def test_decision_applies_only_to_the_caller(self):
        other = factories.UserFactory()
        self.client.force_authenticate(self.user)

        self.decide(True)

        self.assertFalse(models.CookieConsent.objects.filter(user=other).exists())

    def test_anonymous_cannot_record_a_decision(self):
        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_staff_impersonating_the_person_cannot_decide_for_them(self):
        staff = self.fixture.staff
        token, _ = Token.objects.get_or_create(user=staff)
        self.client.credentials(
            HTTP_AUTHORIZATION="Token " + token.key,
            HTTP_X_IMPERSONATED_USER_UUID=self.user.uuid.hex,
        )

        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_personal_access_token_cannot_decide(self):
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        _, plaintext = create_pat(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {plaintext}")

        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("own sign-in", str(response.data["detail"]))
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_another_applications_token_cannot_decide(self):
        # An OIDC access token, which may belong to another client of the
        # identity provider, arrives as its claims.
        self.client.force_authenticate(self.user, token=cast(Any, {"sub": "someone"}))

        response = self.decide(True)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("own sign-in", str(response.data["detail"]))
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_staff_can_read_the_decision_but_not_change_it(self):
        models.CookieConsent.objects.create(user=self.user, analytics=False)
        self.client.force_authenticate(self.fixture.staff)
        url = factories.UserFactory.get_url(self.user)

        self.assertIs(self.client.get(url).data["cookie_consent"]["analytics"], False)
        response = self.client.patch(
            url, {"cookie_consent": {"analytics": True}}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["cookie_consent"]["analytics"], False)
        self.assertIs(models.CookieConsent.objects.get(user=self.user).analytics, False)

    def test_staff_cannot_create_a_decision_through_the_user_endpoint(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.UserFactory.get_url(self.user)

        response = self.client.patch(
            url, {"cookie_consent": {"analytics": True}}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["cookie_consent"]["analytics"])
        self.assertFalse(models.CookieConsent.objects.exists())

    def test_support_can_read_the_decision(self):
        models.CookieConsent.objects.create(user=self.user, analytics=True)
        self.client.force_authenticate(self.fixture.global_support)

        response = self.client.get(factories.UserFactory.get_url(self.user))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIs(response.data["cookie_consent"]["analytics"], True)

    def test_person_reads_their_decision_on_their_own_profile(self):
        models.CookieConsent.objects.create(user=self.user, analytics=True)
        self.client.force_authenticate(self.user)

        response = self.client.get(factories.UserFactory.get_url(self.user))

        self.assertIs(response.data["cookie_consent"]["analytics"], True)

    def test_other_users_do_not_see_the_decision(self):
        project = fixtures.ProjectFixture()
        member = project.admin
        models.CookieConsent.objects.create(user=member, analytics=True)
        self.client.force_authenticate(project.owner)

        response = self.client.get(factories.UserFactory.get_url(member))

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("cookie_consent", response.data)

    def test_staff_user_list_reads_decisions_without_a_query_per_user(self):
        for _ in range(3):
            user = factories.UserFactory()
            models.CookieConsent.objects.create(user=user, analytics=True)
        self.client.force_authenticate(self.fixture.staff)
        url = factories.UserFactory.get_list_url()

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Joined into the user query, not fetched row by row.
        consent_queries = [
            q
            for q in queries.captured_queries
            if 'FROM "users_cookieconsent"' in q["sql"]
        ]
        self.assertEqual(consent_queries, [])

    def test_each_change_is_logged(self):
        self.client.force_authenticate(self.user)

        self.decide(True)
        self.decide(False)

        messages = list(
            self.consent_events().order_by("created").values_list("message", flat=True)
        )
        self.assertEqual(len(messages), 2)
        self.assertIn("accepted", messages[0])
        self.assertIn("refused", messages[1])

    def test_repeating_the_same_decision_is_not_logged_again(self):
        self.client.force_authenticate(self.user)

        self.decide(True)
        self.decide(True)

        self.assertEqual(self.consent_events().count(), 1)

    def test_repeating_the_same_decision_leaves_it_untouched(self):
        # Stamping a policy version later has to change this: a repeated
        # answer under a new version must then be saved.
        self.client.force_authenticate(self.user)
        with freeze_time("2026-01-01"):
            self.decide(True)
        with freeze_time("2026-01-02"):
            response = self.decide(True)

        consent = models.CookieConsent.objects.get(user=self.user)
        self.assertEqual(consent.modified.date().isoformat(), "2026-01-01")
        self.assertEqual(response.data["modified"], consent.modified)
