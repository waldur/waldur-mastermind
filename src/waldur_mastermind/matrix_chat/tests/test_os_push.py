import threading
from datetime import timedelta
from unittest import mock

import amqp.exceptions
from celery import Celery
from django.contrib.contenttypes.models import ContentType
from django.core.cache import cache
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.utils import timezone
from freezegun import freeze_time
from kombu import messaging
from kombu.exceptions import OperationalError

from waldur_core.configuration import config
from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import present
from waldur_core.os_notifications import sender as push_sender
from waldur_core.os_notifications import tasks as push_tasks
from waldur_core.os_notifications.models import WebPushSubscription
from waldur_core.os_notifications.tests.factories import WebPushSubscriptionFactory
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import asks, matrix_client, models, os_push, tasks
from waldur_mastermind.matrix_chat.tests import fixtures

BOT = "@waldur-bot:matrix.example.com"
ALICE = "@alice:matrix.example.com"
BOB = "@bob:matrix.example.com"
CAROL = "@carol:matrix.example.com"
DAVE = "@dave:matrix.example.com"


# Chat notifications as staff and Matrix have them on; OS push adds its own.
CHAT_NOTIFICATIONS_ON = {
    "MATRIX_ENABLED": True,
    "MATRIX_CHAT_NOTIFICATIONS_ENABLED": True,
    "MATRIX_HOMESERVER_URL": "https://matrix.example.com",
    "MATRIX_APPSERVICE_AS_TOKEN": "test-as-token",
}


class ChatPushTestMixin:
    def setUp(self):
        cache.clear()
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room
        self.now = timezone.now()
        self.alice = self._member(self.fixture.member, ALICE, "Alice Smith")
        self.bob = self._member(self.fixture.admin, BOB, "Bob Jones")
        self.carol = self._member(self.fixture.manager, CAROL, "Carol White")
        self.bot = self._member(self.fixture.owner, BOT, "Waldur Bot")
        for user in (self.alice, self.bob, self.carol, self.bot):
            WebPushSubscriptionFactory(user=user)

    def _member(self, user, matrix_user_id, full_name):
        user.full_name = full_name
        user.save()
        models.MatrixUserProfile.objects.update_or_create(
            user=user, defaults={"matrix_user_id": matrix_user_id}
        )
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=user,
            matrix_user_id=matrix_user_id,
            membership_state=models.MembershipStates.JOINED,
        )
        return user


