import logging
import os
import string
import subprocess
import sys
from datetime import UTC, datetime
from typing import Any
from unittest import mock

import requests
import sentry_sdk
from celery.exceptions import Retry
from django.conf import settings
from django.core.exceptions import ValidationError
from django.test import SimpleTestCase, TestCase
from freezegun import freeze_time
from py_vapid import Vapid01
from pywebpush import WebPushException
from pywebpush import webpush as real_webpush
from rest_framework.test import APITestCase
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.transport import Transport

from waldur_core.configuration.testing import override_config
from waldur_core.os_notifications import gates, sender, tasks
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.tests.factories import WebPushSubscriptionFactory
from waldur_core.structure.tests import factories as structure_factories

TOKEN = "secret-push-token-0123456789"


def make_notification(**overrides):
    fields: dict[str, Any] = dict(
        title="Alice Smith mentioned you",
        body="Waldur",
        url="https://portal.example.com/projects/abc/communication/",
        tag="room:!abc:hs",
        kind="test",
        ttl=3600,
        data={"room_uuid": "abc", "event_id": "$ev"},
    )
    fields.update(overrides)
    return sender.Notification(**fields)


class _Events(Transport):
    def __init__(self):
        super().__init__()
        self.events = []

    def capture_envelope(self, envelope):
        self.events.extend(item.payload.json for item in envelope.items)


def http_error(status_code, headers=None):
    response = requests.Response()
    response.status_code = status_code
    response.headers.update(headers or {})
    return WebPushException("Push failed", response=response)


class PayloadTest(SimpleTestCase):
    @freeze_time("2026-11-10 12:00:00", tz_offset=0)
    def test_payload_shape(self):
        notification = make_notification()

        self.assertEqual(
            sender.payload(notification),
            {
                "web_push": 8030,
                "mutable": True,
                "notification": {
                    "title": "Alice Smith mentioned you",
                    "body": "Waldur",
                    "navigate": notification.url,
                    "tag": "room:!abc:hs",
                    "silent": False,
                },
                "waldur": {
                    "v": 1,
                    "kind": "test",
                    "exp": int(datetime(2026, 11, 10, 12, tzinfo=UTC).timestamp())
                    + 3600,
                    "room_uuid": "abc",
                    "event_id": "$ev",
                },
            },
        )

    def test_topic_is_short_and_stable(self):
        url_safe = set(string.ascii_letters + string.digits + "-_")
        first = sender.topic("room:!abc:hs")

        self.assertLessEqual(len(first), 32)
        self.assertTrue(set(first) <= url_safe)
        self.assertEqual(first, sender.topic("room:!abc:hs"))
        self.assertNotEqual(first, sender.topic("room:!other:hs"))


