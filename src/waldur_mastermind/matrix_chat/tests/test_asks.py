from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_mastermind.matrix_chat import asks, models
from waldur_mastermind.matrix_chat.tests import fixtures

BOT = "@waldur-bot:matrix.example.com"
SENDER = "@alice:matrix.example.com"


class MentionsInTest(SimpleTestCase):
    def test_mentions_in_drops_sender_and_bot(self):
        content = {
            "body": "hi",
            "m.mentions": {"user_ids": [SENDER, BOT, "@bob:matrix.example.com"]},
        }

        self.assertEqual(
            asks.mentions_in(content, SENDER, BOT),
            (frozenset({"@bob:matrix.example.com"}), False),
        )

    def test_mentions_in_ignores_edits(self):
        content = {
            "m.mentions": {"user_ids": ["@bob:matrix.example.com"], "room": True},
            "m.relates_to": {"rel_type": "m.replace", "event_id": "$original"},
        }

        self.assertEqual(asks.mentions_in(content, SENDER, BOT), (frozenset(), False))

    def test_mentions_in_room_flag(self):
        self.assertEqual(
            asks.mentions_in({"m.mentions": {"room": True}}, SENDER, BOT),
            (frozenset(), True),
        )
        # A reply is not an edit.
        reply = {
            "m.mentions": {"room": True},
            "m.relates_to": {"m.in_reply_to": {"event_id": "$quoted"}},
        }
        self.assertEqual(asks.mentions_in(reply, SENDER, BOT), (frozenset(), True))

    def test_mentions_in_malformed(self):
        for content in (
            None,
            "not a dict",
            {},
            {"m.mentions": ["@bob:matrix.example.com"]},
            {"m.mentions": {"user_ids": "@bob:matrix.example.com"}},
            {"m.mentions": {"user_ids": [42]}},
            {"m.mentions": {"room": "yes"}},
        ):
            with self.subTest(content=content):
                self.assertEqual(
                    asks.mentions_in(content, SENDER, BOT), (frozenset(), False)
                )