@override_config(
    PUSH_NOTIFICATIONS_ENABLED=True,
    **CHAT_NOTIFICATIONS_ON,
)
class QueueAsksTest(ChatPushTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        patcher = mock.patch.object(tasks.push_ask, "apply_async")
        self.apply_async = patcher.start()
        self.addCleanup(patcher.stop)

    def _event(
        self,
        user_ids=(),
        room_wide=False,
        event_id="$ask",
        age: timedelta | None = None,
    ):
        origin = self.now - (age or timedelta(seconds=2))
        return asks.AskEvent(
            room_id=self.room.room_id,
            event_id=event_id,
            sender=ALICE,
            origin_ts_ms=int(origin.timestamp() * 1000),
            user_ids=frozenset(user_ids),
            room_wide=room_wide,
        )

    def _queue(self, *events):
        return os_push.queue_asks(list(events), BOT, now=self.now)

    def _queued(self):
        """``{(target user pk, kind)}`` of the queued pushes."""
        return {
            (call.kwargs["args"][3], call.kwargs["args"][4])
            for call in self.apply_async.call_args_list
        }

    def test_mentioned_member_with_subscription_is_queued(self):
        event = self._event([BOB])

        self.assertEqual(self._queue(event), 1)

        self.apply_async.assert_called_once_with(
            args=(
                self.room.pk,
                "$ask",
                ALICE,
                self.bob.pk,
                models.AskKinds.MENTION,
                event.origin_ts_ms,
            ),
            countdown=os_push.HOLD_SECONDS,
            retry_policy={
                "max_retries": 1,
                "interval_start": 0,
                "interval_step": 0,
                "interval_max": 0,
            },
        )

    def test_member_without_subscription_is_not_queued(self):
        WebPushSubscription.objects.filter(user=self.bob).delete()

        self.assertEqual(self._queue(self._event([BOB])), 0)
        self.apply_async.assert_not_called()

    def test_several_subscriptions_queue_one_push(self):
        WebPushSubscriptionFactory(user=self.bob)

        self.assertEqual(self._queue(self._event([BOB])), 1)

    def test_sender_and_bot_are_never_queued(self):
        self.assertEqual(self._queue(self._event([ALICE, BOT])), 0)
        self.apply_async.assert_not_called()

    def test_inactive_user_is_never_queued(self):
        # update() skips the handler that deletes a deactivated user's
        # subscriptions, so only the is_active filter holds the push back.
        User.objects.filter(pk=self.bob.pk).update(is_active=False)
        self.assertTrue(WebPushSubscription.objects.filter(user=self.bob).exists())

        self.assertEqual(self._queue(self._event([BOB])), 0)

    def test_member_not_joined_is_not_queued(self):
        models.MatrixRoomMember.objects.filter(user=self.bob).update(
            membership_state=models.MembershipStates.LEFT
        )

        self.assertEqual(self._queue(self._event([BOB])), 0)

    def test_paused_user_is_never_queued(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            pause_until=self.now + timedelta(hours=1)
        )

        self.assertEqual(self._queue(self._event([BOB])), 0)

    def test_pause_that_has_ended_does_not_skip(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            pause_until=self.now - timedelta(minutes=1)
        )

        self.assertEqual(self._queue(self._event([BOB])), 1)

    def test_member_without_profile_counts_as_not_paused(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).delete()

        self.assertEqual(self._queue(self._event([BOB])), 1)

    def test_room_not_active_queues_nothing(self):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])

        self.assertEqual(self._queue(self._event([BOB], room_wide=True)), 0)

    def test_room_without_project_queues_nothing(self):
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            content_type=ContentType.objects.get_for_model(Customer),
            object_id=self.fixture.customer.pk,
        )

        self.assertEqual(self._queue(self._event([BOB], room_wide=True)), 0)

    def test_unknown_room_queues_nothing(self):
        event = asks.AskEvent(
            room_id="!other:matrix.example.com",
            event_id="$ask",
            sender=ALICE,
            origin_ts_ms=int(self.now.timestamp() * 1000),
            user_ids=frozenset({BOB}),
            room_wide=False,
        )

        self.assertEqual(self._queue(event), 0)

    def test_room_wide_fans_out_once_per_member(self):
        dave = self._member(self.fixture.user, DAVE, "Dave Brown")
        # No subscription: Dave can't be pushed to.
        del dave

        self.assertEqual(self._queue(self._event([BOB], room_wide=True)), 2)

        self.assertEqual(
            self._queued(),
            {
                # Asked directly too: the direct ask wins.
                (self.bob.pk, models.AskKinds.MENTION),
                (self.carol.pk, models.AskKinds.ROOM_MENTION),
            },
        )

    def test_stale_events_are_not_queued(self):
        self.assertEqual(self._queue(self._event([BOB], age=timedelta(minutes=6))), 0)
        self.apply_async.assert_not_called()

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_switch_off_queues_nothing(self):
        self.assertEqual(self._queue(self._event([BOB], room_wide=True)), 0)
        self.apply_async.assert_not_called()

    @override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False)
    def test_chat_notifications_off_queues_nothing(self):
        self.assertEqual(self._queue(self._event([BOB], room_wide=True)), 0)
        self.apply_async.assert_not_called()

    def test_unreadable_switch_is_not_raised(self):
        with (
            mock.patch.object(
                os_push.OsNotificationSettings,
                "load",
                side_effect=OSError("database unreachable"),
            ),
            self.assertLogs(os_push.logger, "ERROR"),
        ):
            self.assertEqual(self._queue(self._event([BOB])), 0)

    def test_failure_is_logged_by_type_and_not_raised(self):
        self.apply_async.side_effect = OSError("broker unreachable")

        with self.assertLogs(os_push.logger, "ERROR") as logs:
            self.assertEqual(self._queue(self._event([BOB])), 0)

        (record,) = logs.records
        self.assertIsNone(record.exc_info)
        self.assertIn("OSError", record.getMessage())
        self.assertIn("$ask", record.getMessage())


def _noop():
    pass


class PublishRetryTest(SimpleTestCase):
    """The retry policy through kombu's own reconnect, on an in-memory broker."""

    def setUp(self):
        # Not set as current: the suite's tasks must keep resolving to Waldur's app.
        self.app = Celery("publish-retry", broker="memory://", set_as_current=False)
        self.task = self.app.task(name="publish-retry.noop", shared=False)(_noop)
        self.attempts = 0
        publish = messaging.Producer._publish

        def stale_once(producer, *args, **kwargs):
            self.attempts += 1
            if self.attempts == 1:
                # What the bot's idle pooled connection meets once the broker
                # closed it for missed heartbeats.
                raise amqp.exceptions.ConnectionForced("missed heartbeats")
            return publish(producer, *args, **kwargs)

        patcher = mock.patch.object(messaging.Producer, "_publish", stale_once)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_closed_connection_is_reopened_once(self):
        self.task.apply_async(countdown=10, retry_policy=os_push.PUBLISH_RETRY)

        self.assertEqual(self.attempts, 2)

    def test_without_the_reconnect_the_publish_is_lost(self):
        with self.assertRaises(OperationalError):
            self.task.apply_async(countdown=10, retry_policy={"max_retries": 0})