class SendTest(TestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.subscriptions = WebPushSubscriptionFactory.create_batch(2, user=self.user)
        WebPushSubscriptionFactory()

    @override_config(PUSH_NOTIFICATIONS_ENABLED=True)
    @mock.patch("waldur_core.os_notifications.tasks.deliver.delay")
    def test_send_queues_one_task_per_subscription(self, delay):
        notification = make_notification(urgency="high")

        queued = sender.send(self.user, notification)

        self.assertEqual(queued, 2)
        self.assertEqual(
            sorted(call.args[0] for call in delay.call_args_list),
            sorted(s.pk for s in self.subscriptions),
        )
        _, user_pk, payload, ttl, urgency, topic = delay.call_args.args
        self.assertEqual(user_pk, self.user.pk)
        self.assertEqual(payload["notification"]["title"], notification.title)
        self.assertEqual(ttl, 3600)
        self.assertEqual(urgency, "high")
        self.assertEqual(topic, sender.topic(notification.tag))

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    @mock.patch("waldur_core.os_notifications.tasks.deliver.delay")
    def test_send_noop_when_disabled(self, delay):
        self.assertEqual(sender.send(self.user, make_notification()), 0)
        delay.assert_not_called()


@override_config(PUSH_NOTIFICATIONS_ENABLED=True)
class DeliverTest(TestCase):
    def setUp(self):
        # The payload's exp and the ttl sent are counted against the clock.
        freezer = freeze_time("2026-11-10 12:00:00")
        self.frozen = freezer.start()
        self.addCleanup(freezer.stop)
        self.subscription = WebPushSubscriptionFactory(
            endpoint=f"https://fcm.googleapis.com/fcm/send/{TOKEN}"
        )
        self.args = (
            self.subscription.pk,
            self.subscription.user_id,
            sender.payload(make_notification()),
            3600,
            "normal",
            sender.topic("room:!abc:hs"),
        )
        patcher = mock.patch("waldur_core.os_notifications.tasks.validate_outbound_url")
        self.validate_outbound_url = patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("pywebpush.webpush")
        self.webpush = patcher.start()
        self.addCleanup(patcher.stop)
        # The tests that run the real pywebpush must fail before any request.
        patcher = mock.patch(
            "requests.Session.request",
            side_effect=AssertionError("a test reached the network"),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def deliver(self):
        return tasks.deliver(*self.args)

    def reload(self):
        return WebPushSubscription.objects.filter(pk=self.subscription.pk).first()

    def test_deliver_noop_when_disabled_at_run_time(self):
        with override_config(PUSH_NOTIFICATIONS_ENABLED=False):
            self.deliver()

        self.webpush.assert_not_called()

    # Whoever queued it may have been switched off while it waited for a retry.
    def test_deliver_noop_when_its_kind_is_switched_off_at_run_time(self):
        with mock.patch.dict(gates._checks, {"test": lambda: False}):
            self.deliver()

        self.webpush.assert_not_called()

    def test_deliver_sends_when_its_kind_is_switched_on(self):
        self.webpush.return_value = mock.Mock(status_code=201)

        with mock.patch.dict(gates._checks, {"test": lambda: True}):
            self.deliver()

        self.webpush.assert_called_once()

    def test_deliver_noop_when_subscription_is_gone(self):
        self.subscription.delete()

        self.deliver()

        self.webpush.assert_not_called()

    def test_deliver_request(self):
        self.webpush.return_value = mock.Mock(status_code=201)

        self.deliver()

        kwargs = self.webpush.call_args.kwargs
        self.assertEqual(
            kwargs["subscription_info"],
            {
                "endpoint": self.subscription.endpoint,
                "keys": {
                    "p256dh": self.subscription.p256dh,
                    "auth": self.subscription.auth,
                },
            },
        )
        self.assertIsInstance(kwargs["vapid_private_key"], Vapid01)
        self.assertEqual(set(kwargs["vapid_claims"]), {"sub"})
        self.assertEqual(kwargs["ttl"], 3600)
        self.assertEqual(kwargs["timeout"], 10)
        self.assertEqual(
            kwargs["headers"],
            {"Urgency": "normal", "Topic": sender.topic("room:!abc:hs")},
        )
        self.validate_outbound_url.assert_called_once_with(self.subscription.endpoint)

    def test_deliver_follows_no_redirects(self):
        self.webpush.return_value = mock.Mock(status_code=201)

        self.deliver()

        session = self.webpush.call_args.kwargs["requests_session"]
        with mock.patch("requests.Session.request") as request:
            session.post("https://fcm.googleapis.com/fcm/send/x", data=b"")
        self.assertIs(request.call_args.kwargs["allow_redirects"], False)

    def test_deliver_success_records_last_success_and_resets_failures(self):
        WebPushSubscription.objects.filter(pk=self.subscription.pk).update(failures=3)
        last_seen_at = self.subscription.last_seen_at
        self.webpush.return_value = mock.Mock(status_code=201)

        self.deliver()

        subscription = self.reload()
        self.assertIsNotNone(subscription.last_success_at)
        self.assertEqual(subscription.failures, 0)
        self.assertEqual(subscription.last_seen_at, last_seen_at)

    def test_deliver_404_and_410_delete_subscription(self):
        for status_code in (404, 410):
            with self.subTest(status_code=status_code):
                self.subscription = WebPushSubscriptionFactory()
                self.args = (
                    self.subscription.pk,
                    self.subscription.user_id,
                    *self.args[2:],
                )
                self.webpush.side_effect = http_error(status_code)

                self.deliver()

                self.assertIsNone(self.reload())

    def test_deliver_429_retries_with_retry_after(self):
        self.webpush.side_effect = http_error(429, {"Retry-After": "30"})

        with mock.patch.object(tasks.deliver, "retry", side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                self.deliver()

        retry.assert_called_once_with(countdown=30)
        self.assertEqual(self.reload().failures, 0)

    def test_deliver_5xx_retries(self):
        self.webpush.side_effect = http_error(503)

        with mock.patch.object(tasks.deliver, "retry", side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                self.deliver()

        retry.assert_called_once_with(countdown=tasks.deliver.default_retry_delay)
        self.assertEqual(self.reload().failures, 0)

    def test_deliver_connection_error_retries(self):
        self.webpush.side_effect = requests.ConnectionError(
            f"Max retries exceeded with url: /fcm/send/{TOKEN}"
        )

        with mock.patch.object(tasks.deliver, "retry", side_effect=Retry()) as retry:
            with self.assertRaises(Retry) as caught:
                self.deliver()

        retry.assert_called_once_with(countdown=tasks.deliver.default_retry_delay)
        self.assertIsNone(caught.exception.__context__)

    def test_deliver_retry_after_is_capped(self):
        self.webpush.side_effect = http_error(429, {"Retry-After": "3600"})

        with mock.patch.object(tasks.deliver, "retry", side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                self.deliver()

        retry.assert_called_once_with(countdown=tasks.MAX_RETRY_DELAY)

    def test_deliver_retry_never_lands_past_exp(self):
        self.webpush.side_effect = http_error(429, {"Retry-After": "60"})
        self.frozen.tick(3600 - 100)

        with mock.patch.object(tasks.deliver, "retry", side_effect=Retry()) as retry:
            with self.assertRaises(Retry):
                self.deliver()
        retry.assert_called_once_with(countdown=60)

        self.webpush.side_effect = http_error(429, {"Retry-After": "100"})
        with mock.patch.object(tasks.deliver, "retry") as retry:
            with self.assertLogs(tasks.logger, "INFO") as logs:
                self.deliver()
        retry.assert_not_called()
        self.assertIn("expire", logs.records[-1].getMessage())

    def test_deliver_sends_the_ttl_left(self):
        self.webpush.return_value = mock.Mock(status_code=201)
        self.frozen.tick(1000)

        self.deliver()

        self.assertEqual(self.webpush.call_args.kwargs["ttl"], 2600)

    def test_deliver_drops_an_expired_push(self):
        self.frozen.tick(3600)

        with self.assertLogs(tasks.logger, "INFO") as logs:
            self.deliver()

        self.webpush.assert_not_called()
        (record,) = logs.records
        self.assertEqual(record.levelname, "INFO")
        self.assertIn("expired", record.getMessage())
        self.assertNotIn(TOKEN, record.getMessage())
        self.assertIsNotNone(self.reload())

    def test_deliver_gives_up_quietly_after_last_retry(self):
        self.webpush.side_effect = http_error(503)

        with mock.patch.object(
            tasks.deliver, "retry", side_effect=tasks.deliver.MaxRetriesExceededError()
        ):
            self.deliver()

        self.assertIsNotNone(self.reload())

    def test_deliver_413_logs_and_keeps(self):
        self.webpush.side_effect = http_error(413)

        with self.assertLogs("waldur_core.os_notifications", level="ERROR"):
            self.deliver()

        subscription = self.reload()
        self.assertIsNotNone(subscription)
        self.assertEqual(subscription.failures, 0)

    def test_deliver_401_and_403_log_and_keep(self):
        for status_code in (401, 403):
            with self.subTest(status_code=status_code):
                self.webpush.side_effect = http_error(status_code)

                with self.assertLogs("waldur_core.os_notifications", level="ERROR"):
                    self.deliver()

                subscription = self.reload()
                self.assertIsNotNone(subscription)
                self.assertEqual(subscription.failures, 0)

    def test_deliver_error_event_carries_no_push_endpoint(self):
        # Sentry's HTTP breadcrumb of the POST holds the full endpoint, and the
        # ERROR logged for the refusal becomes a Sentry event that carries it.
        def refuse(**kwargs):
            sentry_sdk.add_breadcrumb(
                type="http",
                category="httplib",
                data={"url": kwargs["subscription_info"]["endpoint"]},
            )
            raise http_error(403)

        self.webpush.side_effect = refuse
        transport = _Events()
        client = sentry_sdk.Client(
            dsn="https://key@sentry.invalid/1",
            default_integrations=False,
            integrations=[LoggingIntegration(event_level=logging.ERROR)],
            transport=transport,
        )

        with (
            sentry_sdk.isolation_scope() as scope,
            self.assertLogs("waldur_core.os_notifications", level="ERROR"),
        ):
            scope.set_client(client)
            self.deliver()
        client.flush()

        self.assertTrue(transport.events)
        self.assertNotIn(TOKEN, str(transport.events))

    def test_deliver_400_counts_failure_and_fifth_deletes(self):
        self.webpush.side_effect = http_error(400)

        self.deliver()
        self.assertEqual(self.reload().failures, 1)

        WebPushSubscription.objects.filter(pk=self.subscription.pk).update(failures=4)
        self.deliver()
        self.assertIsNone(self.reload())

    def test_deliver_unusable_keys_count_failure(self):
        WebPushSubscription.objects.filter(pk=self.subscription.pk).update(
            p256dh="BNcRdreALRFXTkOOUHK1EtK2"
        )
        failures = [
            real_webpush,
            WebPushException("No keys specified in subscription info"),
            ValueError("Invalid base64-encoded string"),
            IndexError("index out of range"),
        ]
        for count, failure in enumerate(failures, start=1):
            with self.subTest(failure=failure):
                self.webpush.side_effect = failure

                self.deliver()

                self.assertEqual(self.reload().failures, count)

    @override_config(SITE_EMAIL="not-an-address")
    def test_deliver_bad_vapid_claims_log_and_keep(self):
        self.webpush.side_effect = real_webpush

        with self.assertLogs("waldur_core.os_notifications", level="ERROR"):
            self.deliver()

        self.assertEqual(self.reload().failures, 0)

    @override_config(SITE_EMAIL="", HOMEPORT_URL="portal.example.com/")
    def test_deliver_without_a_contact_for_the_claims_logs_and_keeps(self):
        # No SITE_EMAIL, and a HOMEPORT_URL without a scheme has no host to name.
        self.webpush.side_effect = real_webpush

        with self.assertLogs("waldur_core.os_notifications", level="ERROR") as logs:
            self.deliver()

        self.assertIn("check SITE_EMAIL", "\n".join(logs.output))
        self.assertEqual(self.reload().failures, 0)

    def test_deliver_unreadable_vapid_key_logs_and_keeps(self):
        keypair = mock.Mock(
            private_key="-----BEGIN PRIVATE KEY-----\nnot a key\n-----END PRIVATE KEY-----"
        )

        with (
            mock.patch.object(tasks.vapid, "get_keypair", return_value=keypair),
            self.assertLogs("waldur_core.os_notifications", level="ERROR"),
        ):
            self.deliver()

        self.webpush.assert_not_called()
        self.assertEqual(self.reload().failures, 0)

    def test_deliver_skips_disallowed_endpoint(self):
        WebPushSubscription.objects.filter(pk=self.subscription.pk).update(
            endpoint="https://evil.example.com/push"
        )

        self.deliver()

        self.webpush.assert_not_called()
        self.assertIsNone(self.reload())

    def test_deliver_skips_endpoint_failing_outbound_check(self):
        self.validate_outbound_url.side_effect = ValidationError("private address")

        self.deliver()

        self.webpush.assert_not_called()
        self.assertEqual(self.reload().failures, 0)

    def test_logs_redact_endpoint(self):
        # 410 last: it deletes the subscription, and the later cases would log nothing.
        failures = [
            http_error(413),
            http_error(400),
            requests.ConnectionError(
                f"Max retries exceeded with url: /fcm/send/{TOKEN}"
            ),
            http_error(410),
        ]
        for failure in failures:
            with self.subTest(failure=failure):
                self.webpush.side_effect = failure
                with (
                    mock.patch.object(tasks.deliver, "retry", side_effect=Retry()),
                    self.assertLogs("waldur_core.os_notifications") as logs,
                ):
                    try:
                        self.deliver()
                    except Retry:
                        pass

                output = "\n".join(logs.output)
                self.assertNotIn(TOKEN, output)
                self.assertNotIn(self.subscription.p256dh, output)
                self.assertNotIn(self.subscription.auth, output)


@override_config(PUSH_NOTIFICATIONS_ENABLED=True)
class QueuedPushOwnerTest(APITestCase):
    def test_push_queued_for_the_old_owner_is_not_delivered_after_a_move(self):
        # A shared browser: Alice's push is queued, then Bob signs in on it.
        alice = structure_factories.UserFactory()
        bob = structure_factories.UserFactory()
        subscription = WebPushSubscriptionFactory(user=alice)
        with mock.patch.object(tasks.deliver, "delay") as delay:
            sender.send(alice, make_notification())
        self.client.force_authenticate(bob)
        response = self.client.post(
            "/api/os-notifications/subscriptions/",
            {
                "endpoint": subscription.endpoint,
                "keys": {"p256dh": "BOBKEY", "auth": "BOBAUTH"},
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)

        with (
            mock.patch.object(tasks, "_post") as post,
            mock.patch.object(tasks, "validate_outbound_url"),
        ):
            tasks.deliver.apply(args=delay.call_args.args)

        post.assert_not_called()
        moved = WebPushSubscription.objects.get(pk=subscription.pk)
        self.assertEqual(moved.user, bob)
        self.assertEqual(moved.failures, 0)


class StartupTest(SimpleTestCase):
    def test_pywebpush_not_loaded_at_startup(self):
        code = (
            "import sys, django\n"
            "django.setup()\n"
            "import waldur_core.os_notifications.sender\n"
            "import waldur_core.os_notifications.tasks\n"
            "loaded = sorted(m for m in sys.modules\n"
            "    if m.split('.')[0] in ('pywebpush', 'py_vapid', 'http_ece'))\n"
            "print('LOADED', loaded)\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            timeout=300,
            env={**os.environ, "DJANGO_SETTINGS_MODULE": settings.SETTINGS_MODULE},
        )

        self.assertEqual(result.returncode, 0, result.stderr[-2000:])
        self.assertIn("LOADED []", result.stdout)
