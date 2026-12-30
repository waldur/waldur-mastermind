from django.conf import settings
from django.test import TestCase

from waldur_core.configuration import config
from waldur_core.os_notifications import endpoints
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.tests.factories import WebPushSubscriptionFactory


class EndpointAllowlistTest(TestCase):
    def test_is_allowed(self):
        for url in (
            "https://fcm.googleapis.com/fcm/send/x",
            "https://updates.push.services.mozilla.com/wpush/v2/x",
            "https://web.push.apple.com/x",
            "https://wns2-db5p.notify.windows.com/w/?token=x",
        ):
            with self.subTest(url=url):
                self.assertTrue(endpoints.is_allowed(url))

        for url in (
            "http://fcm.googleapis.com/x",
            "https://evil.com/x",
            "https://fcm.googleapis.com.evil.com/x",
            "https://notify.windows.com.evil.com/x",
            "https://127.0.0.1/x",
            "not a url",
            "https://fcm.googleapis.com@evil.com/x",
            "https://user@fcm.googleapis.com/x",
            "https://fcm.googleapis.com:8443/x",
            "https://evil.com\\.notify.windows.com/x",
            "https://evil.com;.notify.windows.com/x",
            "https://.notify.windows.com/x",
        ):
            with self.subTest(url=url):
                self.assertFalse(endpoints.is_allowed(url))

    def test_redact_hides_token(self):
        token = "dGhpcy1pcy1hLWxvbmctcHVzaC1zdWJzY3JpcHRpb24tdG9rZW4"
        url = f"https://fcm.googleapis.com/fcm/send/{token}"

        redacted = endpoints.redact(url)

        self.assertIn("fcm.googleapis.com", redacted)
        self.assertNotIn(f"/fcm/send/{token}", redacted)
        self.assertNotIn(token, redacted)


class WebPushSubscriptionTest(TestCase):
    def test_str_does_not_print_the_endpoint(self):
        subscription = WebPushSubscriptionFactory()

        self.assertNotIn(subscription.endpoint, str(subscription))

    def test_deleting_user_deletes_subscriptions(self):
        subscription = WebPushSubscriptionFactory()

        subscription.user.delete()

        self.assertFalse(WebPushSubscription.objects.exists())


class SwitchTest(TestCase):
    def test_switch_defaults_off_and_is_public(self):
        self.assertIs(config.PUSH_NOTIFICATIONS_ENABLED, False)
        self.assertIn("PUSH_NOTIFICATIONS_ENABLED", settings.PUBLIC_CONSTANCE_SETTINGS)