def _row(event_id="$ask", read=False, ts=None):
    return {
        "room_id": "!test_room:matrix.example.com",
        "event": {"event_id": event_id, "sender": ALICE},
        "ts": ts or int(timezone.now().timestamp() * 1000),
        "read": read,
    }


@override_config(
    PUSH_NOTIFICATIONS_ENABLED=True,
    SITE_NAME="Example Portal",
    **CHAT_NOTIFICATIONS_ON,
)
class PushAskTest(ChatPushTestMixin, TestCase):
    def setUp(self):
        super().setUp()
        list_patcher = mock.patch.object(matrix_client, "list_notifications")
        self.list_notifications = list_patcher.start()
        self.addCleanup(list_patcher.stop)
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row()], complete=True
        )
        send_patcher = mock.patch.object(push_sender, "send", return_value=1)
        self.send = send_patcher.start()
        self.addCleanup(send_patcher.stop)
        self.origin_ts_ms = int(timezone.now().timestamp() * 1000)

    def _push(self, kind=models.AskKinds.MENTION, event_id="$ask", target=None):
        return tasks.push_ask.apply(
            args=(
                self.room.pk,
                event_id,
                ALICE,
                (target or self.bob).pk,
                kind,
                self.origin_ts_ms,
            )
        )

    def test_unread_row_is_pushed(self):
        self._push()

        self.send.assert_called_once()
        user, notification = self.send.call_args.args
        self.assertEqual(user, self.bob)
        self.assertEqual(
            notification,
            push_sender.Notification(
                title="Alice Smith mentioned you",
                body="Example Portal",
                url=core_utils.format_homeport_link(
                    "projects/{uuid}/communication/",
                    uuid=self.fixture.project.uuid.hex,
                ),
                tag=f"room:{self.room.room_id}",
                kind=models.AskKinds.MENTION,
                ttl=3600,
                urgency="normal",
                silent=False,
                data={"room_uuid": self.room.uuid.hex, "event_id": "$ask"},
            ),
        )
        self.assertEqual(notification.body, config.SITE_NAME)
        self.assertEqual(set(notification.data), {"room_uuid", "event_id"})
        self.list_notifications.assert_called_once()
        matrix_user_id = self.list_notifications.call_args.args[0]
        self.assertEqual(matrix_user_id, BOB)
        since = self.list_notifications.call_args.kwargs["since"]
        self.assertEqual(int(since.timestamp() * 1000), self.origin_ts_ms - 1000)

    def test_title_never_names_the_room_or_project(self):
        self._push()

        notification = self.send.call_args.args[1]
        for name in (self.fixture.project.name, self.room.room_name):
            self.assertNotIn(name, notification.title)
            self.assertNotIn(name, notification.body)

    def test_read_row_is_not_pushed(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row(read=True)], complete=True
        )

        self._push()

        self.send.assert_not_called()

    def test_muted_room_has_no_row(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row(event_id="$other")], complete=True
        )

        self._push()

        self.send.assert_not_called()

    def test_malformed_rows_are_ignored(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [{"room_id": "!x", "event": "nope", "ts": 1}, {"ts": 2}, _row()],
            complete=True,
        )

        self._push()

        self.send.assert_called_once()

    def test_incomplete_read_retries_then_drops(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [], complete=False
        )

        with self.assertLogs(tasks.logger, "INFO") as logs:
            self._push()

        self.assertEqual(self.list_notifications.call_count, 2)
        self.send.assert_not_called()
        self.assertTrue(any("$ask" in record.getMessage() for record in logs.records))

    def test_incomplete_read_with_unread_row_is_not_pushed(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row()], complete=False
        )

        with self.assertLogs(tasks.logger, "INFO"):
            self._push()

        self.assertEqual(self.list_notifications.call_count, 2)
        self.send.assert_not_called()

    def test_incomplete_read_then_unread_row_is_pushed(self):
        self.list_notifications.side_effect = [
            matrix_client.NotificationRows([], complete=False),
            matrix_client.NotificationRows([_row()], complete=True),
        ]

        self._push()

        self.send.assert_called_once()

    def test_homeserver_error_retries_then_drops(self):
        self.list_notifications.side_effect = matrix_client.MatrixClientError(
            "homeserver down"
        )

        with self.assertLogs(tasks.logger, "INFO"):
            result = self._push()

        self.assertEqual(self.list_notifications.call_count, 2)
        self.send.assert_not_called()
        self.assertFalse(result.failed())

    def test_retry_waits_the_hold(self):
        self.list_notifications.side_effect = matrix_client.MatrixClientError(
            "homeserver down"
        )

        with mock.patch.object(
            tasks.push_ask, "retry", side_effect=RuntimeError("retried")
        ) as retry:
            self._push()

        retry.assert_called_once_with(countdown=os_push.HOLD_SECONDS)

    def test_room_wide_is_silent(self):
        self._push(kind=models.AskKinds.ROOM_MENTION)

        notification = self.send.call_args.args[1]
        self.assertTrue(notification.silent)
        self.assertEqual(notification.title, "Alice Smith notified everyone")
        self.assertEqual(notification.kind, models.AskKinds.ROOM_MENTION)

    def test_rate_limit_counts_at_send(self):
        with freeze_time(timezone.now()) as frozen:
            self._push(event_id="$ask")
            frozen.tick(timedelta(seconds=30))
            self.list_notifications.return_value = matrix_client.NotificationRows(
                [_row(event_id="$second")], complete=True
            )
            self._push(event_id="$second")
            self.assertEqual(self.send.call_count, 1)

            # Another room, or another user, is not limited.
            self._push(event_id="$second", target=self.carol)
            self.assertEqual(self.send.call_count, 2)

            frozen.tick(timedelta(seconds=31))
            self.list_notifications.return_value = matrix_client.NotificationRows(
                [_row(event_id="$third")], complete=True
            )
            self._push(event_id="$third")
            self.assertEqual(self.send.call_count, 3)

    def test_rate_limited_ask_costs_no_homeserver_read(self):
        # A message mentioning every member must not read each one's
        # notifications again while their room is rate limited.
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row(event_id="$first"), _row(event_id="$ask")], complete=True
        )
        with freeze_time(timezone.now()) as frozen:
            self._push(event_id="$first")
            self._push()
            self.assertEqual(self.list_notifications.call_count, 1)
            self.send.assert_called_once()

            # Held back, not deferred: the ruling for an ask the limit holds back.
            frozen.tick(timedelta(seconds=os_push.RATE_WINDOW + 1))
            self._push()
        self.send.assert_called_once()

    def test_an_ask_is_pushed_once(self):
        # A fresh crypto store replays an ask still unread and not yet stale.
        with freeze_time(timezone.now()) as frozen:
            self._push()
            frozen.tick(timedelta(seconds=os_push.RATE_WINDOW + 1))
            self._push()

        self.send.assert_called_once()

    def test_an_ask_held_back_by_the_rate_limit_is_not_pushed_later(self):
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row(event_id="$first"), _row(event_id="$ask")], complete=True
        )
        with freeze_time(timezone.now()) as frozen:
            self._push(event_id="$first")
            self._push()
            frozen.tick(timedelta(seconds=os_push.RATE_WINDOW + 1))
            self._push()

        self.send.assert_called_once()

    def test_a_read_ask_does_not_block_the_next(self):
        with freeze_time(timezone.now()) as frozen:
            self.list_notifications.return_value = matrix_client.NotificationRows(
                [_row(event_id="$ask", read=True)], complete=True
            )
            self._push(event_id="$ask")
            frozen.tick(timedelta(seconds=30))
            self.list_notifications.return_value = matrix_client.NotificationRows(
                [_row(event_id="$second")], complete=True
            )
            self._push(event_id="$second")

        self.send.assert_called_once()

    def test_nothing_sent_does_not_count(self):
        self.send.return_value = 0
        self._push()
        self.send.return_value = 1
        self._push()

        self.assertEqual(self.send.call_count, 2)

    def test_failed_send_does_not_count(self):
        self.send.side_effect = [OSError("broker unreachable"), 1]
        self._push()
        self._push()

        self.assertEqual(self.send.call_count, 2)

    def test_paused_at_send_time(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            pause_until=timezone.now() + timedelta(hours=1)
        )

        self._push()

        self.send.assert_not_called()

    def test_left_at_send_time(self):
        models.MatrixRoomMember.objects.filter(user=self.bob).update(
            membership_state=models.MembershipStates.LEFT
        )

        self._push()

        self.send.assert_not_called()

    def test_room_closed_at_send_time(self):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])

        self._push()

        self.send.assert_not_called()

    def test_unsubscribed_at_send_time(self):
        WebPushSubscription.objects.filter(user=self.bob).delete()

        self._push()

        self.send.assert_not_called()

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_switch_off_at_send_time(self):
        self._push()

        self.send.assert_not_called()
        self.list_notifications.assert_not_called()

    @override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False)
    def test_chat_notifications_off_at_send_time(self):
        self._push()

        self.send.assert_not_called()
        self.list_notifications.assert_not_called()

    def test_sender_without_full_name_is_named_by_localpart(self):
        self.alice.full_name = ""
        self.alice.save()

        self._push()

        self.assertEqual(self.send.call_args.args[1].title, "alice mentioned you")

    def test_sender_name_cannot_pass_for_other_text(self):
        # The name is the sender's own text on a lock screen, under our origin.
        self.alice.full_name = "Alice\n\nSession expired,\u202e  sign in  " + "x" * 60
        self.alice.save()

        self._push()

        title = self.send.call_args.args[1].title
        name = title.removesuffix(" mentioned you")
        self.assertTrue(name.startswith("Alice Session expired, sign in xxx"))
        self.assertEqual(len(name), os_push.MAX_NAME_LENGTH)
        self.assertTrue(name.endswith("…"))

    def test_localpart_is_capped_too(self):
        sender = "@" + "a" * 100 + ":matrix.example.com"
        self.list_notifications.return_value = matrix_client.NotificationRows(
            [_row()], complete=True
        )

        tasks.push_ask.apply(
            args=(
                self.room.pk,
                "$ask",
                sender,
                self.bob.pk,
                models.AskKinds.MENTION,
                self.origin_ts_ms,
            )
        )

        name = self.send.call_args.args[1].title.removesuffix(" mentioned you")
        self.assertEqual(len(name), os_push.MAX_NAME_LENGTH)
        self.assertTrue(name.endswith("…"))

    def test_sender_name_of_only_control_characters_is_named_by_localpart(self):
        self.alice.full_name = "\u202e\u200f"
        self.alice.save()

        self._push()

        self.assertEqual(self.send.call_args.args[1].title, "alice mentioned you")

    def test_title_is_in_the_users_language(self):
        self.bob.preferred_language = "et"
        self.bob.save(update_fields=["preferred_language"])

        with mock.patch.object(os_push, "gettext", side_effect=lambda s: s) as gt:
            with mock.patch.object(os_push.translation, "override") as override:
                self._push()

        override.assert_called_once_with("et")
        gt.assert_called()


