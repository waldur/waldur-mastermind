import uuid
from unittest import mock

from ddt import data, ddt
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from rest_framework import status, test
from rest_framework.authtoken.models import Token

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import Role
from waldur_core.permissions.tests.test_pat_list_filtering import (
    _auth_header,
    _create_pat,
)
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import bot_state, models
from waldur_mastermind.matrix_chat.tests import fixtures

# is_enabled() requires all three; the write guard rejects mutations otherwise.
MATRIX_ENABLED_CONFIG = dict(
    MATRIX_ENABLED=True,
    MATRIX_HOMESERVER_URL="https://matrix.example.com",
    MATRIX_APPSERVICE_AS_TOKEN="as-token",
)


class MatrixRoomListTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.url = "/api/matrix/rooms/"

    def test_owner_can_list_rooms(self):
        self.fixture.matrix_room  # ensure room exists
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_anonymous_cannot_list_rooms(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_customer_reader_does_not_list_project_rooms(self):
        # Member sync leaves readers out of the customer's project rooms, so
        # listing them would offer rooms the reader cannot open.
        self.fixture.matrix_room
        reader = structure_factories.UserFactory()
        self.fixture.customer.add_user(reader, CustomerRole.READER)

        self.client.force_authenticate(reader)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(list(response.data), [])

    def test_customer_owner_lists_project_rooms(self):
        room = self.fixture.matrix_room
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        self.assertEqual([r["room_id"] for r in response.data], [room.room_id])

    def test_member_summary_includes_matrix_user_id(self):
        member = self.fixture.matrix_room_member
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        members = response.data[0]["members"]
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["matrix_user_id"], member.matrix_user_id)
        self.assertEqual(members[0]["user_full_name"], member.user.full_name)


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomCreateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.url = "/api/matrix/rooms/"

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_staff_can_create_room(self, mock_tasks):
        # Use a fresh project without a room
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            self.url,
            {"project": project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["room_name"], project.name)
        mock_tasks.create_room.delay.assert_called_once()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_owner_can_create_room(self, mock_tasks):
        # Owners hold MATRIX_ROOM.CREATE by default.
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.url,
            {"project": project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        room = models.MatrixRoom.objects.get(uuid=response.data["uuid"])
        self.assertEqual(room.created_by, self.fixture.owner)
        mock_tasks.create_room.delay.assert_called_once()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_owner_cannot_create_room_for_other_customer(self, mock_tasks):
        other_project = structure_factories.ProjectFactory()

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.url,
            {"project": other_project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_manager_cannot_create_room(self, mock_tasks):
        # Managers lack MATRIX_ROOM.CREATE by default.
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            self.url,
            {"project": self.fixture.project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_cannot_create_duplicate_room(self, mock_tasks):
        self.fixture.matrix_room  # ensure room exists
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            self.url,
            {"project": self.fixture.project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_duplicate_that_slips_past_validation_is_rejected(self, mock_tasks):
        # A concurrent create can land its row after validate_project ran;
        # the unique constraint then decides, and the loser gets a 400.
        self.fixture.matrix_room  # ensure room exists
        self.client.force_authenticate(self.fixture.owner)
        with mock.patch(
            "waldur_mastermind.matrix_chat.serializers."
            "MatrixRoomCreateSerializer.validate_project",
            side_effect=lambda project: project,
        ):
            response = self.client.post(
                self.url,
                {"project": self.fixture.project.uuid.hex},
            )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_owner_cannot_create_room_for_removed_project(self, mock_tasks):
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)
        project.delete()

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, {"project": project.uuid.hex})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            models.MatrixRoom.objects.filter(object_id=project.id).exists()
        )
        mock_tasks.create_room.delay.assert_not_called()

    def test_non_owner_cannot_create_room(self):
        user = structure_factories.UserFactory()
        self.client.force_authenticate(user)
        response = self.client.post(
            self.url,
            {"project": self.fixture.project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_foreign_project_with_room_looks_like_an_unknown_uuid(self, mock_tasks):
        # The endpoint must not reveal which projects exist or have a room.
        self.fixture.matrix_room
        outsider = structure_factories.UserFactory()
        self.client.force_authenticate(outsider)

        with_room = self.client.post(
            self.url, {"project": self.fixture.project.uuid.hex}
        )
        unknown = self.client.post(self.url, {"project": uuid.uuid4().hex})

        self.assertEqual(with_room.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(with_room.status_code, unknown.status_code)
        # The messages differ only by the UUID echoed back; the code is the
        # same "does_not_exist" for both.
        self.assertEqual(
            with_room.data["project"][0].code, unknown.data["project"][0].code
        )

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_owner_without_the_permission_cannot_create_room(self, mock_tasks):
        # The permission decides, not the owner role itself.
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_MATRIX_ROOM)
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(self.url, {"project": project.uuid.hex})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_manager_can_create_room_once_granted(self, mock_tasks):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_MATRIX_ROOM)
        self.client.force_authenticate(self.fixture.manager)

        response = self.client.post(
            self.url, {"project": self.fixture.project.uuid.hex}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_config(PAT_ENABLED=True)
    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_support_token_without_support_scope_cannot_create_room(self, mock_tasks):
        # A support user's token only carries support powers when it is
        # scoped for them, as everywhere else support bypasses a check.
        support = structure_factories.UserFactory(
            is_support=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=support)
        pat = _create_pat(
            support, scopes=[PermissionEnum.LIST_PROJECTS.value], bindings=[]
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

        response = self.client.post(
            self.url, {"project": self.fixture.project.uuid.hex}
        )

        # It reads as not support (#987), so it does not even see the project.
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project", response.data)
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_support_can_create_room(self, mock_tasks):
        # has_permission lets staff through but not global support.
        support = structure_factories.UserFactory(is_support=True)
        self.client.force_authenticate(support)

        response = self.client.post(
            self.url, {"project": self.fixture.project.uuid.hex}
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomActionsTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_owner_can_sync_members(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/sync_members/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_tasks.sync_project_members_to_room.delay.assert_called_once()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_owner_can_export_history(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/export_history/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_tasks.export_room_history.delay.assert_called_once()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_an_unfinished_export_is_returned_not_queued_again(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/export_history/"
        self.client.force_authenticate(self.fixture.owner)
        first = self.client.post(url)
        second = self.client.post(url)
        self.assertEqual(first.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data["uuid"], second.data["uuid"])
        self.assertEqual(self.room.exports.count(), 1)
        mock_tasks.export_room_history.delay.assert_called_once()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_manual_exports_are_limited_per_day(self, mock_tasks):
        for _ in range(bot_state.MANUAL_EXPORTS_PER_DAY):
            models.MatrixHistoryExport.objects.create(
                room=self.room,
                export_type=models.ExportTypes.MANUAL,
                state=models.ExportStates.COMPLETED,
            )
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/export_history/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_429_TOO_MANY_REQUESTS)
        mock_tasks.export_room_history.delay.assert_not_called()

    # Creation is queued by room_provisioning.restart_creation.
    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_retry_creating_room(self, mock_tasks, mock_provisioning_tasks):
        self.room.state = models.RoomStates.CREATING
        self.room.save(update_fields=["state"])

        url = f"/api/matrix/rooms/{self.room.uuid.hex}/retry/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_provisioning_tasks.create_room.delay.assert_called_once_with(
            self.room.uuid.hex
        )
        mock_tasks.disable_room.delay.assert_not_called()

    # Creation is queued by room_provisioning.restart_creation.
    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_retry_erred_room(self, mock_tasks, mock_provisioning_tasks):
        self.room.state = models.RoomStates.ERROR
        self.room.error_message = "boom"
        self.room.save(update_fields=["state", "error_message"])

        url = f"/api/matrix/rooms/{self.room.uuid.hex}/retry/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.room.refresh_from_db()
        # ERROR rooms transition back to CREATING and clear the error message
        # before the create task is re-dispatched.
        self.assertEqual(self.room.state, models.RoomStates.CREATING)
        self.assertEqual(self.room.error_message, "")
        mock_provisioning_tasks.create_room.delay.assert_called_once_with(
            self.room.uuid.hex
        )
        mock_tasks.disable_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_retry_disabling_room(self, mock_tasks):
        self.room.state = models.RoomStates.DISABLING
        self.room.save(update_fields=["state"])

        url = f"/api/matrix/rooms/{self.room.uuid.hex}/retry/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        # The original delete_history choice is not persisted on the row, so
        # retry defaults to False (non-destructive).
        mock_tasks.disable_room.delay.assert_called_once_with(
            self.room.uuid.hex,
            delete_history=False,
        )
        mock_tasks.create_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_cannot_retry_active_room(self, mock_tasks):
        # ACTIVE is a stable state — nothing to retry.
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/retry/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        mock_tasks.create_room.delay.assert_not_called()
        mock_tasks.disable_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_cannot_retry_archived_room(self, mock_tasks):
        # ARCHIVED is terminal — re-enable goes through the reactivate action.
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])

        url = f"/api/matrix/rooms/{self.room.uuid.hex}/retry/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        mock_tasks.create_room.delay.assert_not_called()
        mock_tasks.disable_room.delay.assert_not_called()

    def _with_closing_export(self, state):
        export = models.MatrixHistoryExport.objects.create(
            room=self.room,
            export_type=models.ExportTypes.ON_DELETION,
            state=models.ExportStates.COMPLETED,
        )
        models.MatrixRoom.objects.filter(pk=self.room.pk).update(
            state=state, closing_export=export
        )

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_retrying_an_erred_room_drops_its_disable_export(self, mock_tasks):
        self._with_closing_export(models.RoomStates.ERROR)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(f"/api/matrix/rooms/{self.room.uuid.hex}/retry/")
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.room.refresh_from_db()
        self.assertEqual(self.room.state, models.RoomStates.CREATING)
        self.assertIsNone(self.room.closing_export)

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_reactivating_a_room_drops_its_disable_export(self, mock_tasks):
        self._with_closing_export(models.RoomStates.ARCHIVED)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            f"/api/matrix/rooms/{self.room.uuid.hex}/reactivate/"
        )
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.room.refresh_from_db()
        self.assertEqual(self.room.state, models.RoomStates.ACTIVE)
        self.assertIsNone(self.room.closing_export)

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_reactivate_room(self, mock_tasks):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])

        url = f"/api/matrix/rooms/{self.room.uuid.hex}/reactivate/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.room.refresh_from_db()
        self.assertEqual(self.room.state, models.RoomStates.ACTIVE)
        mock_tasks.sync_project_members_to_room.delay.assert_called_once_with(
            self.room.uuid.hex
        )
        # The bot announces the reactivation without naming the initiator: only
        # staff can reactivate, so attribution adds noise, not value.
        mock_tasks.send_room_notification.delay.assert_called_once_with(
            self.room.uuid.hex, "Chat room was reactivated"
        )


MANAGE_ACTIONS = ("sync_members", "export_history")
LIFECYCLE_ACTIONS = ("retry", "reactivate")


@ddt
@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomManagePermissionTest(test.APITestCase):
    """Whoever may create a room keeps its members in sync and exports its
    history, and so does support. Its lifecycle is staff's alone."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    def _post(self, action, room=None):
        url = f"/api/matrix/rooms/{(room or self.room).uuid.hex}/{action}/"
        with mock.patch("waldur_mastermind.matrix_chat.views.tasks"):
            return self.client.post(url).status_code

    def assertAllowed(self, user, action, room=None):
        self.client.force_authenticate(user)
        self.assertEqual(self._post(action, room), status.HTTP_202_ACCEPTED)

    def assertDenied(self, user, action):
        self.client.force_authenticate(user)
        self.assertEqual(self._post(action), status.HTTP_403_FORBIDDEN)

    @data(*MANAGE_ACTIONS)
    def test_owner_can_manage(self, action):
        self.assertAllowed(self.fixture.owner, action)

    @data(*MANAGE_ACTIONS)
    def test_staff_can_manage(self, action):
        self.assertAllowed(self.fixture.staff, action)

    @data(*MANAGE_ACTIONS)
    def test_support_can_manage(self, action):
        self.assertAllowed(self.fixture.global_support, action)

    @data(*MANAGE_ACTIONS)
    def test_room_member_cannot_manage(self, action):
        self.assertDenied(self.fixture.matrix_room_member.user, action)

    @data(*MANAGE_ACTIONS)
    def test_editing_the_project_is_not_enough(self, action):
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROJECT)

        self.assertDenied(self.fixture.manager, action)

    @data(*MANAGE_ACTIONS)
    def test_project_manager_granted_room_creation_can_manage(self, action):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_MATRIX_ROOM)

        self.assertAllowed(self.fixture.manager, action)

    @data(*MANAGE_ACTIONS)
    def test_owner_can_manage_a_customer_room(self, action):
        customer = self.fixture.customer
        room = models.MatrixRoom.objects.create(
            room_id="!customer:matrix.example.com",
            room_name=customer.name,
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(customer),
            object_id=customer.id,
        )

        self.assertAllowed(self.fixture.owner, action, room)

    @override_config(PAT_ENABLED=True)
    def test_support_token_without_support_scope_cannot_manage(self):
        support = structure_factories.UserFactory(
            is_support=True, can_use_personal_access_tokens=True
        )
        Token.objects.get_or_create(user=support)
        pat = _create_pat(
            support, scopes=[PermissionEnum.LIST_PROJECTS.value], bindings=[]
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

        # It reads as not support (#987), so the room is not found.
        self.assertEqual(self._post("export_history"), status.HTTP_404_NOT_FOUND)

    @data(*LIFECYCLE_ACTIONS)
    def test_owner_cannot_change_the_lifecycle(self, action):
        self.assertDenied(self.fixture.owner, action)

    @data(*LIFECYCLE_ACTIONS)
    def test_support_cannot_change_the_lifecycle(self, action):
        self.assertDenied(self.fixture.global_support, action)

    @data(*LIFECYCLE_ACTIONS)
    def test_staff_can_change_the_lifecycle(self, action):
        # An active room is refused with 409 and 400, past the permission check.
        self.client.force_authenticate(self.fixture.staff)
        self.assertIn(
            self._post(action),
            (status.HTTP_409_CONFLICT, status.HTTP_400_BAD_REQUEST),
        )


class MatrixHistoryExportListTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.url = "/api/matrix/exports/"

    def test_can_list_exports(self):
        self.fixture.history_export  # ensure export exists
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_anonymous_cannot_list_exports(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


class MatrixRoomMemberFilterTest(test.APITestCase):
    """?member=true narrows the room list to rooms the caller belongs to.

    The user-facing chat list passes the param; the staff admin view omits it
    and keeps seeing every room.
    """

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.url = "/api/matrix/rooms/"
        self.room = self.fixture.matrix_room

    def _create_other_room(self):
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)
        ct = ContentType.objects.get_for_model(project)
        return models.MatrixRoom.objects.create(
            room_id="!other:matrix.example.com",
            room_name="Other room",
            state=models.RoomStates.ACTIVE,
            content_type=ct,
            object_id=project.id,
        )

    def _add_member(self, user, membership_state):
        return models.MatrixRoomMember.objects.create(
            room=self.room,
            user=user,
            matrix_user_id=f"@{user.username}:matrix.example.com",
            membership_state=membership_state,
        )

    def test_member_filter_returns_only_rooms_the_user_belongs_to(self):
        self._create_other_room()
        self._add_member(self.fixture.staff, models.MembershipStates.JOINED)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url, {"member": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        room_ids = {r["room_id"] for r in response.data}
        self.assertEqual(room_ids, {self.room.room_id})

    def test_without_member_filter_staff_sees_all_rooms(self):
        other = self._create_other_room()

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        room_ids = {r["room_id"] for r in response.data}
        self.assertIn(self.room.room_id, room_ids)
        self.assertIn(other.room_id, room_ids)

    def test_member_filter_excludes_rooms_the_user_has_left(self):
        self._add_member(self.fixture.staff, models.MembershipStates.LEFT)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url, {"member": "true"})

        room_ids = {r["room_id"] for r in response.data}
        self.assertNotIn(self.room.room_id, room_ids)

    def test_member_filter_excludes_role_accessible_non_member_rooms(self):
        # The customer owner has role-based access to the room but is not a
        # member, so the member filter must exclude it.
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url, {"member": "true"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(list(response.data), [])


class EligibleProjectsTest(test.APITestCase):
    """GET /api/matrix/rooms/eligible_projects/ lists projects the caller
    can create a new MatrixRoom for: caller holds MATRIX_ROOM.CREATE (or is
    staff or support), and the project has no existing MatrixRoom row."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        # Materialize project up front — the lazy cached_property would otherwise
        # only fire on the assertion line, after the API call has run.
        self.project = self.fixture.project
        self.url = "/api/matrix/rooms/eligible_projects/"

    def _project_uuids(self, response):
        return {p["uuid"] for p in response.data}

    def test_anonymous_cannot_list_eligible_projects(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_owner_sees_project_without_room(self):
        # fixture.project has no room
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn(self.fixture.project.uuid.hex, self._project_uuids(response))

    def test_owner_does_not_see_project_with_existing_room(self):
        self.fixture.matrix_room  # active room on fixture.project
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.fixture.project.uuid.hex, self._project_uuids(response))

    def test_owner_does_not_see_project_with_archived_room(self):
        # Archived rooms still occupy the (content_type, object_id) unique
        # slot — creating a new room would fail, so the project is not eligible.
        room = self.fixture.matrix_room
        room.state = models.RoomStates.ARCHIVED
        room.save(update_fields=["state"])

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        self.assertNotIn(self.fixture.project.uuid.hex, self._project_uuids(response))

    def test_owner_does_not_see_projects_from_other_customers(self):
        other_customer = structure_factories.CustomerFactory()
        other_project = structure_factories.ProjectFactory(customer=other_customer)

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        self.assertNotIn(other_project.uuid.hex, self._project_uuids(response))

    def test_non_owner_sees_no_projects(self):
        # Project roles lack MATRIX_ROOM.CREATE by default, so
        # eligible_projects must return empty for them.
        self.client.force_authenticate(self.fixture.admin)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(list(response.data), [])

    @override_config(**MATRIX_ENABLED_CONFIG)
    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_list_and_create_agree_for_a_granted_manager(self, mock_tasks):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_MATRIX_ROOM)
        self.client.force_authenticate(self.fixture.manager)

        listed = self.client.get(self.url)
        created = self.client.post(
            "/api/matrix/rooms/", {"project": self.project.uuid.hex}
        )

        self.assertIn(self.project.uuid.hex, self._project_uuids(listed))
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)

    @override_config(**MATRIX_ENABLED_CONFIG)
    @mock.patch("waldur_mastermind.matrix_chat.room_provisioning.tasks")
    def test_owner_clone_without_the_permission_is_neither_listed_nor_allowed(
        self, mock_tasks
    ):
        # A clone copies its template's permissions once; one edited to drop
        # MATRIX_ROOM.CREATE must not be let in through its template's name.
        clone = Role.objects.create(
            name="CUSTOMER.acme.OWNER",
            content_type=ContentType.objects.get_for_model(Customer),
            template=CustomerRole.OWNER,
        )
        user = structure_factories.UserFactory()
        self.fixture.customer.add_user(user, clone)
        self.client.force_authenticate(user)

        listed = self.client.get(self.url)
        created = self.client.post(
            "/api/matrix/rooms/", {"project": self.project.uuid.hex}
        )

        self.assertNotIn(self.project.uuid.hex, self._project_uuids(listed))
        self.assertEqual(created.status_code, status.HTTP_400_BAD_REQUEST)

    def test_staff_sees_eligible_projects_across_customers(self):
        other_customer = structure_factories.CustomerFactory()
        other_project = structure_factories.ProjectFactory(customer=other_customer)

        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(self.url)

        uuids = self._project_uuids(response)
        self.assertIn(self.fixture.project.uuid.hex, uuids)
        self.assertIn(other_project.uuid.hex, uuids)

    def test_customer_uuid_filter_narrows_results(self):
        # A second customer the same owner is also OWNER of.
        from waldur_core.permissions.fixtures import CustomerRole

        other_customer = structure_factories.CustomerFactory()
        other_customer.add_user(self.fixture.owner, CustomerRole.OWNER)
        other_project = structure_factories.ProjectFactory(customer=other_customer)

        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            self.url, {"customer_uuid": self.fixture.customer.uuid.hex}
        )

        uuids = self._project_uuids(response)
        self.assertIn(self.fixture.project.uuid.hex, uuids)
        self.assertNotIn(other_project.uuid.hex, uuids)

    def test_response_includes_customer_metadata(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self.url)

        entry = next(
            p for p in response.data if p["uuid"] == self.fixture.project.uuid.hex
        )
        self.assertEqual(entry["name"], self.fixture.project.name)
        self.assertEqual(entry["customer_uuid"], self.fixture.customer.uuid.hex)
        self.assertEqual(entry["customer_name"], self.fixture.customer.name)

    def test_results_are_paginated_in_name_order(self):
        customer = structure_factories.CustomerFactory()
        for name in ("Gamma", "Alpha", "Beta"):
            structure_factories.ProjectFactory(customer=customer, name=name)

        self.client.force_authenticate(self.fixture.staff)
        params = {"customer_uuid": customer.uuid.hex, "page_size": 2}
        first = self.client.get(self.url, params)
        second = self.client.get(self.url, {**params, "page": 2})

        self.assertEqual([p["name"] for p in first.data], ["Alpha", "Beta"])
        self.assertEqual([p["name"] for p in second.data], ["Gamma"])
        self.assertEqual(first["X-Result-Count"], "3")

    def test_name_filter_narrows_results(self):
        match = structure_factories.ProjectFactory(name="Climate modelling")
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url, {"name": "climate"})

        self.assertEqual(self._project_uuids(response), {match.uuid.hex})


