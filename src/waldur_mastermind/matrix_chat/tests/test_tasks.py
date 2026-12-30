import datetime
import threading
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from freezegun import freeze_time

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import asks, commands, models, tasks
from waldur_mastermind.matrix_chat.tests import fixtures


def _posted():
    """What Waldur queued for the bot to post, oldest first."""
    return list(models.MatrixOutboxMessage.objects.values_list("body", flat=True))


def _welcome(starter=None):
    intro = (
        f"{starter} started this chat for the project team."
        if starter
        else "Here the project team can talk, share files and start calls."
    )
    return (
        "**Welcome to this project's team chat!**\n\n"
        f"{intro} Type @ and a name to notify someone."
    )


def _is_welcome(body):
    return body.startswith("**Welcome to this project's team chat!**")


class _WelcomeWitness:
    """Stands in for post_as_bot and notes who had joined when the welcome went out."""

    def __init__(self, room):
        self.room = room
        self.joined = None
        self._post = tasks.post_as_bot

    def __call__(self, room, body, *args, **kwargs):
        if _is_welcome(body):
            self.joined = set(
                models.MatrixRoomMember.objects.filter(
                    room=self.room, membership_state=models.MembershipStates.JOINED
                ).values_list("user__username", flat=True)
            )
        return self._post(room, body, *args, **kwargs)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class ConcurrentCreateRoomTest(TransactionTestCase):
    """Two create_room tasks for one room at once -- ensure_room queued it
    again while the first waited behind a busy queue, say -- create one
    homeserver room."""

    def test_a_second_task_leaves_a_room_another_is_creating(self, mock_client):
        mock_client.is_enabled.return_value = True
        project = structure_factories.ProjectFactory()
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )

        def other_worker():
            try:
                tasks.create_room(str(room.uuid))
            finally:
                connection.close()

        def create_on_homeserver(**kwargs):
            # While this task is at the homeserver, another worker runs the
            # same task on its own connection.
            if mock_client.create_room.call_count == 1:
                worker = threading.Thread(target=other_worker)
                worker.start()
                worker.join(timeout=30)
                self.assertFalse(worker.is_alive())
            return ("!room:matrix.example.com", False)

        mock_client.create_room.side_effect = create_on_homeserver
        with mock.patch.object(tasks.sync_room_members, "delay") as sync:
            tasks.create_room(str(room.uuid))
            # A late one finds it created and leaves it too.
            tasks.create_room(str(room.uuid))

        self.assertEqual(mock_client.create_room.call_count, 1)
        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ACTIVE)
        self.assertEqual(room.room_id, "!room:matrix.example.com")
        sync.assert_called_once_with(str(room.uuid))


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class CreateRoomTaskTest(TestCase):
    def test_creates_room_and_updates_state(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.create_room.return_value = ("!new_room:matrix.example.com", True)

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ct,
            object_id=project.id,
        )

        with override_config(MATRIX_HOMESERVER_DOMAIN="matrix.example.com"):
            tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.room_id, "!new_room:matrix.example.com")
        self.assertEqual(room.state, models.RoomStates.ACTIVE)

    def test_sets_error_state_on_failure(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.create_room.side_effect = Exception("Matrix error")

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ct,
            object_id=project.id,
        )

        tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ERROR)
        self.assertIn("Matrix error", room.error_message)

    def _can_take_alias(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.create_room.return_value = ("!new:example.com", True)
        project = structure_factories.ProjectFactory()
        room = models.MatrixRoom.objects.create(
            room_name=project.name,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )
        tasks.create_room(str(room.uuid))
        return mock_client.create_room.call_args.kwargs["can_take_alias"]

    def test_takes_the_alias_from_a_room_no_waldur_room_uses(self, mock_client):
        can_take_alias = self._can_take_alias(mock_client)

        self.assertTrue(can_take_alias("!left-behind:example.com"))

    def test_leaves_the_alias_of_another_waldur_room_alone(self, mock_client):
        other = structure_factories.ProjectFactory()
        models.MatrixRoom.objects.create(
            room_id="!other:example.com",
            room_name=other.name,
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(other),
            object_id=other.id,
        )
        can_take_alias = self._can_take_alias(mock_client)

        self.assertFalse(can_take_alias("!other:example.com"))

    def test_leaves_the_alias_of_a_parked_room_alone(self, mock_client):
        # A preset load gives a parked room back to its project with its alias.
        models.ParkedMatrixRoom.objects.create(
            room_id="!parked:example.com",
            content_type=ContentType.objects.get_for_model(
                structure_factories.ProjectFactory()
            ),
            scope_uuid="c3000000000000000000000000000001",
            room_data={},
        )
        can_take_alias = self._can_take_alias(mock_client)

        self.assertFalse(can_take_alias("!parked:example.com"))

    def test_projects_sharing_a_uuid_prefix_get_distinct_aliases(self, mock_client):
        # Sequential UUIDs (demo presets) share their leading characters; an
        # alias built from a prefix collided and the second room got none.
        mock_client.is_enabled.return_value = True

        aliases = []
        for uuid in (
            "c3000000000000000000000000000001",
            "c3000000000000000000000000000002",
        ):
            project = structure_factories.ProjectFactory(uuid=uuid)
            room = models.MatrixRoom.objects.create(
                room_name=project.name,
                content_type=ContentType.objects.get_for_model(project),
                object_id=project.id,
            )
            mock_client.create_room.return_value = (f"!{uuid}:example.com", True)
            tasks.create_room(str(room.uuid))
            aliases.append(mock_client.create_room.call_args.kwargs["alias_localpart"])

        self.assertEqual(
            aliases,
            [
                "waldur-c3000000000000000000000000000001",
                "waldur-c3000000000000000000000000000002",
            ],
        )

    def test_second_dispatch_leaves_the_created_room_alone(self, mock_client):
        # Retry is offered on a room that has sat in `creating` for a few
        # minutes, which a backfill queue makes common, so the first task may
        # still be pending when a second one is queued.
        mock_client.is_enabled.return_value = True
        mock_client.create_room.return_value = ("!first:matrix.example.com", True)

        project = structure_factories.ProjectFactory()
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )

        tasks.create_room(str(room.uuid))
        tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ACTIVE)
        self.assertEqual(room.room_id, "!first:matrix.example.com")
        mock_client.create_room.assert_called_once()

    def test_room_of_a_removed_project_is_not_provisioned(self, mock_client):
        # A project removed while its room waited in the queue has already
        # passed pre_delete, so nothing would ever archive a room made now.
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ct,
            object_id=project.id,
        )
        project.delete()

        tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.ERROR)
        self.assertEqual(
            room.error_message,
            "The project was removed before its room was created, "
            "so retrying cannot succeed.",
        )
        mock_client.create_room.assert_not_called()

    def test_skips_when_disabled(self, mock_client):
        mock_client.is_enabled.return_value = False

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_name="Test Project",
            content_type=ct,
            object_id=project.id,
        )

        tasks.create_room(str(room.uuid))

        room.refresh_from_db()
        self.assertEqual(room.state, models.RoomStates.CREATING)
        mock_client.create_room.assert_not_called()


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class InviteUserTaskTest(TestCase):
    def test_invites_user_to_room(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@alice:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(username="alice")
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
            announced_at=timezone.now(),
        )

        tasks.invite_user_to_room(str(room.uuid), str(user.uuid))

        mock_client.invite_user.assert_called_once_with(
            "!test:matrix.example.com", "@alice:matrix.example.com"
        )
        # The appservice accepts the invite on the user's behalf, so no user
        # access token (and no Matrix device) is created for the join.
        mock_client.join_room_as_user.assert_called_once_with(
            "!test:matrix.example.com", "@alice:matrix.example.com"
        )
        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)

    def test_invite_falls_back_to_invited_when_auto_join_fails(self, mock_client):
        # When the join fails, the row is recorded as INVITED — the bot's
        # invite is the durable side effect, and the user can accept later.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@alice:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(username="alice")
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
            announced_at=timezone.now(),
        )

        tasks.invite_user_to_room(str(room.uuid), str(user.uuid))

        mock_client.invite_user.assert_called_once_with(
            "!test:matrix.example.com", "@alice:matrix.example.com"
        )
        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.INVITED)

    def test_sets_power_level_for_admin(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@admin:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 50

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(username="admin")
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
            announced_at=timezone.now(),
        )

        tasks.invite_user_to_room(str(room.uuid), str(user.uuid))

        mock_client.set_power_level.assert_called_once_with(
            "!test:matrix.example.com", "@admin:matrix.example.com", 50
        )

    def test_lowers_the_power_level_of_a_former_admin(self, mock_client):
        # A project admin given a member role instead is invited again by the
        # grant, and must not keep the admin level in the room.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@alice:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(username="alice")
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
            announced_at=timezone.now(),
        )
        models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id="@alice:matrix.example.com",
            power_level=50,
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.invite_user_to_room(str(room.uuid), str(user.uuid))

        mock_client.set_power_level.assert_called_once_with(
            "!test:matrix.example.com", "@alice:matrix.example.com", 0
        )
        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.power_level, 0)

    def test_records_the_member_when_the_power_level_cannot_be_set(self, mock_client):
        # Revocation finds the rooms to kick a user from by their member rows.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@alice:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        mock_client.set_power_level.side_effect = RuntimeError("homeserver down")
        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(username="alice")
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
            announced_at=timezone.now(),
        )

        tasks.invite_user_to_room(str(room.uuid), str(user.uuid))

        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)

    def test_keeps_staff_who_joined_with_the_button_at_their_level(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        project = structure_factories.ProjectFactory()
        staff = structure_factories.UserFactory(username="staff", is_staff=True)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
            announced_at=timezone.now(),
        )
        models.MatrixRoomMember.objects.create(
            room=room,
            user=staff,
            matrix_user_id="@staff:matrix.example.com",
            power_level=tasks.STAFF_POWER_LEVEL,
            membership_state=models.MembershipStates.JOINED,
            manually_joined=True,
        )

        tasks.invite_user_to_room(str(room.uuid), str(staff.uuid))

        mock_client.set_power_level.assert_called_once_with(
            "!test:matrix.example.com",
            "@staff:matrix.example.com",
            tasks.STAFF_POWER_LEVEL,
        )


