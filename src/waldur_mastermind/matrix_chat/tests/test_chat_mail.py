"""The chat mail: one digest of a member's unread asks, at most every 4 hours.

The homeserver read is mocked at ``matrix_client.list_notifications``. State
changes go through ``update()`` so the Matrix signal handlers, which would call
the homeserver, stay out of it.
"""

import datetime
import email
import email.policy
import itertools
import re
import smtplib
from unittest import mock

from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework.test import APIClient, APITestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core import tasks as core_tasks
from waldur_core.core.models import Notification, User
from waldur_core.core.tests.helpers import (
    html_body,
    override_waldur_core_settings,
    present,
)
from waldur_core.logging.models import NotificationDelivery
from waldur_core.server import celeryconf
from waldur_core.structure.models import Project
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import (
    asks,
    chat_mail,
    extension,
    matrix_client,
    models,
    tasks,
    unsubscribe,
)

DOMAIN = "matrix.example.com"
BOT = f"@waldur-bot:{DOMAIN}"
ALICE = f"@alice:{DOMAIN}"
BOB = f"@bob:{DOMAIN}"
CAROL = f"@carol:{DOMAIN}"
NOW = datetime.datetime(2026, 11, 6, 12, 0, tzinfo=datetime.UTC)
PORTAL = "https://portal.example.com"
SETTINGS_LINK = f"{PORTAL}/chat/notifications/"
UNSUBSCRIBE_LINK_RE = re.compile(
    re.escape(f"{PORTAL}/chat-email/unsubscribe/") + r"([^/\s]+)/"
)
FOOTER = "Messages are end-to-end encrypted, so this email can't show them."
MINUTE = datetime.timedelta(minutes=1)
MAIL_GAP_MINUS_MINUTE = chat_mail.MAIL_GAP - MINUTE
HOUR = datetime.timedelta(hours=1)
DAY = datetime.timedelta(days=1)


def at(hour, minute=0):
    """A time on the day of ``NOW``."""
    return NOW.replace(hour=hour, minute=minute)


def user_of_link(link: re.Match[str] | None) -> User | None:
    """Whom the token in a matched unsubscribe link names."""
    token = unsubscribe.read_token(link.group(1)) if link else None
    return token.user if token else None