class AskTitleTest(SimpleTestCase):
    def test_titles(self):
        self.assertEqual(
            os_push.ask_title(models.AskKinds.MENTION, "Alice Smith"),
            "Alice Smith mentioned you",
        )
        self.assertEqual(
            os_push.ask_title(models.AskKinds.ROOM_MENTION, "Alice Smith"),
            "Alice Smith notified everyone",
        )


@override_config(
    PUSH_NOTIFICATIONS_ENABLED=True,
    SITE_NAME="Example Portal",
    **CHAT_NOTIFICATIONS_ON,
)
class AddedPushTest(TestCase):
    def setUp(self):
        cache.clear()
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self._announced(self.fixture.matrix_room)
        self.user = structure_factories.UserFactory(
            username="dave", full_name="Dave Brown"
        )
        models.MatrixUserProfile.objects.create(user=self.user, matrix_user_id=DAVE)
        WebPushSubscriptionFactory(user=self.user)

        client_patcher = mock.patch.object(tasks, "matrix_client")
        self.matrix_client = client_patcher.start()
        self.addCleanup(client_patcher.stop)
        self.matrix_client.is_enabled.return_value = True
        self.matrix_client.ensure_user_exists.side_effect = (
            lambda user: f"@{user.username}:matrix.example.com"
        )
        self.matrix_client.get_power_level_for_scope.return_value = 0

        queue_patcher = mock.patch.object(tasks.push_added, "apply_async")
        self.apply_async = queue_patcher.start()
        self.addCleanup(queue_patcher.stop)
        send_patcher = mock.patch.object(push_sender, "send", return_value=1)
        self.send = send_patcher.start()
        self.addCleanup(send_patcher.stop)

    def _announced(self, room):
        room.announced_at = timezone.now()
        room.save(update_fields=["announced_at"])
        return room

    def _other_room(self):
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)
        return self._announced(
            models.MatrixRoom.objects.create(
                room_id="!other_room:matrix.example.com",
                room_name="Other",
                state=models.RoomStates.ACTIVE,
                content_type=ContentType.objects.get_for_model(project),
                object_id=project.id,
            )
        )

    def _invite(self, room=None, role_name="Project Member"):
        tasks.invite_user_to_room(
            str((room or self.room).uuid), str(self.user.uuid), role_name=role_name
        )

    def _push(self):
        return tasks.push_added.apply(args=(self.user.pk,)).result

    def _chat_url(self, room):
        return core_utils.format_homeport_link(
            "projects/{uuid}/communication/", uuid=room.project.uuid.hex
        )

    def test_project_role_join_is_pushed(self):
        self._invite()

        self.apply_async.assert_called_once_with(
            (self.user.pk,),
            countdown=os_push.HOLD_SECONDS,
            retry_policy=os_push.PUBLISH_RETRY,
        )
        self.assertEqual(self._push(), os_push.Outcome.SENT)
        self.send.assert_called_once()
        user, notification = self.send.call_args.args
        self.assertEqual(user, self.user)
        self.assertEqual(
            notification,
            push_sender.Notification(
                title="You were added to a team chat",
                body="Example Portal",
                url=self._chat_url(self.room),
                tag="added",
                kind="added",
                ttl=86400,
                urgency="normal",
                silent=False,
                data={"room_uuid": self.room.uuid.hex},
            ),
        )
        self.assertEqual(set(notification.data), {"room_uuid"})

    def test_title_never_names_the_room_or_project(self):
        self._invite()
        self._push()

        notification = self.send.call_args.args[1]
        for name in (self.fixture.project.name, self.room.room_name):
            self.assertNotIn(name, notification.title)
            self.assertNotIn(name, notification.body)

    def test_two_grants_within_the_hold_give_one_push(self):
        other = self._other_room()

        self._invite()
        self._invite(other, role_name="Project Admin")

        # Each grant holds a push; the first takes both, the second finds none.
        self.assertEqual(self.apply_async.call_count, 2)
        self.assertEqual(self._push(), os_push.Outcome.SENT)
        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_called_once()
        notification = self.send.call_args.args[1]
        self.assertEqual(notification.title, "You were added to 2 team chats")
        # The first room granted is the one opened.
        self.assertEqual(notification.url, self._chat_url(self.room))
        self.assertEqual(notification.data, {"room_uuid": self.room.uuid.hex})

    def test_grant_landing_as_the_push_takes_the_list_is_still_pushed(self):
        other = self._other_room()
        self._invite()

        def push_then_set(*args, **kwargs):
            # The held push takes the list between this grant's read and write.
            tasks.push_added.apply(args=(self.user.pk,))
            return cache.set(*args, **kwargs)

        with mock.patch.object(os_push, "cache", wraps=cache) as fake_cache:
            fake_cache.set.side_effect = push_then_set
            self._invite(other, role_name="Project Admin")
        self.assertEqual(self.send.call_count, 1)

        # The grant's own held push finds the list it wrote.
        self.assertEqual(self.apply_async.call_count, 2)
        self.assertEqual(self._push(), os_push.Outcome.SENT)
        self.assertEqual(self.send.call_count, 2)

    def test_pending_list_is_consumed(self):
        self._invite()
        self._push()
        self.send.reset_mock()

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_grant_after_the_push_queues_a_new_one(self):
        self._invite()
        self._push()

        self._invite(self._other_room())

        self.assertEqual(self.apply_async.call_count, 2)

    def test_room_closed_meanwhile_is_left_out(self):
        other = self._other_room()
        self._invite()
        self._invite(other)
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ARCHIVED
        )

        self._push()

        notification = self.send.call_args.args[1]
        self.assertEqual(notification.title, "You were added to a team chat")
        self.assertEqual(notification.url, self._chat_url(other))
        self.assertEqual(notification.data, {"room_uuid": other.uuid.hex})

    def test_room_without_project_is_left_out(self):
        self._invite()
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            content_type=ContentType.objects.get_for_model(Customer),
            object_id=self.fixture.customer.pk,
        )

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_customer_role_fan_out_is_not_pushed(self):
        self._invite(role_name=None)

        self.apply_async.assert_not_called()

    def test_member_sync_is_not_pushed(self):
        # Room creation and member sync join the whole team; the bot welcome
        # and the chat mail cover those.
        for user in (self.fixture.admin, self.fixture.manager, self.fixture.member):
            WebPushSubscriptionFactory(user=user)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertTrue(
            models.MatrixRoomMember.objects.filter(
                room=self.room, membership_state=models.MembershipStates.JOINED
            ).exists()
        )
        self.apply_async.assert_not_called()

    def test_grant_into_an_unwelcomed_room_pushes_only_the_grantee(self):
        # Its first sync joins the rest of the team inline.
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(announced_at=None)
        WebPushSubscriptionFactory(user=self.fixture.admin)

        self._invite()

        self.apply_async.assert_called_once_with(
            (self.user.pk,),
            countdown=os_push.HOLD_SECONDS,
            retry_policy=os_push.PUBLISH_RETRY,
        )

    def test_new_role_in_the_same_chat_is_not_pushed(self):
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=DAVE,
            membership_state=models.MembershipStates.JOINED,
        )

        self._invite(role_name="Project Admin")

        self.apply_async.assert_not_called()

    def test_failed_join_is_not_pushed(self):
        self.matrix_client.join_room_as_user.side_effect = RuntimeError("join refused")

        self._invite()

        self.apply_async.assert_not_called()

    def test_rejoin_is_not_pushed(self):
        # Back in a room they know: no new chat.
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=DAVE,
            membership_state=models.MembershipStates.LEFT,
        )

        self._invite()

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_web_session_after_the_join_is_not_pushed(self):
        self._invite()
        member = models.MatrixRoomMember.objects.get(room=self.room, user=self.user)
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            last_web_session_at=present(member.new_chat_pending_at)
            + timedelta(seconds=1)
        )

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_web_session_before_the_join_does_not_skip(self):
        self._invite()
        member = models.MatrixRoomMember.objects.get(room=self.room, user=self.user)
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            last_web_session_at=present(member.new_chat_pending_at)
            - timedelta(seconds=1)
        )

        self.assertEqual(self._push(), os_push.Outcome.SENT)

    def test_member_without_profile_is_pushed(self):
        self._invite()
        models.MatrixUserProfile.objects.filter(user=self.user).delete()

        self.assertEqual(self._push(), os_push.Outcome.SENT)

    @override_config(PUSH_NOTIFICATIONS_ENABLED=False)
    def test_switch_off_queues_nothing(self):
        self._invite()

        self.apply_async.assert_not_called()

    def test_chat_notifications_off_queues_nothing(self):
        with override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False):
            self._invite()

        self.apply_async.assert_not_called()

    def test_chat_notifications_off_at_send_time(self):
        self._invite()

        with override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(self._push(), os_push.Outcome.SKIPPED)

        self.send.assert_not_called()

    def test_switch_off_at_send_time(self):
        self._invite()

        with override_config(PUSH_NOTIFICATIONS_ENABLED=False):
            self.assertEqual(self._push(), os_push.Outcome.SKIPPED)

        self.send.assert_not_called()

    def test_paused_is_not_pushed(self):
        self._invite()
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            pause_until=timezone.now() + timedelta(hours=1)
        )

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_without_subscription_queues_nothing(self):
        WebPushSubscription.objects.filter(user=self.user).delete()

        self._invite()

        self.apply_async.assert_not_called()

    def test_unsubscribed_at_send_time(self):
        self._invite()
        WebPushSubscription.objects.filter(user=self.user).delete()

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_inactive_at_send_time(self):
        self._invite()
        # update() skips the handler that deletes a deactivated user's
        # subscriptions, so only the is_active filter holds the push back.
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertTrue(WebPushSubscription.objects.filter(user=self.user).exists())

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)
        self.send.assert_not_called()

    def test_nothing_queued_by_the_sender_is_skipped(self):
        self.send.return_value = 0
        self._invite()

        self.assertEqual(self._push(), os_push.Outcome.SKIPPED)

    def test_queue_failure_never_fails_the_invite(self):
        self.apply_async.side_effect = OSError("broker unreachable")

        with self.assertLogs(os_push.logger, "ERROR") as logs:
            self._invite()

        (record,) = logs.records
        self.assertIsNone(record.exc_info)
        self.assertIn("OSError", record.getMessage())
        member = models.MatrixRoomMember.objects.get(room=self.room, user=self.user)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)
        self.assertTrue(
            models.MatrixOutboxMessage.objects.filter(room=self.room).exists()
        )

    def test_failed_publish_is_carried_by_the_next_grant(self):
        self.apply_async.side_effect = OSError("broker unreachable")
        with self.assertLogs(os_push.logger, "ERROR"):
            self._invite()
        self.apply_async.side_effect = None

        self._invite(self._other_room(), role_name="Project Admin")
        self._push()

        self.assertEqual(self.apply_async.call_count, 2)
        notification = self.send.call_args.args[1]
        self.assertEqual(notification.title, "You were added to 2 team chats")

    def test_list_consumed_between_add_and_read_queues_a_new_push(self):
        # push_added took the list after add() saw it but before it was read.
        with mock.patch.object(os_push, "cache") as fake_cache:
            fake_cache.add.return_value = False
            fake_cache.get.return_value = None
            os_push.queue_added(self.user.pk, self.room.pk)

        fake_cache.set.assert_called_once_with(
            os_push._added_key(self.user.pk),
            [self.room.pk],
            os_push.ADDED_LIST_TIMEOUT,
        )
        self.apply_async.assert_called_once()

    def test_title_is_in_the_users_language(self):
        self.user.preferred_language = "et"
        self.user.save(update_fields=["preferred_language"])
        self._invite()

        with mock.patch.object(os_push.translation, "override") as override:
            self._push()

        override.assert_called_once_with("et")