JOINED_AT = datetime.datetime(2026, 11, 6, 12, 0, tzinfo=datetime.UTC)


@freeze_time(JOINED_AT)
@override_config(
    MATRIX_ENABLED=True,
    MATRIX_CHAT_NOTIFICATIONS_ENABLED=True,
    MATRIX_HOMESERVER_URL="https://matrix.example.com",
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
)
@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class NewChatMarkTest(TestCase):
    """A member's first join to a room is a new chat for the chat mail."""

    def setUp(self):
        Notification.objects.update_or_create(
            key=asks.NOTIFICATION_KEY, defaults={"enabled": True}
        )
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room
        self.user = self.fixture.admin

    def _client(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0

    def _member(self, user=None):
        return models.MatrixRoomMember.objects.get(
            room=self.room, user=user or self.user
        )

    def _existing(self, state, new_chat_pending_at=None):
        return models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=f"@{self.user.username}:matrix.example.com",
            membership_state=state,
            new_chat_pending_at=new_chat_pending_at,
        )

    def test_first_join_marks_new_chat(self, mock_client):
        self._client(mock_client)

        # The room's first sync.
        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertEqual(self._member().new_chat_pending_at, JOINED_AT)

        # A role grant whose join fails leaves an invite, which marks nothing
        # until a later join gets the member in.
        newcomer = structure_factories.UserFactory(username="newcomer")
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")
        tasks.invite_user_to_room(str(self.room.uuid), str(newcomer.uuid))

        self.assertEqual(
            self._member(newcomer).membership_state, models.MembershipStates.INVITED
        )
        self.assertIsNone(self._member(newcomer).new_chat_pending_at)

        mock_client.join_room_as_user.side_effect = None
        later = JOINED_AT + datetime.timedelta(minutes=10)
        with freeze_time(later):
            tasks.invite_user_to_room(str(self.room.uuid), str(newcomer.uuid))

        self.assertEqual(self._member(newcomer).new_chat_pending_at, later)

    def test_rejoin_does_not_mark_new_chat(self, mock_client):
        self._client(mock_client)
        for state in models.GONE_MEMBERSHIP_STATES:
            with self.subTest(state=state):
                member = self._existing(state)

                tasks.invite_user_to_room(str(self.room.uuid), str(self.user.uuid))

                member.refresh_from_db()
                self.assertEqual(
                    member.membership_state, models.MembershipStates.JOINED
                )
                self.assertIsNone(member.new_chat_pending_at)
                member.delete()

        # A member already in the room keeps the new chat it has, unchanged.
        pending_since = JOINED_AT - datetime.timedelta(minutes=30)
        member = self._existing(models.MembershipStates.JOINED, pending_since)

        tasks.sync_project_members_to_room(str(self.room.uuid))
        tasks.invite_user_to_room(str(self.room.uuid), str(self.user.uuid))

        member.refresh_from_db()
        self.assertEqual(member.new_chat_pending_at, pending_since)

    def test_leaving_drops_the_new_chat(self, mock_client):
        # A rejoin keeps the departed member's mark, as it marks nothing itself
        # (test_rejoin_does_not_mark_new_chat), so leaving has to drop it.
        self._client(mock_client)
        newcomer = structure_factories.UserFactory(username="newcomer")
        member = models.MatrixRoomMember.objects.create(
            room=self.room,
            user=newcomer,
            matrix_user_id="@newcomer:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
            new_chat_pending_at=JOINED_AT,
        )

        tasks.kick_user_from_room(str(self.room.uuid), str(newcomer.uuid))

        member.refresh_from_db()
        self.assertEqual(member.membership_state, models.MembershipStates.LEFT)
        self.assertIsNone(member.new_chat_pending_at)

    def test_no_mark_while_chat_mail_is_off(self, mock_client):
        # A mark kept while it's off would go out once it's on.
        self._client(mock_client)
        mail_type = Notification.objects.filter(key=asks.NOTIFICATION_KEY)
        for name, switched_off in (
            ("matrix", override_config(MATRIX_ENABLED=False)),
            (
                "chat notifications",
                override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False),
            ),
        ):
            with self.subTest(name), switched_off:
                models.MatrixRoomMember.objects.all().delete()

                tasks.sync_project_members_to_room(str(self.room.uuid))

                self.assertIsNone(self._member().new_chat_pending_at)
        models.MatrixRoomMember.objects.all().delete()
        mail_type.update(enabled=False)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertEqual(
            self._member().membership_state, models.MembershipStates.JOINED
        )
        self.assertIsNone(self._member().new_chat_pending_at)

    @override_config(PUSH_NOTIFICATIONS_ENABLED=True)
    def test_marked_for_the_os_push_while_chat_mail_is_off(self, mock_client):
        # The "you were added" push reads the mark too, so OS push alone keeps
        # it; the staff switch still stops both.
        self._client(mock_client)
        Notification.objects.filter(key=asks.NOTIFICATION_KEY).update(enabled=False)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertIsNotNone(self._member().new_chat_pending_at)

        models.MatrixRoomMember.objects.all().delete()
        with override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False):
            tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertIsNone(self._member().new_chat_pending_at)

    def test_staff_join_button_does_not_mark_new_chat(self, mock_client):
        # Whoever pressed Join has the room open; "you were added" would be news
        # to nobody.
        self._client(mock_client)
        staff = structure_factories.UserFactory(username="staff", is_staff=True)

        tasks.staff_join_room(str(self.room.uuid), str(staff.uuid))

        member = self._member(staff)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)
        self.assertIsNone(member.new_chat_pending_at)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class RoleNoticeTest(TestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.user = structure_factories.UserFactory(
            username="alice", full_name="Alice Smith"
        )
        self.room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(self.project),
            object_id=self.project.id,
            announced_at=timezone.now(),
        )

    def _invite(self, mock_client, role_name=None):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@alice:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        tasks.invite_user_to_room(
            str(self.room.uuid), str(self.user.uuid), role_name=role_name
        )

    def test_notice_posted_after_join_mentions_member(self, mock_client):
        self._invite(mock_client, role_name="Project Admin")

        notice = models.MatrixOutboxMessage.objects.get(room=self.room)
        self.assertEqual(
            notice.body, "Alice Smith has been granted the Project Admin role."
        )
        # The marker plus the mention tell homeport to toast the new member
        # that they are in this chat now; nobody else gets that toast.
        self.assertEqual(
            notice.extra_content,
            {
                "m.mentions": {"user_ids": ["@alice:matrix.example.com"]},
                "com.waldur.welcome": True,
            },
        )

    def test_role_grant_welcomes_only_once_the_team_is_in(self, mock_client):
        # The room's first sync may still be joining the team when a role is
        # granted; anyone joined after the welcome sees it as history only.
        self.room.announced_at = None
        self.room.save(update_fields=["announced_at"])
        self.project.add_user(self.user, ProjectRole.ADMIN)
        self.project.add_user(
            structure_factories.UserFactory(username="bob"), ProjectRole.MEMBER
        )
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        witness = _WelcomeWitness(self.room)

        with mock.patch.object(tasks, "post_as_bot", side_effect=witness):
            self._invite(mock_client, role_name="Project Admin")

        self.assertEqual(witness.joined, {"alice", "bob"})

    def test_notice_for_a_member_already_in_the_room_is_no_welcome(self, mock_client):
        # A new role for someone already in the chat is news, but not that
        # they were added to it.
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id="@alice:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        self._invite(mock_client, role_name="Project Manager")

        notice = models.MatrixOutboxMessage.objects.get(room=self.room)
        self.assertEqual(
            notice.extra_content,
            {"m.mentions": {"user_ids": ["@alice:matrix.example.com"]}},
        )

    def test_no_notice_when_join_fails(self, mock_client):
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")

        self._invite(mock_client, role_name="Project Admin")

        self.assertEqual(_posted(), [])

    def test_no_notice_without_role_name(self, mock_client):
        # A customer role invites the user to every room of the organization.
        self._invite(mock_client)

        self.assertEqual(_posted(), [])

    def test_role_grant_join_welcomes_an_unannounced_room(self, mock_client):
        # A first sync that joined nobody leaves the room unwelcomed, and the
        # next member in may come by a role grant.
        self.room.announced_at = None
        self.room.save(update_fields=["announced_at"])
        self.project.add_user(self.user, ProjectRole.ADMIN)
        welcome = _welcome()
        notice = "Alice Smith has been granted the Project Admin role."

        self._invite(mock_client, role_name="Project Admin")

        self.assertEqual(_posted(), [welcome, notice])

        # Announced now, so the next grant posts its notice only.
        self._invite(mock_client, role_name="Project Admin")

        self.assertEqual(_posted(), [welcome, notice, notice])


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class KickUserTaskTest(TestCase):
    def test_kicks_user_from_room(self, mock_client):
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        member = models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id="@user:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.kick_user_from_room(str(room.uuid), str(user.uuid))

        mock_client.kick_user.assert_called_once_with(
            "!test:matrix.example.com",
            "@user:matrix.example.com",
            reason="Role revoked in Waldur",
        )
        member.refresh_from_db()
        self.assertEqual(member.membership_state, models.MembershipStates.LEFT)

    def test_skips_when_user_not_member(self, mock_client):
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        tasks.kick_user_from_room(str(room.uuid), str(user.uuid))
        mock_client.kick_user.assert_not_called()

    def test_kicks_user_via_profile_when_no_member_record(self, mock_client):
        # A MatrixRoomMember row can be missing while the user is still joined
        # on the homeserver, so the kick must fall back to their Matrix profile.
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        models.MatrixUserProfile.objects.create(
            user=user,
            matrix_user_id="@user:matrix.example.com",
        )

        tasks.kick_user_from_room(str(room.uuid), str(user.uuid))

        mock_client.kick_user.assert_called_once_with(
            "!test:matrix.example.com",
            "@user:matrix.example.com",
            reason="Role revoked in Waldur",
        )

    def test_retries_when_kick_fails(self, mock_client):
        # A failed kick must propagate so Celery retries it; swallowing the
        # error would silently leave a revoked user with chat access.
        mock_client.is_enabled.return_value = True
        mock_client.kick_user.side_effect = RuntimeError("Matrix unavailable")

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id="@user:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        with self.assertRaises(RuntimeError):
            tasks.kick_user_from_room(str(room.uuid), str(user.uuid))

    def test_kicks_deactivated_user(self, mock_client):
        # Deactivation IS the revocation trigger — User.objects (the active
        # manager) would silently skip the row and leave the deactivated user
        # joined with a live token.
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        user = structure_factories.UserFactory(is_active=False)
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id="@deactivated:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.kick_user_from_room(str(room.uuid), str(user.uuid))

        mock_client.kick_user.assert_called_once_with(
            "!test:matrix.example.com",
            "@deactivated:matrix.example.com",
            reason="Role revoked in Waldur",
        )


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class DisableRoomTaskTest(TestCase):
    def _disabling_room(self):
        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.DISABLING,
            content_type=ct,
            object_id=project.id,
        )
        return room

    @override_config(MATRIX_HISTORY_EXPORT_ENABLED=False)
    def test_deactivation_message_has_no_attribution(self, mock_client):
        mock_client.is_enabled.return_value = True
        room = self._disabling_room()

        tasks.disable_room(str(room.uuid))

        self.assertEqual(_posted(), ["Chat room was deactivated"])

    @override_config(MATRIX_HISTORY_EXPORT_ENABLED=False)
    def test_deactivation_message_includes_reason(self, mock_client):
        mock_client.is_enabled.return_value = True
        room = self._disabling_room()

        tasks.disable_room(str(room.uuid), reason="project termination")

        self.assertEqual(
            _posted(), ["Chat room was deactivated due to project termination"]
        )

    @override_config(MATRIX_HISTORY_EXPORT_ENABLED=True)
    def test_no_export_when_discarding_history(self, mock_client):
        # The caller asked to drop history, so the on-deletion export must be
        # skipped entirely rather than created and then deleted.
        mock_client.is_enabled.return_value = True
        room = self._disabling_room()

        tasks.disable_room(str(room.uuid), delete_history=True)

        self.assertFalse(room.exports.exists())


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SendRoomNotificationTaskTest(TestCase):
    def test_sends_message_to_active_room(self, mock_client):
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        tasks.send_room_notification(str(room.uuid), "Hello from Waldur")

        self.assertEqual(_posted(), ["Hello from Waldur"])

    def test_skips_when_disabled(self, mock_client):
        mock_client.is_enabled.return_value = False

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        tasks.send_room_notification(str(room.uuid), "Hello")
        mock_client.send_message.assert_not_called()

    def test_skips_inactive_room(self, mock_client):
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ARCHIVED,
            content_type=ct,
            object_id=project.id,
        )

        tasks.send_room_notification(str(room.uuid), "Hello")
        mock_client.send_message.assert_not_called()

    def test_handles_send_failure(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.send_message.side_effect = Exception("Send failed")

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!test:matrix.example.com",
            room_name="Test Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

        # Should not raise
        tasks.send_room_notification(str(room.uuid), "Hello")


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class StaffJoinRoomTaskTest(TestCase):
    def _make_room(self):
        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        return models.MatrixRoom.objects.create(
            room_id="!staff:matrix.example.com",
            room_name="Staff Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
            announced_at=timezone.now(),
        )

    def test_join_sets_moderator_badge_and_announces(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:matrix.example.com"

        room = self._make_room()
        user = structure_factories.UserFactory(
            username="staff", is_staff=True, full_name="Staff Member"
        )

        tasks.staff_join_room(str(room.uuid), str(user.uuid))

        mock_client.invite_user.assert_called_once_with(
            "!staff:matrix.example.com", "@staff:matrix.example.com"
        )
        mock_client.join_room_as_user.assert_called_once_with(
            "!staff:matrix.example.com", "@staff:matrix.example.com"
        )
        mock_client.set_power_level.assert_called_once_with(
            "!staff:matrix.example.com", "@staff:matrix.example.com", 50
        )
        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.power_level, 50)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)
        self.assertEqual(_posted(), ["Staff Member joined the room."])

    def test_join_left_invited_when_join_fails(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:matrix.example.com"
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")
        room = self._make_room()
        user = structure_factories.UserFactory(username="staff", is_staff=True)

        tasks.staff_join_room(str(room.uuid), str(user.uuid))

        member = models.MatrixRoomMember.objects.get(room=room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.INVITED)

    def test_join_welcomes_a_room_nobody_had_joined(self, mock_client):
        # A staff member opening a project's chat can be the first one in it.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:matrix.example.com"
        room = self._make_room()
        room.announced_at = None
        room.save(update_fields=["announced_at"])
        user = structure_factories.UserFactory(
            username="staff", is_staff=True, full_name="Staff Member"
        )

        tasks.staff_join_room(str(room.uuid), str(user.uuid))

        self.assertEqual(_posted(), [_welcome(), "Staff Member joined the room."])

    def test_join_welcomes_only_once_the_team_is_in(self, mock_client):
        # The room's first sync may still be joining the team when a staff
        # member opens it; anyone joined after the welcome sees it as history.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0
        room = self._make_room()
        room.announced_at = None
        room.save(update_fields=["announced_at"])
        room.scope.add_user(
            structure_factories.UserFactory(username="bob"), ProjectRole.MEMBER
        )
        staff = structure_factories.UserFactory(username="staff", is_staff=True)
        witness = _WelcomeWitness(room)

        with mock.patch.object(tasks, "post_as_bot", side_effect=witness):
            tasks.staff_join_room(str(room.uuid), str(staff.uuid))

        self.assertEqual(witness.joined, {"bob", "staff"})

    def test_failed_join_leaves_the_room_unwelcomed(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@staff:matrix.example.com"
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")
        room = self._make_room()
        room.announced_at = None
        room.save(update_fields=["announced_at"])
        user = structure_factories.UserFactory(username="staff", is_staff=True)

        tasks.staff_join_room(str(room.uuid), str(user.uuid))

        self.assertFalse(any(_is_welcome(body) for body in _posted()))
        room.refresh_from_db()
        self.assertIsNone(room.announced_at)

    def test_join_skips_inactive_room(self, mock_client):
        mock_client.is_enabled.return_value = True
        room = self._make_room()
        room.state = models.RoomStates.ARCHIVED
        room.save(update_fields=["state"])
        user = structure_factories.UserFactory(is_staff=True)

        tasks.staff_join_room(str(room.uuid), str(user.uuid))

        mock_client.invite_user.assert_not_called()


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class StaffLeaveRoomTaskTest(TestCase):
    def test_leave_announces_then_leaves_and_marks_left(self, mock_client):
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!staff:matrix.example.com",
            room_name="Staff Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        user = structure_factories.UserFactory(
            username="staff", is_staff=True, full_name="Staff Member"
        )
        member = models.MatrixRoomMember.objects.create(
            room=room,
            user=user,
            matrix_user_id="@staff:matrix.example.com",
            power_level=50,
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.staff_leave_room(str(room.uuid), str(user.uuid))

        self.assertEqual(_posted(), ["Staff Member left the room."])
        mock_client.leave_room_as_user.assert_called_once_with(
            "!staff:matrix.example.com", "@staff:matrix.example.com"
        )
        member.refresh_from_db()
        self.assertEqual(member.membership_state, models.MembershipStates.LEFT)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncProjectMembersJoinTest(TestCase):
    def test_member_left_invited_when_join_fails(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0
        mock_client.join_room_as_user.side_effect = RuntimeError("join refused")
        fixture = fixtures.MatrixChatFixture()
        admin = fixture.admin
        room = fixture.matrix_room

        tasks.sync_project_members_to_room(str(room.uuid))

        member = models.MatrixRoomMember.objects.get(room=room, user=admin)
        self.assertEqual(member.membership_state, models.MembershipStates.INVITED)

    def test_project_member_is_joined_through_appservice(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.return_value = "@admin:matrix.example.com"
        mock_client.get_power_level_for_scope.return_value = 0
        fixture = fixtures.MatrixChatFixture()
        admin = fixture.admin
        room = fixture.matrix_room

        tasks.sync_project_members_to_room(str(room.uuid))

        mock_client.join_room_as_user.assert_any_call(
            room.room_id, "@admin:matrix.example.com"
        )
        member = models.MatrixRoomMember.objects.get(room=room, user=admin)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class ProjectChatWelcomeTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    def _enable(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0

    def _sync(self, mock_client):
        self._enable(mock_client)
        tasks.sync_project_members_to_room(str(self.room.uuid))

    def _welcomes(self):
        return models.MatrixOutboxMessage.objects.filter(room=self.room)

    def test_first_sync_posts_one_welcome(self, mock_client):
        self._sync(mock_client)

        welcome = self._welcomes().get()
        self.assertEqual(
            welcome.body,
            _welcome(self.fixture.owner.full_name),
        )
        # Homeport toasts a welcome by this marker; the room's bot is the only
        # sender it trusts it from.
        self.assertEqual(
            welcome.extra_content, {"m.mentions": {}, "com.waldur.welcome": True}
        )
        self.room.refresh_from_db()
        self.assertIsNotNone(self.room.announced_at)

    def test_second_sync_does_not_post_again(self, mock_client):
        self._sync(mock_client)
        self._sync(mock_client)

        self.assertEqual(self._welcomes().count(), 1)

    def test_does_not_welcome_a_room_that_was_already_announced(self, mock_client):
        self.room.announced_at = timezone.now()
        self.room.save(update_fields=["announced_at"])

        self._sync(mock_client)

        self.assertFalse(self._welcomes().exists())

    def test_welcome_without_creator(self, mock_client):
        self.room.created_by = None
        self.room.save(update_fields=["created_by"])

        self._sync(mock_client)

        self.assertEqual(self._welcomes().get().body, _welcome())

    def test_inactive_room_gets_no_welcome(self, mock_client):
        self.room.state = models.RoomStates.CREATING
        self.room.save(update_fields=["state"])

        self._sync(mock_client)

        self.assertFalse(self._welcomes().exists())
        self.room.refresh_from_db()
        self.assertIsNone(self.room.announced_at)

    def test_failed_welcome_insert_leaves_room_unannounced(self, mock_client):
        with mock.patch(
            "waldur_mastermind.matrix_chat.bot_state.enqueue",
            side_effect=RuntimeError("outbox unavailable"),
        ):
            self._sync(mock_client)

        self.room.refresh_from_db()
        self.assertIsNone(self.room.announced_at)

        self._sync(mock_client)

        self.assertEqual(self._welcomes().count(), 1)

    def test_no_welcome_when_first_sync_joins_nobody(self, mock_client):
        self._enable(mock_client)
        mock_client.ensure_user_exists.side_effect = RuntimeError("homeserver down")
        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertFalse(self._welcomes().exists())
        self.room.refresh_from_db()
        self.assertIsNone(self.room.announced_at)

        self._sync(mock_client)

        self.assertEqual(self._welcomes().count(), 1)

    def test_concurrent_first_sync_does_not_welcome_again(self, mock_client):
        # The other first sync claims the welcome after this one has loaded
        # the room, while it is still joining members.
        def other_sync_claims_welcome(room_id, matrix_user_id):
            models.MatrixRoom.objects.filter(pk=self.room.pk).update(
                announced_at=timezone.now()
            )

        self._enable(mock_client)
        mock_client.join_room_as_user.side_effect = other_sync_claims_welcome
        tasks.sync_project_members_to_room(str(self.room.uuid))

        # Someone joined, so only the claim can have held the welcome back.
        self.assertTrue(
            models.MatrixRoomMember.objects.filter(
                room=self.room, membership_state=models.MembershipStates.JOINED
            ).exists()
        )
        self.assertFalse(self._welcomes().exists())


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncKeepsMembersGrantedMidSyncTest(TestCase):
    def test_does_not_kick_a_member_granted_a_role_during_the_sync(self, mock_client):
        # The sync reads the roles before its loop. A role granted meanwhile
        # comes with its own invite, which can join the user while the loop runs.
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0
        project = structure_factories.ProjectFactory()
        room = models.MatrixRoom.objects.create(
            room_id="!late:matrix.example.com",
            room_name="Late Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
            announced_at=timezone.now(),
        )
        project.add_user(
            structure_factories.UserFactory(username="alice"), ProjectRole.MEMBER
        )
        bob = structure_factories.UserFactory(username="bob")

        def bob_granted_and_joined_meanwhile(room_id, matrix_user_id):
            if matrix_user_id.startswith("@alice"):
                project.add_user(bob, ProjectRole.MEMBER)
                models.MatrixRoomMember.objects.create(
                    room=room,
                    user=bob,
                    matrix_user_id="@bob:matrix.example.com",
                    membership_state=models.MembershipStates.JOINED,
                )

        mock_client.join_room_as_user.side_effect = bob_granted_and_joined_meanwhile

        tasks.sync_project_members_to_room(str(room.uuid))

        mock_client.kick_user.assert_not_called()
        self.assertEqual(
            models.MatrixRoomMember.objects.get(room=room, user=bob).membership_state,
            models.MembershipStates.JOINED,
        )


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncDoesNotKickStaffTest(TestCase):
    def test_staff_member_survives_sync(self, mock_client):
        # A staff member self-joined the room but has no project/customer role,
        # so the stale-member sweep would otherwise kick them.
        mock_client.is_enabled.return_value = True

        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!sync:matrix.example.com",
            room_name="Sync Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        staff = structure_factories.UserFactory(is_staff=True)
        models.MatrixRoomMember.objects.create(
            room=room,
            user=staff,
            matrix_user_id="@staff:matrix.example.com",
            power_level=50,
            membership_state=models.MembershipStates.JOINED,
            manually_joined=True,
        )

        tasks.sync_project_members_to_room(str(room.uuid))

        mock_client.kick_user.assert_not_called()


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncPowerLevelTest(TestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.room = models.MatrixRoom.objects.create(
            room_id="!sync:matrix.example.com",
            room_name="Sync Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(self.project),
            object_id=self.project.id,
        )

    def _enable(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0

    def test_lowers_a_power_level_the_roles_no_longer_give(self, mock_client):
        self._enable(mock_client)
        user = structure_factories.UserFactory(username="alice")
        self.project.add_user(user, ProjectRole.MEMBER)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.set_power_level.assert_called_once_with(
            self.room.room_id, "@alice:matrix.example.com", 0
        )

    def test_keeps_staff_who_joined_with_the_button_at_their_level(self, mock_client):
        # Staff hold the level by joining, not by a role, so a role they
        # also have must not take it away.
        self._enable(mock_client)
        staff = structure_factories.UserFactory(username="staff", is_staff=True)
        self.project.add_user(staff, ProjectRole.MEMBER)
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=staff,
            matrix_user_id="@staff:matrix.example.com",
            power_level=tasks.STAFF_POWER_LEVEL,
            membership_state=models.MembershipStates.JOINED,
            manually_joined=True,
        )

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.set_power_level.assert_called_once_with(
            self.room.room_id, "@staff:matrix.example.com", tasks.STAFF_POWER_LEVEL
        )
        member = models.MatrixRoomMember.objects.get(room=self.room, user=staff)
        self.assertEqual(member.power_level, tasks.STAFF_POWER_LEVEL)

    def test_former_staff_fall_back_to_the_level_of_their_roles(self, mock_client):
        self._enable(mock_client)
        user = structure_factories.UserFactory(username="former")
        self.project.add_user(user, ProjectRole.MEMBER)
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=user,
            matrix_user_id="@former:matrix.example.com",
            power_level=tasks.STAFF_POWER_LEVEL,
            membership_state=models.MembershipStates.JOINED,
            manually_joined=True,
        )

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.set_power_level.assert_called_once_with(
            self.room.room_id, "@former:matrix.example.com", 0
        )

    def test_records_the_member_when_the_power_level_cannot_be_set(self, mock_client):
        # Revocation and the stale-member kick find members by their rows.
        self._enable(mock_client)
        mock_client.set_power_level.side_effect = RuntimeError("homeserver down")
        user = structure_factories.UserFactory(username="alice")
        self.project.add_user(user, ProjectRole.MEMBER)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        member = models.MatrixRoomMember.objects.get(room=self.room, user=user)
        self.assertEqual(member.membership_state, models.MembershipStates.JOINED)


@mock.patch("waldur_mastermind.matrix_chat.tasks.sync_project_members_to_room")
@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncRoomsOfRoleTest(TestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.user = structure_factories.UserFactory()

    def _room(self, customer):
        project = structure_factories.ProjectFactory(customer=customer)
        return models.MatrixRoom.objects.create(
            room_id=f"!{project.uuid.hex}:matrix.example.com",
            room_name=project.name,
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )

    def _synced(self, room_sync):
        return [call.args[0] for call in room_sync.delay.call_args_list]

    def test_syncs_the_rooms_of_the_organizations_where_the_role_is_held(
        self, mock_client, room_sync
    ):
        mock_client.is_enabled.return_value = True
        rooms = [self._room(self.customer), self._room(self.customer)]
        self._room(structure_factories.CustomerFactory())
        self.customer.add_user(self.user, CustomerRole.SUPPORT)

        tasks.sync_rooms_of_role(CustomerRole.SUPPORT.id)

        self.assertCountEqual(
            self._synced(room_sync), [str(room.uuid) for room in rooms]
        )

    def test_a_project_role_syncs_only_the_rooms_of_its_projects(
        self, mock_client, room_sync
    ):
        mock_client.is_enabled.return_value = True
        room = self._room(self.customer)
        self._room(self.customer)
        room.project.add_user(self.user, ProjectRole.MANAGER)

        tasks.sync_rooms_of_role(ProjectRole.MANAGER.id)

        self.assertEqual(self._synced(room_sync), [str(room.uuid)])

    def test_leaves_out_holders_whose_role_has_ended(self, mock_client, room_sync):
        mock_client.is_enabled.return_value = True
        self._room(self.customer)
        self.customer.add_user(self.user, CustomerRole.SUPPORT)
        UserRole.objects.filter(user=self.user).update(is_active=False)

        tasks.sync_rooms_of_role(CustomerRole.SUPPORT.id)

        room_sync.delay.assert_not_called()

    def test_no_op_when_disabled(self, mock_client, room_sync):
        mock_client.is_enabled.return_value = False
        self._room(self.customer)
        self.customer.add_user(self.user, CustomerRole.SUPPORT)

        tasks.sync_rooms_of_role(CustomerRole.SUPPORT.id)

        room_sync.delay.assert_not_called()


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class SyncCustomerRoleHoldersTest(TestCase):
    # A customer role only reaches the project rooms if it may create the
    # customer's chat rooms; seeing the customer's projects is not enough.

    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.room = models.MatrixRoom.objects.create(
            room_id="!sync:matrix.example.com",
            room_name="Sync Room",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(self.project),
            object_id=self.project.id,
        )
        self.user = structure_factories.UserFactory()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_MATRIX_ROOM)

    def _enable(self, mock_client):
        mock_client.is_enabled.return_value = True
        mock_client.ensure_user_exists.side_effect = lambda user: (
            f"@{user.username}:matrix.example.com"
        )
        mock_client.get_power_level_for_scope.return_value = 0

    def test_syncs_a_role_that_can_create_rooms(self, mock_client):
        self._enable(mock_client)
        self.project.customer.add_user(self.user, CustomerRole.OWNER)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        self.assertTrue(
            models.MatrixRoomMember.objects.filter(
                room=self.room, user=self.user
            ).exists()
        )

    def test_leaves_out_a_role_that_cannot_create_rooms(self, mock_client):
        self._enable(mock_client)
        CustomerRole.READER.add_permission(PermissionEnum.LIST_PROJECTS)
        self.project.customer.add_user(self.user, CustomerRole.READER)

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.invite_user.assert_not_called()
        self.assertFalse(
            models.MatrixRoomMember.objects.filter(
                room=self.room, user=self.user
            ).exists()
        )

    def test_kicks_a_member_whose_customer_role_cannot_create_rooms(self, mock_client):
        self._enable(mock_client)
        self.project.customer.add_user(self.user, CustomerRole.READER)
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=f"@{self.user.username}:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.kick_user.assert_called_once_with(
            self.room.room_id,
            f"@{self.user.username}:matrix.example.com",
            reason="Role removed in Waldur",
        )

    def test_keeps_a_reader_who_also_holds_a_project_role(self, mock_client):
        self._enable(mock_client)
        self.project.customer.add_user(self.user, CustomerRole.READER)
        self.project.add_user(self.user, ProjectRole.MEMBER)
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.user,
            matrix_user_id=f"@{self.user.username}:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )

        tasks.sync_project_members_to_room(str(self.room.uuid))

        mock_client.kick_user.assert_not_called()
        mock_client.invite_user.assert_called_once_with(
            self.room.room_id, f"@{self.user.username}:matrix.example.com"
        )


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class BotCommandSenderAuthTest(TestCase):
    """!status/!orders/!members surface project-scoped data; dispatch must be
    gated on the sender mapping to a Waldur user with an active project role."""

    def _build_room_and_event(self, *, sender_id, body="!status"):
        project = structure_factories.ProjectFactory()
        ct = ContentType.objects.get_for_model(project)
        room = models.MatrixRoom.objects.create(
            room_id="!room:matrix.example.com",
            room_name="Room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )
        event = {
            "type": "m.room.message",
            "content": {"msgtype": "m.text", "body": body},
            "sender": sender_id,
            "room_id": room.room_id,
            "event_id": "$evt1:matrix.example.com",
        }
        return project, room, event

    def _answer(self, room, event):
        tasks.answer_command(
            room.room_id,
            event["sender"],
            event["event_id"],
            event["content"]["body"],
        )
        return models.MatrixOutboxMessage.objects.get(room=room)

    def test_command_from_authorized_user_is_answered(self, mock_client):
        mock_client.is_enabled.return_value = True

        project, room, event = self._build_room_and_event(
            sender_id="@member:matrix.example.com"
        )
        user = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=user,
            matrix_user_id="@member:matrix.example.com",
        )
        project.add_user(user, ProjectRole.MANAGER)

        reply = self._answer(room, event)

        self.assertEqual(reply.reply_to, event["event_id"])
        self.assertIn("status", reply.body)
        self.assertNotEqual(reply.body, commands.NO_ACCESS)

    def test_command_from_unknown_sender_is_denied(self, mock_client):
        mock_client.is_enabled.return_value = True
        _, room, event = self._build_room_and_event(
            sender_id="@stranger:other.example.com"
        )

        # Friendly reply rather than silence — the sender should know why.
        self.assertEqual(self._answer(room, event).body, commands.NO_ACCESS)

    def test_command_from_customer_reader_is_denied(self, mock_client):
        # Readers are left out of the customer's project rooms, so they get
        # none of the project data the commands show either.
        mock_client.is_enabled.return_value = True
        project, room, event = self._build_room_and_event(
            sender_id="@reader:matrix.example.com"
        )
        user = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=user, matrix_user_id="@reader:matrix.example.com"
        )
        project.customer.add_user(user, CustomerRole.READER)

        self.assertEqual(self._answer(room, event).body, commands.NO_ACCESS)


class CleanupAppserviceTransactionsTest(TestCase):
    def test_prunes_old_rows_only(self):
        from datetime import timedelta

        from django.utils import timezone

        recent = models.MatrixAppserviceTransaction.objects.create(
            txn_id="recent",
            event_count=1,
        )
        old = models.MatrixAppserviceTransaction.objects.create(
            txn_id="old",
            event_count=1,
        )
        # auto_now_add means processed_at is already 'now' — backdate the old
        # row via direct queryset update so the cleanup filter matches it.
        cutoff_aged = timezone.now() - timedelta(days=60)
        models.MatrixAppserviceTransaction.objects.filter(pk=old.pk).update(
            processed_at=cutoff_aged
        )

        result = tasks.cleanup_old_appservice_transactions()

        self.assertEqual(result["deleted_count"], 1)
        self.assertTrue(
            models.MatrixAppserviceTransaction.objects.filter(pk=recent.pk).exists()
        )
        self.assertFalse(
            models.MatrixAppserviceTransaction.objects.filter(pk=old.pk).exists()
        )


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class PruneWebDevicesTaskTest(TestCase):
    def test_logs_out_stale_web_devices(self, mock_client):
        mock_client.is_homeserver_configured.return_value = True
        mock_client.list_web_devices.return_value = [{"device_id": "WALDUR_WEB_A"}]
        mock_client.stale_web_devices.return_value = ["WALDUR_WEB_A", "WALDUR_WEB_B"]

        tasks.prune_web_devices("@alice:matrix.example.com", "WALDUR_WEB_NEW")

        self.assertEqual(
            mock_client.stale_web_devices.call_args.kwargs["keep_device_id"],
            "WALDUR_WEB_NEW",
        )

        mock_client.logout_device.assert_has_calls(
            [
                mock.call("@alice:matrix.example.com", "WALDUR_WEB_A"),
                mock.call("@alice:matrix.example.com", "WALDUR_WEB_B"),
            ]
        )

    def test_one_failed_logout_does_not_stop_the_rest(self, mock_client):
        mock_client.is_homeserver_configured.return_value = True
        mock_client.stale_web_devices.return_value = ["WALDUR_WEB_A", "WALDUR_WEB_B"]
        mock_client.logout_device.side_effect = [RuntimeError("boom"), None]

        tasks.prune_web_devices("@alice:matrix.example.com")

        self.assertEqual(mock_client.logout_device.call_count, 2)

    def test_runs_while_chat_is_switched_off(self, mock_client):
        mock_client.is_enabled.return_value = False
        mock_client.is_homeserver_configured.return_value = True
        mock_client.stale_web_devices.return_value = ["WALDUR_WEB_A"]

        tasks.prune_web_devices("@alice:matrix.example.com")

        mock_client.logout_device.assert_called_once_with(
            "@alice:matrix.example.com", "WALDUR_WEB_A"
        )

    def test_skips_without_a_homeserver(self, mock_client):
        mock_client.is_homeserver_configured.return_value = False

        tasks.prune_web_devices("@alice:matrix.example.com")

        mock_client.list_web_devices.assert_not_called()


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class EndMatrixAccessTaskTest(TestCase):
    def test_signs_out_every_device_of_deactivated_user(self, mock_client):
        # Deactivation is the trigger, so the active manager would miss the user.
        mock_client.is_homeserver_configured.return_value = True
        user = structure_factories.UserFactory(is_active=False)
        models.MatrixUserProfile.objects.create(
            user=user, matrix_user_id="@gone:matrix.example.com", provisioned=True
        )

        tasks.end_matrix_access(user.uuid.hex)

        mock_client.logout_all_devices.assert_called_once_with(
            "@gone:matrix.example.com"
        )

    def test_user_never_provisioned_has_nothing_to_end(self, mock_client):
        mock_client.is_homeserver_configured.return_value = True
        user = structure_factories.UserFactory(is_active=False)

        tasks.end_matrix_access(user.uuid.hex)

        mock_client.logout_all_devices.assert_not_called()

    def test_runs_while_chat_is_switched_off(self, mock_client):
        mock_client.is_enabled.return_value = False
        mock_client.is_homeserver_configured.return_value = True
        user = structure_factories.UserFactory(is_active=False)
        models.MatrixUserProfile.objects.create(
            user=user, matrix_user_id="@gone:matrix.example.com", provisioned=True
        )

        tasks.end_matrix_access(user.uuid.hex)

        mock_client.logout_all_devices.assert_called_once_with(
            "@gone:matrix.example.com"
        )

    def test_skips_without_a_homeserver(self, mock_client):
        mock_client.is_homeserver_configured.return_value = False
        user = structure_factories.UserFactory(is_active=False)
        models.MatrixUserProfile.objects.create(
            user=user, matrix_user_id="@gone:matrix.example.com", provisioned=True
        )

        tasks.end_matrix_access(user.uuid.hex)

        mock_client.logout_all_devices.assert_not_called()

    def test_reactivated_user_keeps_sessions(self, mock_client):
        # The task retries for minutes; a user reactivated meanwhile may have
        # started new sessions that must survive.
        mock_client.is_homeserver_configured.return_value = True
        user = structure_factories.UserFactory(is_active=True)
        models.MatrixUserProfile.objects.create(
            user=user, matrix_user_id="@back:matrix.example.com", provisioned=True
        )

        tasks.end_matrix_access(user.uuid.hex)

        mock_client.logout_all_devices.assert_not_called()


class RevocationRetryTest(TestCase):
    def test_revocations_keep_retrying_through_a_homeserver_restart(self):
        # retry_backoff=True starts at 1 s, so three retries are spent within
        # seconds; revocations must outlast a homeserver restart.
        for task in (
            tasks.end_matrix_access,
            tasks.end_deleted_user_access,
            tasks.restore_matrix_access,
            tasks.kick_user_from_room,
            tasks.kick_member,
        ):
            self.assertGreaterEqual(task.retry_backoff, 30, task.name)
            self.assertGreaterEqual(task.max_retries, 5, task.name)


@mock.patch("waldur_mastermind.matrix_chat.tasks.matrix_client")
class EndDeletedUserAccessTaskTest(TestCase):
    def test_kicks_from_the_rooms_and_signs_out_every_device(self, mock_client):
        mock_client.is_homeserver_configured.return_value = True

        tasks.end_deleted_user_access("@gone:matrix.example.com", ["!a:x", "!b:x"])

        self.assertEqual(
            [c.args[:2] for c in mock_client.kick_user.call_args_list],
            [
                ("!a:x", "@gone:matrix.example.com"),
                ("!b:x", "@gone:matrix.example.com"),
            ],
        )
        mock_client.logout_all_devices.assert_called_once_with(
            "@gone:matrix.example.com"
        )

    def test_a_failed_kick_does_not_stop_the_sign_out(self, mock_client):
        mock_client.is_homeserver_configured.return_value = True
        mock_client.kick_user.side_effect = RuntimeError("not in room")

        tasks.end_deleted_user_access("@gone:matrix.example.com", ["!a:x"])

        mock_client.logout_all_devices.assert_called_once()

    def test_runs_while_chat_is_switched_off(self, mock_client):
        mock_client.is_enabled.return_value = False
        mock_client.is_homeserver_configured.return_value = True

        tasks.end_deleted_user_access("@gone:matrix.example.com")

        mock_client.logout_all_devices.assert_called_once_with(
            "@gone:matrix.example.com"
        )

    def test_skips_without_a_homeserver(self, mock_client):
        mock_client.is_homeserver_configured.return_value = False

        tasks.end_deleted_user_access("@gone:matrix.example.com")

        mock_client.logout_all_devices.assert_not_called()