@freeze_time(NOW)
@override_config(
    MATRIX_ENABLED=True,
    MATRIX_CHAT_NOTIFICATIONS_ENABLED=True,
    MATRIX_HOMESERVER_URL=f"https://{DOMAIN}",
    MATRIX_HOMESERVER_DOMAIN=DOMAIN,
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
    HOMEPORT_URL=PORTAL,
)
class ChatMailTest(TestCase):
    def setUp(self):
        # Where an earlier run stopped lives in the cache.
        cache.delete(chat_mail.RESUME_KEY)
        Notification.objects.update_or_create(
            key=asks.NOTIFICATION_KEY, defaults={"enabled": True}
        )
        self.project, self.room = self._room("Project X", "Org One", "!x:" + DOMAIN)
        self.alice = self._person("alice", ALICE, "Alice", "Smith")
        self.bob = self._person("bob", BOB, "Bob", "Brown", email_level="mentions")
        # {Matrix user id: NotificationRows or an exception to raise}
        self.notifications = {}
        patcher = mock.patch.object(
            matrix_client, "list_notifications", side_effect=self._list_notifications
        )
        self.list_notifications = patcher.start()
        self.addCleanup(patcher.stop)

    def _list_notifications(self, matrix_user_id, since, max_pages=20):
        answer = self.notifications.get(
            matrix_user_id, matrix_client.NotificationRows([], complete=True)
        )
        if isinstance(answer, Exception):
            raise answer
        return answer

    def _room(self, project_name, customer_name, room_id):
        customer = structure_factories.CustomerFactory(name=customer_name)
        project = structure_factories.ProjectFactory(
            customer=customer, name=project_name
        )
        room = models.MatrixRoom.objects.create(
            room_id=room_id,
            room_name=f"Project: {project_name}",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )
        return project, room

    def _person(
        self,
        username,
        matrix_user_id,
        first_name,
        last_name,
        email_level=models.EmailLevels.OFF,
        rooms=None,
        **user_fields,
    ):
        user = structure_factories.UserFactory(
            username=username,
            first_name=first_name,
            last_name=last_name,
            **user_fields,
        )
        models.MatrixUserProfile.objects.create(
            user=user,
            matrix_user_id=matrix_user_id,
            provisioned=True,
            email_level=email_level,
        )
        for room in rooms or [self.room]:
            models.MatrixRoomMember.objects.create(
                room=room,
                user=user,
                matrix_user_id=matrix_user_id,
                membership_state=models.MembershipStates.JOINED,
            )
        return user

    def _ask(
        self,
        target,
        event_id,
        age,
        room=None,
        kind=models.AskKinds.MENTION,
        sender=ALICE,
    ):
        return models.MatrixAsk.objects.create(
            room=room or self.room,
            event_id=event_id,
            sender=sender,
            target=target,
            kind=kind,
            origin_ts=NOW - age,
        )

    def _new_chat(self, user, age, room=None):
        models.MatrixRoomMember.objects.filter(
            room=room or self.room, user=user
        ).update(new_chat_pending_at=NOW - age)

    def _new_chat_at(self, user, room=None):
        return models.MatrixRoomMember.objects.get(
            room=room or self.room, user=user
        ).new_chat_pending_at

    def _join(self, user, room):
        models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id=self._profile(user).matrix_user_id,
            membership_state=models.MembershipStates.JOINED,
        )

    def _row(self, event_id, age=None, room=None, sender=ALICE, read=False, at=None):
        return {
            "room_id": (room or self.room).room_id,
            "event": {
                "event_id": event_id,
                "sender": sender,
                "type": "m.room.encrypted",
                "content": {"ciphertext": "secret-ciphertext"},
            },
            "ts": int((at or NOW - present(age)).timestamp() * 1000),
            "read": read,
        }

    def _rows(self, matrix_user_id, *rows, complete=True):
        self.notifications[matrix_user_id] = matrix_client.NotificationRows(
            list(rows), complete=complete
        )

    def _profile(self, user):
        return models.MatrixUserProfile.objects.get(user=user)

    def _set_profile(self, user, **fields):
        models.MatrixUserProfile.objects.filter(user=user).update(**fields)

    def _link(self, project):
        return f"{PORTAL}/projects/{project.uuid.hex}/communication/"

    def assertPending(self, *ask_list):
        for ask in ask_list:
            ask.refresh_from_db()
            self.assertIsNone(ask.settled_at, ask.event_id)

    def assertSettled(self, *ask_list):
        for ask in ask_list:
            ask.refresh_from_db()
            self.assertEqual(ask.settled_at, NOW, ask.event_id)

    def test_unread_ask_is_mailed_after_an_hour(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.bob.email])
        self.assertEqual(message.subject, "Alice Smith mentioned you in Project X")
        self.assertIn(
            "- Project X (Org One): 1 unread message from Alice Smith, 1 mention - "
            + self._link(self.project),
            message.body,
        )
        self.assertIn(FOOTER, message.body)
        self.assertIn(SETTINGS_LINK, message.body)
        self.assertNotIn("secret-ciphertext", message.body)
        self.assertSettled(ask)
        self.assertEqual(self._profile(self.bob).last_chat_mail_at, NOW)
        # Recorded for the account, without its unsubscribe link
        # (waldur/waldur-mastermind#1654).
        [row] = NotificationDelivery.objects.filter(
            notification_key="matrix_chat.chat_digest"
        )
        self.assertEqual((row.user, row.email), (self.bob, self.bob.email))
        self.assertNotIn("chat-email/unsubscribe/", row.body_text)
        # Read back to just before the ask, with slack for a row's ts.
        self.list_notifications.assert_called_once_with(
            BOB, since=ask.origin_ts - datetime.timedelta(seconds=60)
        )

    def test_ask_younger_than_an_hour_waits(self):
        ask = self._ask(self.bob, "$ask", 59 * MINUTE)
        self._rows(BOB, self._row("$ask", 59 * MINUTE))

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        # Nothing could be due, so the homeserver isn't asked.
        self.list_notifications.assert_not_called()
        self.assertPending(ask)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)

    def test_read_or_missing_row_settles_without_mail(self):
        read = self._ask(self.bob, "$read", 2 * HOUR)
        gone = self._ask(self.bob, "$gone", 90 * MINUTE)
        self._rows(BOB, self._row("$read", 2 * HOUR, read=True))

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.assertSettled(read, gone)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)

    def test_asks_in_two_rooms_make_one_mail(self):
        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        models.MatrixRoomMember.objects.create(
            room=room_y,
            user=self.bob,
            matrix_user_id=BOB,
            membership_state=models.MembershipStates.JOINED,
        )
        first = self._ask(self.bob, "$one", 61 * MINUTE)
        second = self._ask(self.bob, "$two", 30 * MINUTE, room=room_y)
        young = self._ask(self.bob, "$three", 10 * MINUTE)
        self._rows(
            BOB,
            self._row("$three", 10 * MINUTE),
            self._row("$two", 30 * MINUTE, room=room_y),
            self._row("$one", 61 * MINUTE),
        )

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "You have chat messages in 2 projects")
        self.assertIn(
            "- Project X (Org One): 2 unread messages from Alice Smith, 2 mentions - "
            + self._link(self.project),
            message.body,
        )
        self.assertIn(
            "- Project Y (Org Two): 1 unread message from Alice Smith, 1 mention - "
            + self._link(project_y),
            message.body,
        )
        # The room with the oldest ask comes first.
        self.assertLess(
            message.body.index("Project X"), message.body.index("Project Y")
        )
        self.assertSettled(first, second, young)

    def test_second_mail_waits_four_hours(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            last_chat_mail_at=NOW - 3 * HOUR
        )

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertPending(ask)

        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            last_chat_mail_at=NOW - 4 * HOUR - MINUTE
        )

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        self.assertSettled(ask)
        self.assertEqual(self._profile(self.bob).last_chat_mail_at, NOW)

    def test_level_off_and_opted_out_users_get_nothing(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            email_level=models.EmailLevels.OFF
        )
        opted_out = self._person(
            "carol",
            CAROL,
            "Carol",
            "White",
            email_level="mentions",
            notifications_enabled=False,
        )
        no_email = self._person(
            "dave", f"@dave:{DOMAIN}", "Dave", "Green", email_level="mentions", email=""
        )
        User.objects.filter(username="system_robot").delete()
        robot = self._person(
            "system_robot", f"@system_robot:{DOMAIN}", "", "", email_level="mentions"
        )
        pending = [
            self._ask(user, f"$ask-{user.username}", 2 * HOUR)
            for user in (self.bob, opted_out, no_email, robot)
        ]

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertPending(*pending)

    def test_disabled_mail_type_polls_nothing_and_drops_what_is_pending(self):
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._new_chat(self.bob, 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))
        Notification.objects.filter(key=asks.NOTIFICATION_KEY).update(enabled=False)

        self.assertFalse(asks.is_chat_mail_enabled())
        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertSettled(ask)
        self.assertIsNone(self._new_chat_at(self.bob))

        Notification.objects.filter(key=asks.NOTIFICATION_KEY).delete()

        self.assertFalse(asks.is_chat_mail_enabled())
        self.assertEqual(chat_mail.run(), 0)

    @override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False)
    def test_chat_notifications_off_polls_nothing_and_drops_what_is_pending(self):
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._new_chat(self.bob, 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertSettled(ask)
        self.assertIsNone(self._new_chat_at(self.bob))

    @override_config(MATRIX_ENABLED=False)
    def test_matrix_off_polls_nothing_and_drops_what_is_pending(self):
        # Rows only: the homeserver is not asked. Else what waited when Matrix
        # went off would be mailed days late once it is back on.
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._new_chat(self.bob, 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertSettled(ask)
        self.assertIsNone(self._new_chat_at(self.bob))

    def test_mail_off_keeps_a_new_chat_mark_the_os_push_may_still_read(self):
        # The "you were added" push reads the mark seconds after the join; a
        # run landing in between must not clear it under the push. Older
        # marks still go, so none is mailed once mail is back on.
        Notification.objects.filter(key=asks.NOTIFICATION_KEY).update(enabled=False)
        self._new_chat(self.bob, MINUTE)
        self._new_chat(self.alice, 2 * HOUR)

        self.assertEqual(chat_mail.run(NOW), 0)

        self.assertEqual(self._new_chat_at(self.bob), NOW - MINUTE)
        self.assertIsNone(self._new_chat_at(self.alice))

    def test_switching_mail_on_mails_no_old_unread_at_level_all(self):
        # Level All lists unread messages, which no ask row holds: what came
        # while mail was off must not fill the next morning mail.
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        self._rows(ALICE, self._row("$hi", at=at(7, 30), sender=BOB))
        mail_type = Notification.objects.filter(key=asks.NOTIFICATION_KEY)
        mail_type.update(enabled=False)
        chat_mail.run(at(7, 45))

        mail_type.update(enabled=True)

        self.assertEqual(chat_mail.run(at(8)), 0)
        self.assertEqual(mail.outbox, [])

    def _old_backlog(self):
        # Opted in long ago, so the opt-in settled none of it.
        self._set_profile(self.bob, email_level_changed_at=NOW - 30 * DAY)
        self._new_chat(self.bob, 3 * DAY)
        self._rows(BOB, self._row("$old", 3 * DAY))
        return self._ask(self.bob, "$old", 3 * DAY)

    def assertNoBacklogMailed(self, ask):
        self.assertEqual(chat_mail.run(), 0)
        self.assertEqual(mail.outbox, [])
        self.assertSettled(ask)
        self.assertIsNone(self._new_chat_at(self.bob))

    def test_switching_the_mail_type_on_mails_no_backlog(self):
        ask = self._old_backlog()
        mail_type = Notification.objects.filter(key=asks.NOTIFICATION_KEY)
        mail_type.update(enabled=False)
        chat_mail.run()

        mail_type.update(enabled=True)

        self.assertNoBacklogMailed(ask)

    def test_switching_chat_notifications_on_mails_no_backlog(self):
        ask = self._old_backlog()
        with override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False):
            chat_mail.run()

        self.assertNoBacklogMailed(ask)

    def test_bot_rows_are_ignored(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        # The bot's own row for the asked event would make it look read or
        # unread; only rows from people count.
        bot_ask = self._ask(self.bob, "$bot-ask", 61 * MINUTE, sender=BOT)
        self._rows(
            BOB,
            self._row("$welcome", 5 * MINUTE, sender=BOT),
            self._row("$bot-ask", 61 * MINUTE, sender=BOT),
            self._row("$ask", 61 * MINUTE),
        )

        self.assertEqual(chat_mail.run(), 1)

        body = mail.outbox[0].body
        self.assertIn(
            "- Project X (Org One): 1 unread message from Alice Smith, 1 mention - ",
            body,
        )
        self.assertNotIn(BOT, body)
        self.assertSettled(ask, bot_ask)

    def test_concurrent_run_sends_once(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))
        # Two overlapping runs each read the profile before either sends.
        pending = chat_mail.collect(chat_mail.candidate_profiles(NOW).get(), NOW)
        self.assertTrue(chat_mail.is_due(pending, NOW))

        self.assertTrue(chat_mail.send(pending, NOW))
        self.assertFalse(chat_mail.send(pending, NOW))

        self.assertEqual(len(mail.outbox), 1)
        self.assertSettled(ask)

    def test_level_off_after_selection_sends_nothing(self):
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))
        profile = models.MatrixUserProfile.objects.filter(user=self.bob)
        user = User.all_objects.filter(pk=self.bob.pk)
        # Each lands after the run read the profile and the rows.
        for queryset, change in (
            (profile, {"email_level": models.EmailLevels.OFF}),
            (profile, {"pause_until": NOW + MINUTE}),
            (user, {"is_active": False}),
            (user, {"notifications_enabled": False}),
            (user, {"email": ""}),
        ):
            with self.subTest(**change):
                pending = chat_mail.collect(
                    chat_mail.candidate_profiles(NOW).get(), NOW
                )
                self.assertTrue(chat_mail.is_due(pending, NOW))
                before = queryset.values(*change).get()
                queryset.update(**change)

                self.assertFalse(chat_mail.send(pending, NOW))

                queryset.update(**before)

        self.assertEqual(mail.outbox, [])
        self.assertPending(ask)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)

        pending = chat_mail.collect(chat_mail.candidate_profiles(NOW).get(), NOW)

        self.assertTrue(chat_mail.send(pending, NOW))

        self.assertEqual(len(mail.outbox), 1)
        self.assertSettled(ask)

    def test_paused_user_gets_nothing_until_pause_ends(self):
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))
        pause_until = NOW + 3 * HOUR
        self._set_profile(self.bob, pause_until=pause_until)

        self.assertEqual(chat_mail.run(), 0)
        self.assertEqual(chat_mail.run(pause_until - MINUTE), 0)

        self.assertEqual(mail.outbox, [])
        # Not read while paused, so nothing settles either.
        self.list_notifications.assert_not_called()
        self.assertPending(ask)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)

        self.assertEqual(chat_mail.run(pause_until), 1)

        self.assertEqual(
            mail.outbox[0].subject, "Alice Smith mentioned you in Project X"
        )
        ask.refresh_from_db()
        self.assertEqual(ask.settled_at, pause_until)

    def test_homeserver_error_skips_only_that_user(self):
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        bob_ask = self._ask(self.bob, "$bob", 2 * HOUR)
        carol_ask = self._ask(carol, "$carol", 2 * HOUR)
        self.notifications[BOB] = matrix_client.MatrixClientError("upstream said no")
        self._rows(CAROL, self._row("$carol", 2 * HOUR))

        with self.assertLogs(chat_mail.logger, "WARNING") as logs:
            self.assertEqual(chat_mail.run(), 1)

        self.assertEqual([message.to for message in mail.outbox], [[carol.email]])
        self.assertPending(bob_ask)
        self.assertSettled(carol_ask)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)
        output = "\n".join(logs.output)
        self.assertIn(f"user {self.bob.pk}", output)
        self.assertIn("MatrixClientError", output)
        self.assertNotIn("upstream said no", output)

    def test_archived_room_and_inactive_user_get_nothing(self):
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        bob_ask = self._ask(self.bob, "$bob", 2 * HOUR)
        carol_ask = self._ask(carol, "$carol", 2 * HOUR)
        self._rows(BOB, self._row("$bob", 2 * HOUR))
        self._rows(CAROL, self._row("$carol", 2 * HOUR))

        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ARCHIVED
        )

        self.assertEqual(chat_mail.run(), 0)
        self.list_notifications.assert_not_called()

        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ACTIVE
        )
        User.objects.filter(pk__in=[self.bob.pk, carol.pk]).update(is_active=False)

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertPending(bob_ask, carol_ask)

    def test_member_who_left_the_room_is_not_mailed(self):
        left = self._ask(
            self.bob, "$everyone", 2 * HOUR, kind=models.AskKinds.ROOM_MENTION
        )
        # The homeserver still returns the unread row of a room Bob has left.
        self._rows(BOB, self._row("$everyone", 2 * HOUR))
        models.MatrixRoomMember.objects.filter(room=self.room, user=self.bob).update(
            membership_state=models.MembershipStates.LEFT
        )

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        self.assertPending(left)

        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        models.MatrixRoomMember.objects.create(
            room=room_y,
            user=self.bob,
            matrix_user_id=BOB,
            membership_state=models.MembershipStates.JOINED,
        )
        kept = self._ask(self.bob, "$kept", 90 * MINUTE, room=room_y)
        self._rows(
            BOB,
            self._row("$kept", 90 * MINUTE, room=room_y),
            self._row("$everyone", 2 * HOUR),
        )

        self.assertEqual(chat_mail.run(), 1)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Alice Smith mentioned you in Project Y")
        self.assertIn(self._link(project_y), message.body)
        self.assertNotIn("Project X", message.body)
        self.assertSettled(kept)
        # Not settled either: it ages out in the daily cleanup.
        self.assertPending(left)

    def test_soft_time_limit_stops_the_run(self):
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        self._ask(self.bob, "$bob", 2 * HOUR)
        self._ask(carol, "$carol", 2 * HOUR)
        self.notifications[BOB] = SoftTimeLimitExceeded()
        self._rows(CAROL, self._row("$carol", 2 * HOUR))

        with self.assertRaises(SoftTimeLimitExceeded):
            chat_mail.run()

        self.assertEqual(mail.outbox, [])

    def test_task_stops_quietly_at_the_soft_time_limit(self):
        # Raised, Celery would hand the traceback to Sentry, and its frames
        # hold the notification rows.
        self._ask(self.bob, "$bob", 2 * HOUR)
        self.notifications[BOB] = SoftTimeLimitExceeded()

        with self.assertLogs(tasks.logger, "WARNING") as logs:
            self.assertEqual(tasks.send_chat_mail(), {"status": "stopped"})

        self.assertEqual(mail.outbox, [])
        (record,) = logs.records
        self.assertIsNone(record.exc_info)
        self.assertIn("SoftTimeLimitExceeded", record.getMessage())

    def test_a_run_still_going_keeps_the_next_from_starting(self):
        # A slow homeserver can keep a run going past the next beat.
        task = tasks.send_chat_mail
        lock = task.get_unique_key((), {})
        cache.set(lock, "running-task-id", timeout=60)
        self.addCleanup(cache.delete, lock)

        with mock.patch("celery.app.task.Task.apply_async") as publish:
            task.apply_async()

        publish.assert_not_called()
        self.assertIsInstance(task, core_tasks.BackgroundTask)
        self.assertEqual(
            celeryconf.PriorityRouter().route_for_task(task.name),
            {"queue": "background-durable"},
        )

    def _people_with_due_asks(self, count):
        """``count`` more members at level Mentions, each with a due ask."""
        people = []
        for n in range(count):
            matrix_user_id = f"@member{n}:{DOMAIN}"
            user = self._person(
                f"member{n}", matrix_user_id, "Member", str(n), email_level="mentions"
            )
            self._ask(user, f"$member{n}", 2 * HOUR)
            self._rows(matrix_user_id, self._row(f"$member{n}", 2 * HOUR))
            people.append((user, matrix_user_id))
        return people

    def _polled(self):
        return [call.args[0] for call in self.list_notifications.call_args_list]

    def test_a_hung_homeserver_stops_the_run(self):
        people = self._people_with_due_asks(4)
        for _, matrix_user_id in people:
            self.notifications[matrix_user_id] = matrix_client.MatrixClientError(
                "timed out"
            )

        with (
            mock.patch.object(chat_mail, "HOMESERVER_FAILURES_MAX", 2),
            self.assertLogs(chat_mail.logger, "WARNING") as logs,
        ):
            self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(self._polled(), [people[0][1], people[1][1]])
        stops = [line for line in logs.output if "stopped" in line]
        self.assertEqual(len(stops), 1, logs.output)

        # The homeserver is back: the next run starts behind the members the
        # failed one reached, then comes round to them.
        for n, (_, matrix_user_id) in enumerate(people):
            self._rows(matrix_user_id, self._row(f"$member{n}", 2 * HOUR))
        self.list_notifications.reset_mock()
        with mock.patch.object(chat_mail, "HOMESERVER_FAILURES_MAX", 2):
            chat_mail.run()

        self.assertEqual(
            self._polled(), [people[2][1], people[3][1], people[0][1], people[1][1]]
        )

    def test_a_locked_account_or_a_success_does_not_count_towards_the_stop(self):
        people = self._people_with_due_asks(4)
        failing = matrix_client.MatrixClientError("timed out")
        self.notifications[people[0][1]] = failing
        self.notifications[people[1][1]] = matrix_client.MatrixUserLocked("locked")
        self.notifications[people[2][1]] = failing
        # A locked account and an answer both show the homeserver is up.
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        self._ask(carol, "$carol", 2 * HOUR)
        self.notifications[CAROL] = failing
        self._person("dave", f"@dave:{DOMAIN}", "Dave", "Green", email_level="mentions")

        with (
            mock.patch.object(chat_mail, "HOMESERVER_FAILURES_MAX", 2),
            self.assertLogs(chat_mail.logger, "WARNING") as logs,
        ):
            self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(
            self._polled(), [matrix_user_id for _, matrix_user_id in people] + [CAROL]
        )
        self.assertFalse([line for line in logs.output if "stopped" in line])

    def test_a_run_stops_at_its_deadline_and_the_next_resumes_after_it(self):
        people = self._people_with_due_asks(3)
        deadline = chat_mail.RUN_DEADLINE.total_seconds()
        # Started at 0; the deadline has passed when the second member's turn comes.
        clock = iter([0, 1, deadline + 1])

        with (
            mock.patch.object(chat_mail, "_monotonic", lambda: next(clock)),
            self.assertLogs(chat_mail.logger, "WARNING") as logs,
        ):
            self.assertEqual(chat_mail.run(), 1)

        self.assertEqual([m.to for m in mail.outbox], [[people[0][0].email]])
        self.assertIn("deadline", "\n".join(logs.output))
        self.assertEqual(
            cache.get(chat_mail.RESUME_KEY), self._profile(people[0][0]).pk
        )

        # A later beat: the first member is inside their gap, the other two
        # are reached first.
        self.list_notifications.reset_mock()
        self.assertEqual(chat_mail.run(NOW + 5 * MINUTE), 2)

        self.assertEqual(self._polled(), [people[1][1], people[2][1]])
        # The pass came round to the start, so the run after begins there.
        self.assertIsNone(cache.get(chat_mail.RESUME_KEY))

    def test_a_soft_time_limit_also_leaves_where_to_resume(self):
        people = self._people_with_due_asks(3)
        self.notifications[people[1][1]] = SoftTimeLimitExceeded()

        with self.assertRaises(SoftTimeLimitExceeded):
            chat_mail.run()

        self.notifications[people[1][1]] = matrix_client.NotificationRows(
            [self._row("$member1", 2 * HOUR)], complete=True
        )
        self.list_notifications.reset_mock()
        chat_mail.run()

        self.assertEqual(self._polled(), [people[2][1], people[1][1]])

    def test_truncated_read_leaves_older_asks_pending(self):
        # The read stopped at a row 150 min old: an older ask's row may sit on
        # a page that wasn't read, a newer ask without a row has none.
        older = self._ask(self.bob, "$older", 3 * HOUR)
        gone = self._ask(self.bob, "$gone", 2 * HOUR)
        unread = self._ask(self.bob, "$unread", 61 * MINUTE)
        self._rows(
            BOB,
            self._row("$unread", 61 * MINUTE),
            self._row("$chatter", 150 * MINUTE),
            complete=False,
        )

        with self.assertLogs(chat_mail.logger, "WARNING") as logs:
            self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        self.assertSettled(gone, unread)
        self.assertPending(older)
        self.assertIn(f"user {self.bob.pk}", "\n".join(logs.output))

        # A truncated read with no rows at all settles nothing, however old:
        # nothing says the ask's row is behind newer ones.
        lone = self._ask(self.alice, "$lone", 2 * HOUR, sender=BOB)
        lone_old = self._ask(
            self.alice,
            "$lone-old",
            chat_mail.HELD_ASK_MAX_AGE + MINUTE,
            sender=BOB,
        )
        models.MatrixUserProfile.objects.filter(user=self.alice).update(
            email_level="mentions"
        )
        self._rows(ALICE, complete=False)

        with self.assertLogs(chat_mail.logger, "WARNING"):
            self.assertEqual(chat_mail.run(), 0)

        self.assertPending(lone, lone_old)

    def test_held_ask_is_settled_past_a_due_time_and_a_gap(self):
        # Behind more rows than a read returns, its row is never reached; kept,
        # it would make every run read all the pages again.
        bound = chat_mail.ASK_DUE_AFTER + chat_mail.MAIL_GAP
        young = self._ask(self.bob, "$young", bound - MINUTE)
        old = self._ask(self.bob, "$old", bound + MINUTE)
        self._rows(BOB, self._row("$chatter", 61 * MINUTE), complete=False)

        with self.assertLogs(chat_mail.logger, "WARNING"):
            self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.assertPending(young)
        self.assertSettled(old)
        self.assertTrue(
            chat_mail.candidate_profiles(NOW).filter(user=self.bob).exists()
        )

        later = NOW + 2 * MINUTE
        with self.assertLogs(chat_mail.logger, "WARNING"):
            self.assertEqual(chat_mail.run(later), 0)

        self.assertEqual(mail.outbox, [])
        young.refresh_from_db()
        self.assertEqual(young.settled_at, later)
        self.assertFalse(
            chat_mail.candidate_profiles(later).filter(user=self.bob).exists()
        )

    def test_subject_collapses_whitespace(self):
        User.objects.filter(pk=self.alice.pk).update(first_name="Alice\r\n")
        Project.objects.filter(pk=self.project.pk).update(name="Project\n\tX")
        self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(
            mail.outbox[0].subject, "Alice Smith mentioned you in Project X"
        )

    def test_direct_mention_names_the_subject(self):
        carol = self._person("carol", CAROL, "Carol", "White")
        self._ask(self.bob, "$everyone", 2 * HOUR, kind=models.AskKinds.ROOM_MENTION)
        self._ask(self.bob, "$direct", 90 * MINUTE, sender=CAROL)
        self._ask(self.bob, "$direct-later", 80 * MINUTE)
        self._rows(
            BOB,
            self._row("$direct-later", 80 * MINUTE),
            self._row("$direct", 90 * MINUTE, sender=CAROL),
            self._row("$everyone", 2 * HOUR),
        )

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(
            mail.outbox[0].subject,
            f"{carol.full_name} mentioned you in Project X",
        )

    def test_room_mention_subject(self):
        self._ask(self.bob, "$everyone", 2 * HOUR, kind=models.AskKinds.ROOM_MENTION)
        self._rows(BOB, self._row("$everyone", 2 * HOUR))

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(
            mail.outbox[0].subject, "Alice Smith notified everyone in Project X"
        )

    def test_room_line_counts_unread_rows_and_senders(self):
        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        self._person("carol", CAROL, "Carol", "White")
        self._ask(self.bob, "$ask", 61 * MINUTE)
        rows = [
            self._row("$e", 5 * MINUTE, sender=f"@eve:{DOMAIN}"),
            self._row("$d", 10 * MINUTE, sender=f"@dan:{DOMAIN}"),
            self._row("$c", 20 * MINUTE, sender=CAROL),
            self._row("$a2", 30 * MINUTE),
            self._row("$f", 40 * MINUTE, sender=f"@frank:{DOMAIN}"),
            # A homeserver repeating a page returns rows twice.
            self._row("$f", 40 * MINUTE, sender=f"@frank:{DOMAIN}"),
            self._row("$read", 50 * MINUTE, sender=f"@gina:{DOMAIN}", read=True),
            self._row("$elsewhere", 55 * MINUTE, room=room_y),
            self._row("$ask", 61 * MINUTE),
        ]
        self._rows(BOB, *rows)

        self.assertEqual(chat_mail.run(), 1)

        body = mail.outbox[0].body
        self.assertIn(
            f"- Project X (Org One): 6 unread messages from @eve:{DOMAIN}, "
            f"@dan:{DOMAIN}, Carol White and 2 others, 1 mention - ",
            body,
        )
        self.assertNotIn("Project Y", body)

    def test_failed_send_keeps_the_asks_for_the_next_allowed_run(self):
        """A broadcast_mail that raises stands for a mail server that can't be
        reached at all."""
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        with (
            mock.patch.object(
                chat_mail.core_utils,
                "broadcast_mail",
                side_effect=RuntimeError("smtp said no"),
            ),
            self.assertLogs(chat_mail.logger, "ERROR") as logs,
        ):
            self.assertEqual(chat_mail.run(), 0)

        self.assertPending(ask)
        # The claim stays, so the failure is not retried every five minutes.
        self.assertEqual(self._profile(self.bob).last_chat_mail_at, NOW)
        output = "\n".join(logs.output)
        self.assertIn("RuntimeError", output)
        self.assertNotIn("smtp said no", output)

    def test_a_mail_the_server_refused_keeps_its_items(self):
        # broadcast_mail logs and swallows a per-recipient failure, as a 4xx
        # at RCPT or a reset mid-session, and returns no recipients.
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._new_chat(self.bob, 2 * HOUR)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        with (
            mock.patch.object(
                chat_mail.core_utils,
                "send_mail",
                side_effect=smtplib.SMTPRecipientsRefused({}),
            ),
            self.assertLogs(chat_mail.logger, "WARNING") as logs,
        ):
            self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.assertPending(ask)
        self.assertIsNotNone(self._new_chat_at(self.bob))
        self.assertIn(f"user {self.bob.pk}", "\n".join(logs.output))
        # The claim stays: the next try waits out the gap, as after a mail.
        self.assertEqual(self._profile(self.bob).last_chat_mail_at, NOW)
        self.assertEqual(chat_mail.run(NOW + MAIL_GAP_MINUS_MINUTE), 0)

        self.assertEqual(chat_mail.run(NOW + chat_mail.MAIL_GAP), 1)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("you were added to this chat", mail.outbox[0].body)
        ask.refresh_from_db()
        self.assertEqual(ask.settled_at, NOW + chat_mail.MAIL_GAP)
        self.assertIsNone(self._new_chat_at(self.bob))

    def test_a_mail_type_switched_off_mid_run_settles_nothing(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))
        pending = chat_mail.collect(chat_mail.candidate_profiles(NOW).get(), NOW)
        Notification.objects.filter(key=asks.NOTIFICATION_KEY).update(enabled=False)

        self.assertFalse(chat_mail.send(pending, NOW))

        self.assertEqual(mail.outbox, [])
        self.assertPending(ask)

    def test_a_soft_time_limit_swallowed_by_the_send_ends_the_run(self):
        # broadcast_mail catches Exception per recipient, SoftTimeLimitExceeded
        # included. The limit is 20 minutes, the run's deadline 4: by the next
        # member's turn the deadline has passed.
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        bob_ask = self._ask(self.bob, "$bob", 2 * HOUR)
        carol_ask = self._ask(carol, "$carol", 2 * HOUR)
        self._rows(BOB, self._row("$bob", 2 * HOUR))
        self._rows(CAROL, self._row("$carol", 2 * HOUR))
        deadline = chat_mail.RUN_DEADLINE.total_seconds()
        clock = iter([0, 1, deadline + 1])

        with (
            mock.patch.object(
                chat_mail.core_utils, "send_mail", side_effect=SoftTimeLimitExceeded
            ),
            mock.patch.object(chat_mail, "_monotonic", lambda: next(clock)),
            self.assertLogs(chat_mail.logger, "WARNING"),
        ):
            self.assertEqual(chat_mail.run(), 0)

        self.assertPending(bob_ask, carol_ask)
        self.assertEqual(self._polled(), [BOB])

    def test_each_mail_is_stamped_with_the_time_it_was_sent(self):
        # A run can last minutes; a mail stamped with the run's start would
        # let the member's next one come that much early.
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        self._ask(self.bob, "$bob", 2 * HOUR)
        self._ask(carol, "$carol", 2 * HOUR)
        self._rows(BOB, self._row("$bob", 2 * HOUR))
        self._rows(CAROL, self._row("$carol", 2 * HOUR))
        clock = (NOW + n * MINUTE for n in itertools.count())

        with mock.patch.object(
            chat_mail, "timezone", mock.Mock(now=lambda: next(clock))
        ):
            self.assertEqual(chat_mail.run(), 2)

        bob_at = self._profile(self.bob).last_chat_mail_at
        carol_at = self._profile(carol).last_chat_mail_at
        self.assertLess(NOW, bob_at)
        self.assertLess(bob_at, carol_at)

    def test_asks_from_before_opting_in_are_not_mailed(self):
        # Alice is at level off; her asks are recorded all the same.
        before = self._ask(self.alice, "$before", 2 * HOUR, sender=BOB)
        client = APIClient()
        client.force_authenticate(self.alice)

        response = client.patch(
            reverse("matrix-email-settings"),
            {"email_level": "mentions"},
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.assertSettled(before)

        after = self._ask(self.alice, "$after", -30 * MINUTE, sender=BOB)
        self._rows(
            ALICE,
            self._row("$after", at=NOW + 30 * MINUTE, sender=BOB),
            self._row("$before", 2 * HOUR, sender=BOB),
        )

        self.assertEqual(chat_mail.run(NOW + 2 * HOUR), 1)

        message = mail.outbox[0]
        self.assertEqual(message.to, [self.alice.email])
        self.assertEqual(message.subject, "Bob Brown mentioned you in Project X")
        self.assertIn(
            "- Project X (Org One): 2 unread messages from Bob Brown, 1 mention - ",
            message.body,
        )
        after.refresh_from_db()
        self.assertEqual(after.settled_at, NOW + 2 * HOUR)

    def test_mail_contains_unsubscribe_link(self):
        self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        self.assertEqual(chat_mail.run(), 1)

        message = mail.outbox[0]
        match = UNSUBSCRIBE_LINK_RE.search(str(message.body))
        assert match is not None, message.body
        self.assertIn(f"Unsubscribe from chat email: {match.group(0)}", message.body)
        self.assertEqual(user_of_link(match), self.bob)
        html = html_body(message)
        self.assertIn(f'href="{match.group(0)}"', html)

    def test_the_link_of_a_sent_mail_unsubscribes(self):
        # The change time goes through the token as text and back into an
        # UPDATE's WHERE: it must match the stored one to the microsecond,
        # and a member who never changed level has none.
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        client = APIClient()
        client.force_authenticate(self.bob)
        with freeze_time(NOW - 2 * HOUR + datetime.timedelta(microseconds=123457)):
            response = client.patch(
                reverse("matrix-email-settings"),
                {"email_level": "all"},
                format="json",
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._profile(self.bob).email_level_changed_at.microsecond, 123457
        )
        self.assertIsNone(self._profile(carol).email_level_changed_at)
        for user, matrix_user_id in ((self.bob, BOB), (carol, CAROL)):
            self._ask(user, f"$ask-{user.username}", 61 * MINUTE)
            self._rows(matrix_user_id, self._row(f"$ask-{user.username}", 61 * MINUTE))

        self.assertEqual(chat_mail.run(), 2)

        for message in mail.outbox:
            (user,) = [u for u in (self.bob, carol) if [u.email] == message.to]
            with self.subTest(user=user.username):
                token = present(UNSUBSCRIBE_LINK_RE.search(str(message.body))).group(1)
                response = APIClient().post(
                    reverse("matrix-email-unsubscribe"), {"token": token}
                )
                self.assertEqual(response.status_code, 200, response.data)
                self.assertEqual(
                    self._profile(user).email_level, models.EmailLevels.OFF
                )

    def test_a_level_change_after_the_read_loses_the_claim(self):
        # The mail would carry a link minted from the old change time, which
        # the unsubscribe endpoint rejects, and list what the old level asks.
        ask = self._ask(self.bob, "$ask", 2 * HOUR)
        self._rows(BOB, self._row("$ask", 2 * HOUR))
        for level in (models.EmailLevels.ALL, models.EmailLevels.MENTIONS):
            with self.subTest(level=level):
                pending = chat_mail.collect(
                    chat_mail.candidate_profiles(NOW).get(), NOW
                )
                self.assertTrue(chat_mail.is_due(pending, NOW))
                self._set_profile(
                    self.bob, email_level=level, email_level_changed_at=NOW
                )

                self.assertFalse(chat_mail.send(pending, NOW))

        self.assertEqual(mail.outbox, [])
        self.assertPending(ask)
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)

    def test_headers_only_when_mastermind_url_set(self):
        self._ask(self.bob, "$bob", 61 * MINUTE)
        self._rows(BOB, self._row("$bob", 61 * MINUTE))

        # An operator may type the address with a trailing slash.
        with override_waldur_core_settings(MASTERMIND_URL="https://api.example.com/"):
            self.assertEqual(chat_mail.run(), 1)

        headers = mail.outbox[0].extra_headers
        self.assertEqual(headers["List-Unsubscribe-Post"], "List-Unsubscribe=One-Click")
        endpoint = "https://api.example.com" + reverse("matrix-email-unsubscribe")
        match = re.fullmatch(
            "<" + re.escape(endpoint + "?token=") + r"(.+)>",
            headers["List-Unsubscribe"],
        )
        assert match is not None, headers["List-Unsubscribe"]
        self.assertEqual(user_of_link(match), self.bob)
        # The same token as the footer link's.
        self.assertEqual(
            present(UNSUBSCRIBE_LINK_RE.search(str(mail.outbox[0].body))).group(1),
            match.group(1),
        )

        # As the SMTP backend writes it. Folded at 78 characters, the
        # unbreakable URL would go out as RFC 2047 encoded words, which mail
        # providers don't read as a URL, and one-click unsubscribe would be
        # silently lost.
        sent = mail.outbox[0].message(policy=email.policy.SMTP).as_bytes()
        self.assertIn(
            f"\r\nList-Unsubscribe: {headers['List-Unsubscribe']}\r\n".encode(),
            sent,
        )
        self.assertNotIn(b"=?utf-8?", sent.split(b"\r\n\r\n")[0])
        received = email.message_from_bytes(sent, policy=email.policy.default)
        self.assertEqual(received["List-Unsubscribe"], headers["List-Unsubscribe"])

        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        self._ask(carol, "$carol", 61 * MINUTE)
        self._rows(CAROL, self._row("$carol", 61 * MINUTE))
        with override_waldur_core_settings(MASTERMIND_URL=""):
            self.assertEqual(chat_mail.run(), 1)

        message = mail.outbox[1]
        self.assertEqual(message.to, [carol.email])
        self.assertNotIn("List-Unsubscribe", message.extra_headers)
        self.assertNotIn("List-Unsubscribe-Post", message.extra_headers)
        # The footer link works without a public API address.
        self.assertEqual(
            user_of_link(UNSUBSCRIBE_LINK_RE.search(str(message.body))), carol
        )

    def test_claim_compares_last_mail_time_in_its_own_where(self):
        # Overlapping runs rely on the compare-and-set sitting in the UPDATE's
        # own WHERE: in a "id IN (SELECT ...)" form Postgres doesn't re-check it
        # against a row a concurrent claim has just changed, and both runs mail.
        self._set_profile(self.bob, last_chat_mail_at=NOW - 5 * HOUR)
        self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))
        pending = chat_mail.collect(chat_mail.candidate_profiles(NOW).get(), NOW)

        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(chat_mail.send(pending, NOW))

        table = models.MatrixUserProfile._meta.db_table
        claims = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].startswith(f'UPDATE "{table}"')
        ]
        self.assertEqual(len(claims), 1, claims)
        claim = claims[0]
        self.assertNotIn("IN (SELECT", claim)
        where = claim.split(" WHERE ", 1)[1]
        # The user check is a correlated EXISTS; the compare is outside it.
        start = where.index("EXISTS(")
        depth, end = 0, start + len("EXISTS")
        for end in range(start + len("EXISTS"), len(where)):
            depth += {"(": 1, ")": -1}.get(where[end], 0)
            if depth == 0:
                break
        outside = where[:start] + where[end + 1 :]
        self.assertIn(f'"{table}"."last_chat_mail_at" = ', outside)

    def test_beat_schedule_registers_tasks(self):
        schedule = {
            name: (entry["task"], entry["schedule"])
            for name, entry in extension.MatrixChatExtension.celery_tasks().items()
        }

        self.assertEqual(
            schedule["waldur-matrix-chat-send-chat-mail"],
            ("waldur_mastermind.matrix_chat.send_chat_mail", crontab(minute="*/5")),
        )
        self.assertEqual(
            schedule["waldur-matrix-chat-cleanup-old-chat-asks"],
            (
                "waldur_mastermind.matrix_chat.cleanup_old_chat_asks",
                crontab(minute=40, hour=3),
            ),
        )
        self.assertEqual(
            tasks.send_chat_mail.name, "waldur_mastermind.matrix_chat.send_chat_mail"
        )
        self.assertEqual(
            tasks.cleanup_old_chat_asks.name,
            "waldur_mastermind.matrix_chat.cleanup_old_chat_asks",
        )

        self._ask(self.bob, "$ask", 61 * MINUTE)
        self._ask(self.bob, "$old", datetime.timedelta(days=8))
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        self.assertEqual(tasks.send_chat_mail(), {"status": "success", "sent_count": 1})
        self.assertEqual(
            tasks.cleanup_old_chat_asks(),
            {"status": "success", "deleted_count": 1, "cleared_count": 0},
        )

    def test_cleanup_clears_new_chats_older_than_the_ask_log(self):
        self._new_chat(self.bob, datetime.timedelta(days=8))
        self._new_chat(self.alice, datetime.timedelta(days=6))

        self.assertEqual(
            tasks.cleanup_old_chat_asks(),
            {"status": "success", "deleted_count": 0, "cleared_count": 1},
        )

        self.assertIsNone(self._new_chat_at(self.bob))
        self.assertEqual(
            self._new_chat_at(self.alice), NOW - datetime.timedelta(days=6)
        )

    @override_config(MATRIX_ENABLED=False)
    def test_cleanup_does_nothing_while_matrix_is_off(self):
        ask = self._ask(self.bob, "$old", 8 * DAY)
        self._new_chat(self.bob, 8 * DAY)

        self.assertEqual(
            tasks.cleanup_old_chat_asks(),
            {"status": "skipped", "deleted_count": 0, "cleared_count": 0},
        )

        self.assertPending(ask)
        self.assertEqual(self._new_chat_at(self.bob), NOW - 8 * DAY)

    def test_cleanup_keeps_a_paused_members_old_items(self):
        # A pause lasts up to the ask log's retention and can start with items
        # days old; they wait for the pause to end, not for the cleanup.
        self._set_profile(self.bob, pause_until=NOW + HOUR)
        bob_ask = self._ask(self.bob, "$bob", 8 * DAY)
        self._ask(self.alice, "$alice", 8 * DAY)
        self._new_chat(self.bob, 8 * DAY)
        self._new_chat(self.alice, 8 * DAY)

        self.assertEqual(
            tasks.cleanup_old_chat_asks(),
            {"status": "success", "deleted_count": 1, "cleared_count": 1},
        )

        self.assertEqual(list(models.MatrixAsk.objects.all()), [bob_ask])
        self.assertEqual(self._new_chat_at(self.bob), NOW - 8 * DAY)
        self.assertIsNone(self._new_chat_at(self.alice))

    def test_new_chat_mailed_after_an_hour(self):
        self._new_chat(self.bob, 59 * MINUTE)
        # Only the bot's welcome is in the room.
        self._rows(BOB, self._row("$welcome", 59 * MINUTE, sender=BOT))

        self.assertEqual(chat_mail.run(), 0)

        self.list_notifications.assert_not_called()
        self.assertEqual(self._new_chat_at(self.bob), NOW - 59 * MINUTE)

        self._new_chat(self.bob, 61 * MINUTE)

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.bob.email])
        self.assertEqual(
            message.subject, "You were added to the team chat of Project X"
        )
        self.assertIn(
            "- Project X (Org One): you were added to this chat - "
            + self._link(self.project),
            message.body,
        )
        self.assertIn(FOOTER, message.body)
        self.assertIsNone(self._new_chat_at(self.bob))
        self.assertEqual(self._profile(self.bob).last_chat_mail_at, NOW)
        self.list_notifications.assert_called_once_with(
            BOB, since=NOW - 61 * MINUTE - datetime.timedelta(seconds=60)
        )

    def test_web_session_after_join_clears_new_chat(self):
        carol = self._person("carol", CAROL, "Carol", "White", email_level="mentions")
        self._new_chat(self.bob, 2 * HOUR)
        self._new_chat(carol, 2 * HOUR)
        # Bob opened Waldur after the join and saw the room there; Carol's tab
        # was open from before it.
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            last_web_session_at=NOW - HOUR
        )
        models.MatrixUserProfile.objects.filter(user=carol).update(
            last_web_session_at=NOW - 3 * HOUR
        )

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual([message.to for message in mail.outbox], [[carol.email]])
        self.assertIsNone(self._new_chat_at(self.bob))
        self.assertIsNone(self._profile(self.bob).last_chat_mail_at)
        # A new chat seen in Waldur needs no homeserver read.
        self.list_notifications.assert_called_once_with(CAROL, since=mock.ANY)

    def test_seven_new_rooms_make_one_mail(self):
        # A role that adds someone to seven project chats at once.
        ages = {"Project X": 61, "Project 2": 90, "Project 7": 10}
        rooms = [(self.project, self.room)]
        for n in range(2, 8):
            project, room = self._room(f"Project {n}", "Org One", f"!r{n}:{DOMAIN}")
            self._join(self.bob, room)
            rooms.append((project, room))
        for n, (project, room) in enumerate(rooms):
            self._new_chat(self.bob, ages.get(project.name, 70 - n) * MINUTE, room)
        self._rows(BOB, self._row("$hi", 5 * MINUTE, room=rooms[1][1]))

        self.assertEqual(chat_mail.run(), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.subject, "You have chat messages in 7 projects")
        self.assertIn(
            "- Project 2 (Org One): you were added to this chat; "
            "1 unread message from Alice Smith - " + self._link(rooms[1][0]),
            message.body,
        )
        self.assertEqual(
            message.body.count(": you were added to this chat"), len(rooms)
        )
        # The room waiting longest comes first.
        order = ["Project 2", "Project 3", "Project 4", "Project 5", "Project 6"]
        order += ["Project X", "Project 7"]
        positions = [message.body.index(f"- {name} (") for name in order]
        self.assertEqual(positions, sorted(positions))
        for _, room in rooms:
            self.assertIsNone(self._new_chat_at(self.bob, room))
        self.list_notifications.assert_called_once()

    def test_new_chat_and_ask_share_the_room_line(self):
        ask = self._ask(self.bob, "$ask", 61 * MINUTE)
        # Younger than an hour, but it goes with the ask that is due.
        self._new_chat(self.bob, 10 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE))

        self.assertEqual(chat_mail.run(), 1)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Alice Smith mentioned you in Project X")
        self.assertIn(
            "- Project X (Org One): you were added to this chat; 1 unread message "
            "from Alice Smith, 1 mention - " + self._link(self.project),
            message.body,
        )
        self.assertEqual(message.body.count("- Project X ("), 1)
        self.assertSettled(ask)
        self.assertIsNone(self._new_chat_at(self.bob))

    def test_new_chat_after_leaving_or_archiving_gets_nothing(self):
        self._new_chat(self.bob, 2 * HOUR)
        models.MatrixRoomMember.objects.filter(room=self.room, user=self.bob).update(
            membership_state=models.MembershipStates.LEFT
        )

        self.assertEqual(chat_mail.run(), 0)

        models.MatrixRoomMember.objects.filter(room=self.room, user=self.bob).update(
            membership_state=models.MembershipStates.JOINED
        )
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ARCHIVED
        )

        self.assertEqual(chat_mail.run(), 0)

        # A room still active after its project went: nothing to name or link
        # to, so not worth a homeserver read on every run.
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ACTIVE, object_id=self.project.pk + 10_000
        )

        self.assertEqual(chat_mail.run(), 0)

        self.assertEqual(mail.outbox, [])
        self.list_notifications.assert_not_called()
        # Dropped, so Bob stops being a candidate.
        self.assertIsNone(self._new_chat_at(self.bob))
        self.assertFalse(chat_mail.candidate_profiles(NOW).exists())

    def test_all_level_unread_waits_for_morning(self):
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        self._rows(ALICE, self._row("$hi", at=at(7, 30), sender=BOB))

        self.assertEqual(chat_mail.run(at(7, 59)), 0)

        self.list_notifications.assert_not_called()

        self.assertEqual(chat_mail.run(at(8)), 1)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, [self.alice.email])
        self.assertEqual(message.subject, "Unread chat messages in Project X")
        self.assertIn(
            "- Project X (Org One): 1 unread message from Bob Brown - "
            + self._link(self.project),
            message.body,
        )
        profile = self._profile(self.alice)
        self.assertEqual(profile.last_chat_mail_at, at(8))
        self.assertEqual(profile.morning_done_on, at(8).date())
        # Never mailed, level never changed: a week back is the limit.
        self.list_notifications.assert_called_once_with(ALICE, since=at(8) - 7 * DAY)

    def test_the_morning_hour_is_a_setting(self):
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        self._rows(ALICE, self._row("$hi", at=at(7, 30), sender=BOB))

        with override_config(MATRIX_CHAT_MAIL_MORNING_HOUR=10):
            self.assertEqual(chat_mail.run(at(9, 59)), 0)
            self.list_notifications.assert_not_called()

            self.assertEqual(chat_mail.run(at(10)), 1)

        self.assertEqual(self._profile(self.alice).last_chat_mail_at, at(10))

    def test_an_out_of_range_morning_hour_falls_back_to_the_default(self):
        # The Django admin writes settings without the API's validation; an
        # hour of 24 would make every run fail.
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        self._rows(ALICE, self._row("$hi", at=at(7, 30), sender=BOB))

        with override_config(MATRIX_CHAT_MAIL_MORNING_HOUR=24):
            self.assertEqual(chat_mail.run(at(8)), 1)

    def test_morning_mail_at_most_once_a_day(self):
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        early = self._row("$early", at=at(7), sender=BOB)
        self._rows(ALICE, early)

        self.assertEqual(chat_mail.run(at(8, 5)), 1)

        later = self._row("$later", at=at(12), sender=BOB)
        self._rows(ALICE, later, early)

        self.assertEqual(chat_mail.run(at(12, 5)), 0)

        self.assertEqual(len(mail.outbox), 1)
        # Not polled: today's morning mail has gone out.
        self.list_notifications.assert_called_once()

        self._rows(ALICE, later, self._row("$early", at=at(7), sender=BOB, read=True))

        self.assertEqual(chat_mail.run(at(8, 5) + DAY), 1)

        self.assertEqual(len(mail.outbox), 2)
        self.assertIn(
            "- Project X (Org One): 1 unread message from Bob Brown - ",
            mail.outbox[1].body,
        )
        self.assertEqual(
            self._profile(self.alice).morning_done_on, (at(8, 5) + DAY).date()
        )

    def test_morning_skipped_after_overnight_mail_is_still_once(self):
        self._set_profile(
            self.alice, email_level=models.EmailLevels.ALL, last_chat_mail_at=at(5)
        )
        self._rows(ALICE, self._row("$night", at=at(6), sender=BOB))

        self.assertEqual(chat_mail.run(at(8, 5)), 0)

        # The 4 h since the overnight mail aren't up: the morning check waits.
        self.list_notifications.assert_not_called()
        self.assertIsNone(self._profile(self.alice).morning_done_on)

        self.assertEqual(chat_mail.run(at(9, 5)), 1)

        self.assertEqual(mail.outbox[0].subject, "Unread chat messages in Project X")
        self.list_notifications.assert_called_once_with(ALICE, since=at(5))

        self._rows(ALICE, self._row("$noon", at=at(13), sender=BOB))

        self.assertEqual(chat_mail.run(at(13, 10)), 0)

        self.assertEqual(len(mail.outbox), 1)
        self.list_notifications.assert_called_once()

    def test_unread_bound_ignores_old_history(self):
        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        self._join(self.alice, room_y)
        self._set_profile(
            self.alice,
            email_level=models.EmailLevels.ALL,
            email_level_changed_at=NOW - DAY,
        )
        self._rows(
            ALICE,
            self._row("$today", at=at(7), room=room_y, sender=BOB),
            self._row("$last-week", 6 * DAY, sender=BOB),
        )

        self.assertEqual(chat_mail.run(at(8, 5)), 1)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Unread chat messages in Project Y")
        self.assertIn(self._link(project_y), message.body)
        self.assertNotIn("Project X", message.body)
        self.list_notifications.assert_called_once_with(ALICE, since=NOW - DAY)

    def test_mentions_level_ignores_plain_unread(self):
        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        self._join(self.bob, room_y)
        chatter = self._row("$chatter", at=at(7), room=room_y)
        self._rows(BOB, chatter)

        self.assertEqual(chat_mail.run(at(8, 5)), 0)

        self.list_notifications.assert_not_called()

        self._ask(self.bob, "$ask", 61 * MINUTE)
        self._rows(BOB, self._row("$ask", 61 * MINUTE), chatter)

        self.assertEqual(chat_mail.run(), 1)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "Alice Smith mentioned you in Project X")
        self.assertNotIn("Project Y", message.body)
        self.assertIsNone(self._profile(self.bob).morning_done_on)

    def test_morning_poll_finding_nothing_new_is_not_repeated(self):
        _, left_room = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        _, archived_room = self._room("Project Z", "Org Two", "!z:" + DOMAIN)
        for room in (left_room, archived_room):
            self._join(self.alice, room)
        models.MatrixRoomMember.objects.filter(room=left_room, user=self.alice).update(
            membership_state=models.MembershipStates.LEFT
        )
        models.MatrixRoom.objects.filter(pk=archived_room.pk).update(
            state=models.RoomStates.ARCHIVED
        )
        self._set_profile(self.alice, email_level=models.EmailLevels.ALL)
        self._rows(
            ALICE,
            self._row("$welcome", at=at(7, 50), sender=BOT),
            self._row("$seen", at=at(7, 40), sender=BOB, read=True),
            self._row("$left", at=at(7, 30), room=left_room, sender=BOB),
            self._row("$archived", at=at(7, 20), room=archived_room, sender=BOB),
        )

        self.assertEqual(chat_mail.run(at(8, 5)), 0)

        self.assertEqual(mail.outbox, [])
        profile = self._profile(self.alice)
        self.assertEqual(profile.morning_done_on, at(8).date())
        self.assertIsNone(profile.last_chat_mail_at)

        self.assertEqual(chat_mail.run(at(8, 10)), 0)

        self.list_notifications.assert_called_once()

    def test_all_level_unread_rides_along_a_due_ask(self):
        project_y, room_y = self._room("Project Y", "Org Two", "!y:" + DOMAIN)
        self._join(self.alice, room_y)
        # Today's morning mail has gone out.
        self._set_profile(
            self.alice,
            email_level=models.EmailLevels.ALL,
            last_chat_mail_at=at(8, 5),
            morning_done_on=at(8).date(),
        )
        self._ask(self.alice, "$ask", 61 * MINUTE, sender=BOB)
        self._rows(
            ALICE,
            self._row("$chatter", 30 * MINUTE, room=room_y, sender=BOB),
            self._row("$ask", 61 * MINUTE, sender=BOB),
        )

        self.assertEqual(chat_mail.run(at(12, 10)), 1)

        message = mail.outbox[0]
        self.assertEqual(message.subject, "You have chat messages in 2 projects")
        self.assertIn(
            "- Project X (Org One): 1 unread message from Bob Brown, 1 mention - "
            + self._link(self.project),
            message.body,
        )
        self.assertIn(
            "- Project Y (Org Two): 1 unread message from Bob Brown - "
            + self._link(project_y),
            message.body,
        )
        # A room with something waiting comes before one with only messages.
        self.assertLess(
            message.body.index("Project X"), message.body.index("Project Y")
        )
        # One read covers the ask and everything since the last mail.
        self.list_notifications.assert_called_once_with(ALICE, since=at(8, 5))


class MorningHourSettingTest(APITestCase):
    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def test_the_hour_must_be_one_of_the_day(self):
        for hour, expected in ((-1, 400), (24, 400), (0, 200), (23, 200)):
            with self.subTest(hour=hour):
                response = self.client.post(
                    "/api/override-settings/",
                    {"MATRIX_CHAT_MAIL_MORNING_HOUR": hour},
                    format="json",
                )

                self.assertEqual(response.status_code, expected, response.data)