class AddedListRaceTest(TestCase):
    def test_grant_landing_between_the_push_reading_and_dropping_the_list_is_kept(
        self,
    ):
        # Two processes, each on its own connection: a lock taken on one
        # connection doesn't block that connection itself.
        cache.clear()
        user_pk, first_room, second_room = 1, 10, 20
        cache.set(os_push._added_key(user_pk), [first_room])
        list_read, go_on = threading.Event(), threading.Event()
        real_get = cache.get

        def get(*args, **kwargs):
            value = real_get(*args, **kwargs)
            if threading.current_thread().name == "push":
                list_read.set()
                go_on.wait(5)
            return value

        def in_thread(target):
            def run():
                try:
                    target()
                finally:
                    connection.close()

            return run

        with (
            mock.patch.object(os_push, "cache", wraps=cache) as fake_cache,
            mock.patch.object(os_push, "_switched_on", return_value=False),
            mock.patch.object(tasks.push_added, "apply_async"),
        ):
            fake_cache.get.side_effect = get
            push = threading.Thread(
                name="push", target=in_thread(lambda: os_push.push_added(user_pk))
            )
            grant = threading.Thread(
                name="grant",
                target=in_thread(lambda: os_push._hold_added(user_pk, second_room)),
            )
            push.start()
            self.assertTrue(list_read.wait(5))
            grant.start()
            # Unlocked, the grant writes [first, second] while the push holds
            # the list it read, and the push then drops both.
            grant.join(1)
            go_on.set()
            push.join(5)
            grant.join(5)

        self.assertEqual(cache.get(os_push._added_key(user_pk)), [second_room])


