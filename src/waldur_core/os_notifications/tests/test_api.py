from datetime import timedelta

from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.authentication import refresh_token
from waldur_core.core.permissions import IsOwnSignIn
from waldur_core.os_notifications.models import VapidKey, WebPushSubscription
from waldur_core.os_notifications.tests.factories import WebPushSubscriptionFactory
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.structure.tests import factories as structure_factories

CONFIG_URL = "/api/os-notifications/config/"
SUBSCRIBE_URL = "/api/os-notifications/subscriptions/"
UNSUBSCRIBE_URL = "/api/os-notifications/subscriptions/unsubscribe/"
ENDPOINT = "https://fcm.googleapis.com/fcm/send/abc123"


def subscription(endpoint=ENDPOINT, **extra):
    return {
        "endpoint": endpoint,
        "keys": {"p256dh": "BNcRdreALRFXTkOOUHK1EtK2", "auth": "tBHItJI5svbpez7K"},
        **extra,
    }


@override_config(PUSH_NOTIFICATIONS_ENABLED=True)
class OsNotificationsApiTest(test.APITestCase):
    def setUp(self):
        self.alice = structure_factories.UserFactory()
        self.bob = structure_factories.UserFactory()
        self.client.force_authenticate(self.alice)

    def subscribe(self, data=None):
        return self.client.post(SUBSCRIBE_URL, data or subscription(), format="json")

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_config_disabled_hides_key(self):
        response = self.client.get(CONFIG_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"enabled": False, "vapid_public_key": None})
        self.assertFalse(VapidKey.objects.exists())

    def test_config_enabled_returns_key(self):
        response = self.client.get(CONFIG_URL)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["enabled"])
        self.assertEqual(
            response.data["vapid_public_key"], VapidKey.objects.get().public_key
        )

    def test_subscribe_creates_then_upserts(self):
        first = self.subscribe(subscription(user_agent="Firefox"))
        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        self.assertEqual(
            set(first.data), {"uuid", "endpoint", "created", "last_seen_at"}
        )
        row = WebPushSubscription.objects.get()
        self.assertEqual(row.user, self.alice)
        self.assertEqual(row.user_agent, "Firefox")
        WebPushSubscription.objects.filter(pk=row.pk).update(
            last_seen_at=timezone.now() - timedelta(days=1), failures=4
        )
        seen_before = WebPushSubscription.objects.get().last_seen_at

        second = self.subscribe()

        self.assertEqual(second.status_code, status.HTTP_200_OK, second.data)
        self.assertEqual(WebPushSubscription.objects.count(), 1)
        self.assertEqual(second.data["uuid"], row.uuid.hex)
        self.assertGreater(WebPushSubscription.objects.get().last_seen_at, seen_before)
        self.assertEqual(WebPushSubscription.objects.get().failures, 0)

    def test_subscribe_moves_endpoint_to_new_user(self):
        # A shared computer: Alice signed out, Bob signed in on the same browser.
        self.subscribe()
        self.client.force_authenticate(self.bob)

        response = self.subscribe()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(WebPushSubscription.objects.get().user, self.bob)
        self.assertEqual(WebPushSubscription.objects.filter(user=self.alice).count(), 0)

    def test_subscribe_again_starts_the_failure_count_afresh(self):
        # Failures counted against Alice's keys, or the browser's old ones, must
        # not count towards deleting the renewed subscription.
        self.subscribe(subscription(user_agent="Firefox"))
        WebPushSubscription.objects.update(failures=4)
        self.client.force_authenticate(self.bob)

        response = self.subscribe()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        row = WebPushSubscription.objects.get()
        self.assertEqual(row.user, self.bob)
        self.assertEqual(row.failures, 0)
        self.assertEqual(row.user_agent, "")

    def test_subscribe_rejects_disallowed_endpoint(self):
        response = self.subscribe(subscription("https://evil.example.com/push/abc"))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("endpoint", response.data)
        self.assertFalse(WebPushSubscription.objects.exists())

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_subscribe_refused_when_disabled(self):
        response = self.subscribe()

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(WebPushSubscription.objects.exists())
        self.assertEqual(self.client.get(CONFIG_URL).status_code, status.HTTP_200_OK)

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_unsubscribe_works_when_disabled(self):
        # Turning push off in the browser must still be able to drop the row.
        WebPushSubscriptionFactory(user=self.alice, endpoint=ENDPOINT)

        response = self.client.post(
            UNSUBSCRIBE_URL, {"endpoint": ENDPOINT}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(WebPushSubscription.objects.exists())

    def assert_all_routes_refused(self):
        for response in (
            self.client.get(CONFIG_URL),
            self.subscribe(),
            self.client.post(UNSUBSCRIBE_URL, {"endpoint": ENDPOINT}, format="json"),
        ):
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
            # Not some other check that happens to refuse the same request.
            self.assertEqual(response.data["detail"], IsOwnSignIn.message)
        self.assertFalse(WebPushSubscription.objects.exists())

    @override_config(PAT_ENABLED=True)
    def test_delegated_caller_refused_with_personal_access_token(self):
        use_pat(self.client, self.alice)
        self.assert_all_routes_refused()

    def test_delegated_caller_refused_when_impersonating(self):
        staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(None)
        self.client.credentials(
            HTTP_AUTHORIZATION="Token " + refresh_token(staff).key,
            HTTP_X_IMPERSONATED_USER_UUID=self.alice.uuid.hex,
        )
        self.assert_all_routes_refused()

    def test_api_token_is_accepted(self):
        self.client.force_authenticate(None)
        self.client.credentials(
            HTTP_AUTHORIZATION="Token " + refresh_token(self.alice).key
        )
        self.assertEqual(self.subscribe().status_code, status.HTTP_201_CREATED)

    def test_cap_drops_least_recently_seen(self):
        now = timezone.now()
        rows = [
            WebPushSubscriptionFactory(
                user=self.alice, last_seen_at=now - timedelta(hours=hours)
            )
            for hours in range(1, 21)
        ]
        oldest = rows[-1]
        other_users_row = WebPushSubscriptionFactory(
            user=self.bob, last_seen_at=now - timedelta(days=30)
        )

        response = self.subscribe()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            WebPushSubscription.objects.filter(user=self.alice).count(), 20
        )
        self.assertFalse(WebPushSubscription.objects.filter(pk=oldest.pk).exists())
        self.assertTrue(WebPushSubscription.objects.filter(endpoint=ENDPOINT).exists())
        self.assertTrue(
            WebPushSubscription.objects.filter(pk=other_users_row.pk).exists()
        )

    def test_unsubscribe_own(self):
        self.subscribe()

        response = self.client.post(
            UNSUBSCRIBE_URL, {"endpoint": ENDPOINT}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(WebPushSubscription.objects.exists())

    def test_unsubscribe_only_own(self):
        self.subscribe()
        self.client.force_authenticate(self.bob)

        response = self.client.post(
            UNSUBSCRIBE_URL, {"endpoint": ENDPOINT}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(WebPushSubscription.objects.get().user, self.alice)

    def test_unsubscribe_unknown_endpoint_is_204(self):
        # Also for a host no longer on the allowlist: the row must stay removable.
        response = self.client.post(
            UNSUBSCRIBE_URL,
            {"endpoint": "https://retired.example.com/push/abc"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_anonymous_refused(self):
        self.client.force_authenticate(None)

        for response in (
            self.client.get(CONFIG_URL),
            self.subscribe(),
            self.client.post(UNSUBSCRIBE_URL, {"endpoint": ENDPOINT}, format="json"),
        ):
            self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