@override_config(
    MATRIX_ENABLED=True,
    MATRIX_CHAT_NOTIFICATIONS_ENABLED=True,
    MATRIX_HOMESERVER_URL="https://matrix.example.com",
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
)
class RecordEventsTest(TestCase):
    def setUp(self):
        Notification.objects.update_or_create(
            key=asks.NOTIFICATION_KEY, defaults={"enabled": True}
        )
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room
        self.now = timezone.now()
        self.bob = self._member(self.fixture.admin, "@bob:matrix.example.com")
        self.carol = self._member(self.fixture.manager, "@carol:matrix.example.com")
        self.alice = self._member(self.fixture.member, SENDER)

    def _member(
        self,
        user,
        matrix_user_id,
        state=models.MembershipStates.JOINED,
        email_level=models.EmailLevels.MENTIONS,
    ):
        models.MatrixUserProfile.objects.update_or_create(
            user=user,
            defaults={"matrix_user_id": matrix_user_id, "email_level": email_level},
        )
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=user,
            matrix_user_id=matrix_user_id,
            membership_state=state,
        )
        return user

    def _event(
        self,
        user_ids=(),
        room_wide=False,
        event_id="$ask",
        age: timedelta | None = None,
    ):
        origin = self.now - (age or timedelta(minutes=5))
        return asks.AskEvent(
            room_id=self.room.room_id,
            event_id=event_id,
            sender=SENDER,
            origin_ts_ms=int(origin.timestamp() * 1000),
            user_ids=frozenset(user_ids),
            room_wide=room_wide,
        )

    def _record(self, *events):
        return asks.record_events(list(events), BOT, now=self.now)

    def test_record_mention_for_joined_member(self):
        event = self._event(["@bob:matrix.example.com"])

        self.assertEqual(self._record(event), 1)

        ask = models.MatrixAsk.objects.get()
        self.assertEqual(ask.room, self.room)
        self.assertEqual(ask.event_id, "$ask")
        self.assertEqual(ask.sender, SENDER)
        self.assertEqual(ask.target, self.bob)
        self.assertEqual(ask.kind, models.AskKinds.MENTION)
        self.assertEqual(int(ask.origin_ts.timestamp() * 1000), event.origin_ts_ms)
        self.assertIsNone(ask.settled_at)

    def test_room_wide_fans_out_to_joined_members(self):
        self._member(self.fixture.owner, "@dave:matrix.example.com")
        models.MatrixRoomMember.objects.filter(user=self.fixture.owner).update(
            membership_state=models.MembershipStates.LEFT
        )

        self.assertEqual(self._record(self._event(room_wide=True)), 2)

        self.assertEqual(
            set(models.MatrixAsk.objects.values_list("target", "kind")),
            {
                (self.bob.pk, models.AskKinds.ROOM_MENTION),
                (self.carol.pk, models.AskKinds.ROOM_MENTION),
            },
        )

    def test_a_direct_mention_wins_over_the_room_wide_one(self):
        event = self._event(["@bob:matrix.example.com"], room_wide=True)

        self.assertEqual(self._record(event), 2)

        self.assertEqual(
            set(models.MatrixAsk.objects.values_list("target", "kind")),
            {
                (self.bob.pk, models.AskKinds.MENTION),
                (self.carol.pk, models.AskKinds.ROOM_MENTION),
            },
        )

    def test_nothing_is_recorded_while_chat_mail_is_off(self):
        # Rows kept while it's off would all go out once it's on.
        event = self._event(["@bob:matrix.example.com"])
        mail_type = Notification.objects.filter(key=asks.NOTIFICATION_KEY)
        for name, switched_off in (
            ("matrix", override_config(MATRIX_ENABLED=False)),
            (
                "chat notifications",
                override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False),
            ),
        ):
            with self.subTest(name), switched_off:
                self.assertEqual(self._record(event), 0)
        mail_type.update(enabled=False)

        self.assertEqual(self._record(event), 0)
        self.assertFalse(models.MatrixAsk.objects.exists())

        mail_type.update(enabled=True)

        self.assertEqual(self._record(event), 1)

    def test_mention_of_non_member_records_nothing(self):
        self._member(
            self.fixture.owner,
            "@dave:matrix.example.com",
            state=models.MembershipStates.INVITED,
        )
        event = self._event(["@dave:matrix.example.com", "@eve:matrix.example.com"])

        self.assertEqual(self._record(event), 0)

        self.assertFalse(models.MatrixAsk.objects.exists())

    def test_inactive_room_records_nothing(self):
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=models.RoomStates.ARCHIVED
        )
        unknown = asks.AskEvent(
            room_id="!unknown:matrix.example.com",
            event_id="$elsewhere",
            sender=SENDER,
            origin_ts_ms=int(self.now.timestamp() * 1000),
            user_ids=frozenset({"@bob:matrix.example.com"}),
            room_wide=True,
        )

        recorded = self._record(
            self._event(["@bob:matrix.example.com"], room_wide=True), unknown
        )

        self.assertEqual(recorded, 0)
        self.assertFalse(models.MatrixAsk.objects.exists())

    def test_a_non_project_room_records_nothing(self):
        # Chat mail is only about project rooms, so these asks would never
        # be mailed or settled.
        customer = self.fixture.customer
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            content_type=ContentType.objects.get_for_model(customer),
            object_id=customer.pk,
        )

        event = self._event(["@bob:matrix.example.com"], room_wide=True)

        self.assertEqual(self._record(event), 0)
        self.assertFalse(models.MatrixAsk.objects.exists())

    def test_old_events_are_not_recorded(self):
        event = self._event(["@bob:matrix.example.com"], age=timedelta(days=8))

        self.assertEqual(self._record(event), 0)

        self.assertFalse(models.MatrixAsk.objects.exists())

    def test_recording_twice_is_idempotent(self):
        event = self._event(["@bob:matrix.example.com"])

        self.assertEqual(self._record(event), 1)
        self.assertEqual(self._record(event), 0)

        self.assertEqual(models.MatrixAsk.objects.count(), 1)

    def test_members_at_email_level_off_are_not_recorded(self):
        # Their asks could never be mailed: opting in settles them all.
        models.MatrixUserProfile.objects.filter(user=self.carol).update(
            email_level=models.EmailLevels.OFF
        )
        # A pause holds mail back, so its asks still count.
        models.MatrixUserProfile.objects.filter(user=self.bob).update(
            pause_until=self.now + timedelta(days=1)
        )

        self.assertEqual(self._record(self._event(room_wide=True)), 1)

        self.assertEqual(
            list(models.MatrixAsk.objects.values_list("target", flat=True)),
            [self.bob.pk],
        )

    def test_a_member_without_a_profile_is_not_recorded(self):
        models.MatrixUserProfile.objects.filter(user=self.bob).delete()

        self.assertEqual(self._record(self._event(["@bob:matrix.example.com"])), 0)

    def test_a_batch_costs_the_same_queries_as_one_event(self):
        events = [
            self._event(["@bob:matrix.example.com"], event_id=f"$ask{i}")
            for i in range(5)
        ]

        # Three reads of settings; the mail type, joined members, already recorded
        # asks, one insert.
        with self.assertNumQueries(7):
            self.assertEqual(self._record(*events), 5)

    def test_cleanup_deletes_rows_older_than_the_retention(self):
        self._record(
            self._event(["@bob:matrix.example.com"], event_id="$recent"),
            self._event(
                ["@bob:matrix.example.com"], event_id="$old", age=timedelta(days=6)
            ),
        )

        deleted = asks.cleanup(now=self.now + timedelta(days=2))

        self.assertEqual(deleted, 1)
        self.assertEqual(
            list(models.MatrixAsk.objects.values_list("event_id", flat=True)),
            ["$recent"],
        )

    def test_cleanup_keeps_a_paused_members_asks(self):
        # A pause lasts up to the retention and can start with asks days old;
        # they wait for the pause to end, not for the cleanup.
        for user, pause_until in (
            (self.bob, self.now + timedelta(hours=1)),
            (self.carol, self.now),
        ):
            models.MatrixUserProfile.objects.filter(user=user).update(
                pause_until=pause_until
            )
        models.MatrixUserProfile.objects.filter(user=self.alice).delete()
        # Alice has no chat profile at all.
        for user in (self.bob, self.carol, self.alice):
            models.MatrixAsk.objects.create(
                room=self.room,
                event_id=f"$old-{user.pk}",
                sender=SENDER,
                target=user,
                kind=models.AskKinds.MENTION,
                origin_ts=self.now - timedelta(days=8),
            )

        self.assertEqual(asks.cleanup(now=self.now), 2)

        self.assertEqual(
            list(models.MatrixAsk.objects.values_list("target", flat=True)),
            [self.bob.pk],
        )