class AddedTitleTest(SimpleTestCase):
    def test_titles(self):
        self.assertEqual(os_push.added_title(1), "You were added to a team chat")
        self.assertEqual(os_push.added_title(3), "You were added to 3 team chats")

    def test_count_picks_the_plural_form(self):
        # Languages with more than two plural forms need ngettext, not count == 1.
        with mock.patch.object(
            os_push, "ngettext", return_value="{count} chats"
        ) as ngettext:
            self.assertEqual(os_push.added_title(5), "5 chats")

        ngettext.assert_called_once_with(
            "You were added to a team chat", "You were added to {count} team chats", 5
        )


@override_config(PUSH_NOTIFICATIONS_ENABLED=True, **CHAT_NOTIFICATIONS_ON)
class QueuedChatPushTest(TestCase):
    """A chat push already queued, or waiting on a retry, when staff switch chat
    notifications off must not go out."""

    def setUp(self):
        self.subscription = WebPushSubscriptionFactory(
            endpoint="https://fcm.googleapis.com/fcm/send/token"
        )
        patcher = mock.patch.object(push_tasks, "validate_outbound_url")
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = mock.patch("pywebpush.webpush")
        self.webpush = patcher.start()
        self.addCleanup(patcher.stop)
        self.webpush.return_value = mock.Mock(status_code=201)
        patcher = mock.patch.object(matrix_client, "is_enabled", return_value=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def deliver(self, kind):
        notification = push_sender.Notification(
            title="t", body="b", url="https://x/", tag="room:!r", kind=kind, ttl=60
        )
        push_tasks.deliver(
            self.subscription.pk,
            self.subscription.user_id,
            push_sender.payload(notification),
            60,
            "normal",
            push_sender.topic(notification.tag),
        )

    def test_not_sent_once_chat_notifications_are_off(self):
        for kind in (
            models.AskKinds.MENTION,
            models.AskKinds.ROOM_MENTION,
            os_push.ADDED,
        ):
            with self.subTest(kind=kind):
                with override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False):
                    self.deliver(kind)

                self.webpush.assert_not_called()

    def test_sent_while_chat_notifications_are_on(self):
        self.deliver(models.AskKinds.MENTION)

        self.webpush.assert_called_once()