class EligibleCustomersTest(test.APITestCase):
    """GET /api/matrix/rooms/eligible_customers/ lists the organizations with
    at least one project that eligible_projects would offer the caller."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.project = self.fixture.project
        self.url = "/api/matrix/rooms/eligible_customers/"

    def _customer_uuids(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [c["uuid"] for c in response.data]

    def test_anonymous_cannot_list_eligible_customers(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_organization_with_several_eligible_projects_is_listed_once(self):
        structure_factories.ProjectFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.json(),
            [
                {
                    "uuid": self.fixture.customer.uuid.hex,
                    "name": self.fixture.customer.name,
                }
            ],
        )

    def test_organization_without_projects_is_not_listed(self):
        empty = structure_factories.CustomerFactory()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url)

        self.assertNotIn(empty.uuid.hex, self._customer_uuids(response))

    def test_organization_whose_projects_all_have_rooms_is_not_listed(self):
        self.fixture.matrix_room
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url)

        self.assertEqual(self._customer_uuids(response), [])

    def test_organization_whose_only_project_is_deleted_is_not_listed(self):
        self.project.delete()
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url)

        self.assertEqual(self._customer_uuids(response), [])

    def test_owner_sees_only_own_organization(self):
        structure_factories.ProjectFactory()
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.get(self.url)

        self.assertEqual(
            self._customer_uuids(response), [self.fixture.customer.uuid.hex]
        )

    def test_project_member_without_the_permission_sees_none(self):
        self.client.force_authenticate(self.fixture.admin)

        response = self.client.get(self.url)

        self.assertEqual(self._customer_uuids(response), [])

    def test_results_are_paginated_in_name_order(self):
        for name in ("Uni Gamma", "Uni Alpha", "Uni Beta"):
            structure_factories.ProjectFactory(
                customer=structure_factories.CustomerFactory(name=name)
            )
        self.client.force_authenticate(self.fixture.staff)

        params = {"name": "uni ", "page_size": 2}
        first = self.client.get(self.url, params)
        second = self.client.get(self.url, {**params, "page": 2})

        self.assertEqual([c["name"] for c in first.data], ["Uni Alpha", "Uni Beta"])
        self.assertEqual([c["name"] for c in second.data], ["Uni Gamma"])
        self.assertEqual(first["X-Result-Count"], "3")


class CurrentUserMembershipStateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    def test_reflects_joined_membership(self):
        models.MatrixRoomMember.objects.create(
            room=self.room,
            user=self.fixture.staff,
            matrix_user_id="@staff:matrix.example.com",
            membership_state=models.MembershipStates.JOINED,
        )
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(f"/api/matrix/rooms/{self.room.uuid.hex}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["current_user_membership_state"], "joined")

    def test_null_for_non_member(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(f"/api/matrix/rooms/{self.room.uuid.hex}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["current_user_membership_state"])


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomJoinLeaveTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_join(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/join/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_tasks.staff_join_room.delay.assert_called_once_with(
            self.room.uuid.hex, self.fixture.staff.uuid.hex
        )

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_owner_cannot_join(self, mock_tasks):
        # The customer owner has role-based access to the room but is not staff.
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/join/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_tasks.staff_join_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_cannot_join_inactive_room(self, mock_tasks):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/join/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        mock_tasks.staff_join_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_leave(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/leave/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        mock_tasks.staff_leave_room.delay.assert_called_once_with(
            self.room.uuid.hex, self.fixture.staff.uuid.hex
        )


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomTeardownPermissionTest(test.APITestCase):
    """Tearing a room down is staff's alone. It is also the only way, besides
    retention, that history exports get deleted."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_owner_cannot_disable_room(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/disable/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(url, {"delete_history": False})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_tasks.disable_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_support_cannot_disable_room(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/disable/"
        self.client.force_authenticate(self.fixture.global_support)
        response = self.client.post(url, {"delete_history": True})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        mock_tasks.disable_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_staff_can_disable_room(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/disable/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url, {"delete_history": False})
        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.room.refresh_from_db()
        self.assertEqual(self.room.state, models.RoomStates.DISABLING)

    def test_owner_cannot_destroy_room(self):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/"
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(models.MatrixRoom.objects.filter(uuid=self.room.uuid).exists())

    def test_support_cannot_destroy_room(self):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/"
        self.client.force_authenticate(self.fixture.global_support)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(models.MatrixRoom.objects.filter(uuid=self.room.uuid).exists())

    def test_staff_can_destroy_room(self):
        self.room.state = models.RoomStates.ARCHIVED
        self.room.save(update_fields=["state"])
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.delete(url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(models.MatrixRoom.objects.filter(uuid=self.room.uuid).exists())


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixRoomFsmEdgeTest(test.APITestCase):
    """The state-mutating actions wrap django_fsm transitions in try/except —
    an invalid transition must surface as a clean 400, not a 500."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_disable_already_disabling_room_rejects(self, mock_tasks):
        self.room.state = models.RoomStates.DISABLING
        self.room.save(update_fields=["state"])
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/disable/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url, {"delete_history": False})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.disable_room.delay.assert_not_called()

    @mock.patch("waldur_mastermind.matrix_chat.views.tasks")
    def test_reactivate_active_room_rejects(self, mock_tasks):
        url = f"/api/matrix/rooms/{self.room.uuid.hex}/reactivate/"
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        mock_tasks.sync_project_members_to_room.delay.assert_not_called()


@override_config(MATRIX_ENABLED=True)
class MatrixCredentialsGateTest(test.APITestCase):
    """The credentials endpoint is gated on MATRIX_ENABLED + a per-user
    rate limit. The flag-off path must 404 (not 200, not 403) to avoid
    leaking the endpoint's existence."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.url = "/api/matrix/credentials/"

    def test_disabled_returns_404(self):
        with override_config(MATRIX_ENABLED=False):
            self.client.force_authenticate(self.fixture.staff)
            response = self.client.get(self.url)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class MatrixHistoryExportDownloadTest(test.APITestCase):
    """Export files are served through a permission-checking view, not the
    raw FileField URL. Those who manage the room get the bytes; others get
    404 (matching the rest of the API's leak-resistant denial style)."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.export = self.fixture.history_export
        self.export.export_file.save("test.json", ContentFile(b'{"hello":"world"}'))
        self.export.media_file.save("test.zip", ContentFile(b"PK\x03\x04"))

    def _url(self, kind):
        return f"/api/matrix/exports/{self.export.uuid}/download/{kind}/"

    def test_owner_can_download_export(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self._url("export"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_export_served_as_binary_attachment_not_json(self):
        # The export file is JSON, but it must be streamed as an opaque
        # attachment. Served as application/json (Django's default guess for
        # a .json file), the SPA's get<Blob>() helper parses it instead of
        # returning a Blob, so URL.createObjectURL throws and the download
        # fails with "Type error".
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(self._url("export"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response["Content-Type"], "application/octet-stream")
        self.assertIn("attachment", response["Content-Disposition"])

    def test_outsider_gets_404(self):
        other = structure_factories.UserFactory()
        self.client.force_authenticate(other)
        response = self.client.get(self._url("export"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_anonymous_gets_401(self):
        response = self.client.get(self._url("export"))
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_unknown_kind_returns_404(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            f"/api/matrix/exports/{self.export.uuid}/download/totallyfake/"
        )
        # Bogus 'kind' values fall back to media_file lookup, which is empty
        # for the unknown branch — still a 404 either way.
        self.assertIn(
            response.status_code,
            (status.HTTP_404_NOT_FOUND, status.HTTP_400_BAD_REQUEST),
        )


class MatrixWriteGuardTest(test.APITestCase):
    """With Matrix disabled, writes that would only strand rooms in a transient
    state (their tasks no-op against no homeserver) are rejected, while reads
    stay available so the admin rooms list remains viewable. Default constance
    leaves Matrix disabled, so no override is needed here."""

    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room

    def test_disabled_blocks_room_creation(self):
        project = structure_factories.ProjectFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post(
            "/api/matrix/rooms/",
            {"project": project.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_disabled_blocks_room_action(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(
            f"/api/matrix/rooms/{self.room.uuid.hex}/sync_members/"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_disabled_blocks_reprovision(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post("/api/admin/matrix/reprovision/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_disabled_still_allows_listing(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get("/api/matrix/rooms/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)


@override_config(**MATRIX_ENABLED_CONFIG)
class MatrixReprovisionTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MatrixChatFixture()
        self.room = self.fixture.matrix_room
        self.fixture.matrix_user_profile

    def test_staff_reprovision_reports_what_was_reset(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.post("/api/admin/matrix/reprovision/")

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)
        self.assertEqual(response.data, {"rooms_reprovisioned": 1, "users_reset": 1})
        self.room.refresh_from_db()
        self.assertEqual(self.room.state, models.RoomStates.CREATING)
