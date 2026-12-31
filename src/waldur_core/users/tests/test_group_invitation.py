import itertools
from datetime import timedelta
from io import StringIO
from unittest import mock

from ddt import data, ddt
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APITestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReviewStates
from waldur_core.core.tests.concurrency import (
    assert_lock_order,
    capture_row_locks,
    inject_before_lock,
)
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    override_waldur_core_settings,
    recorded_recipients,
)
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.serializers import clone_role_for_customer
from waldur_core.permissions.utils import add_user, has_user
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.utils import move_project
from waldur_core.users import models, tasks, utils
from waldur_core.users.tests import factories

from .test_invitation import BaseInvitationTest


class BaseGroupInvitationTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )

        self.project_group_invitation = factories.ProjectGroupInvitationFactory(
            scope=self.project
        )

        factories.CustomerGroupInvitationFactory()


@ddt
class GroupInvitationRetrieveTest(BaseGroupInvitationTest):
    def test_staff_can_get_all_group_invitations(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(factories.GroupInvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 3)

    def test_owner_can_get_only_his_group_invitations(self):
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.get(factories.GroupInvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_unauthorized_user_can_not_list_group_invitations(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(factories.GroupInvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    @data("staff", "customer_owner", "project_admin", "project_manager", "user")
    def test_authorized_user_can_retrieve_project_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("staff", "customer_owner", "project_admin", "project_manager", "user")
    def test_authorized_user_can_retrieve_customer_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(
            factories.CustomerGroupInvitationFactory.get_url(
                self.customer_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_filtering_by_customer_uuid_includes_project_invitations_for_that_customer_too(
        self,
    ):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_list_url(),
            {"customer_uuid": self.customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_filtering_by_another_customer_does_not_includes_project_invitations_for_initial_customer(
        self,
    ):
        other_customer = structure_factories.CustomerFactory()
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_list_url(),
            {"customer_uuid": other_customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_user_can_not_list_projects_of_project_group_invitation(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(
                self.project_group_invitation, action="projects"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_can_list_projects_of_customers_group_invitation(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(
                self.customer_group_invitation, action="projects"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_unauthenticated_user_does_not_see_creator_on_public_invitation(self):
        public_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
            is_public=True,
        )
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(public_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["created_by_full_name"])
        self.assertIsNone(response.data["created_by_username"])
        self.assertIsNone(response.data["created_by_image"])

    def test_staff_sees_creator_on_public_invitation(self):
        public_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
            is_public=True,
            created_by=self.staff,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(public_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.data["created_by_full_name"])

    def test_owner_sees_creator_on_own_public_invitation(self):
        public_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
            is_public=True,
            created_by=self.customer_owner,
        )
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(public_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNotNone(response.data["created_by_full_name"])

    def test_regular_user_does_not_see_creator_on_public_invitation(self):
        public_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
            is_public=True,
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(public_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["created_by_full_name"])
        self.assertIsNone(response.data["created_by_username"])
        self.assertIsNone(response.data["created_by_image"])

    def test_custom_text_in_response(self):
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            custom_text="Welcome to our organization!",
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.GroupInvitationBaseFactory.get_url(invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["custom_text"], "Welcome to our organization!")


@ddt
class GroupInvitationCreateTest(BaseGroupInvitationTest):
    @data("staff", "customer_owner")
    def test_user_with_access_can_create_project_admin_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation,
            role=ProjectRole.ADMIN,
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @data("staff", "customer_owner")
    def test_user_with_access_can_create_project_manager_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation,
            role=ProjectRole.MANAGER,
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_owner_can_create_project_manager_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation,
            role=ProjectRole.MANAGER,
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_cannot_create_project_manager_group_invitation_when_limit_reached(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation,
            role=ProjectRole.MANAGER,
        )

        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["non_field_errors"][0],
            "Project already has an active project manager.",
        )

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_can_create_project_admin_group_invitation_when_limit_reached(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation,
            role=ProjectRole.ADMIN,
        )

        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_project_admin_cannot_create_project_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.project_admin)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_project_manager_can_create_project_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.project_manager)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        # Project managers have CREATE_PROJECT_PERMISSION so they can create invitations
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @data(
        "user",
    )
    def test_unauthorized_user_cannot_create_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data("staff", "customer_owner")
    def test_user_with_access_can_create_customer_owner_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_owner_can_not_create_customer_owner_invitation(
        self,
    ):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "customer_owner")
    def test_user_which_created_invitation_is_stored_in_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        invitation = models.GroupInvitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.created_by, getattr(self, user))

    @data("project_admin", "project_manager")
    def test_user_without_access_cannot_create_customer_owner_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "user",
    )
    def test_unauthorized_user_cannot_create_customer_owner_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_create_invitation_without_scope(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation
        )
        payload.pop("scope")

        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_create_project_invitation_without_role(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_project_invitation_payload(
            self.project_group_invitation
        )
        payload.pop("role")

        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_cannot_create_customer_invitation_without_customer_role(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        payload.pop("role")

        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_waldur_core_settings(ONLY_STAFF_CAN_INVITE_USERS=True)
    def test_if_only_staff_can_create_invitation_then_owner_creates_invitation_request(
        self,
    ):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_customer_invitation_payload(
            self.customer_group_invitation
        )
        response = self.client.post(
            factories.GroupInvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invitation = models.GroupInvitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.is_active, True)

    # Helper methods
    def _get_valid_project_invitation_payload(
        self,
        invitation: models.Invitation | models.GroupInvitation | None = None,
        role: Role | None = None,
    ):
        invitation = invitation or factories.ProjectInvitationFactory.build()
        role = role or ProjectRole.ADMIN
        return {
            "scope": structure_factories.ProjectFactory.get_url(invitation.scope),
            "role": role.uuid.hex,
        }

    def _get_valid_customer_invitation_payload(
        self,
        invitation: models.Invitation | models.GroupInvitation | None = None,
        role: Role | None = None,
    ):
        invitation = invitation or factories.CustomerInvitationFactory.build()
        role = role or CustomerRole.OWNER
        return {
            "scope": structure_factories.CustomerFactory.get_url(invitation.scope),
            "role": role.uuid.hex,
        }


@ddt
class GroupInvitationCancelTest(BaseGroupInvitationTest):
    @data("staff", "customer_owner")
    def test_user_with_access_can_cancel_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.is_active, False)

    @data("project_admin", "user")
    def test_user_without_access_cannot_cancel_project_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation, action="cancel"
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_project_manager_can_cancel_project_invitation(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.post(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation, action="cancel"
            )
        )
        # Project managers have CREATE_PROJECT_PERMISSION so they can cancel invitations
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.is_active, False)

    @data("staff", "customer_owner")
    def test_user_with_access_can_cancel_customer_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.CustomerGroupInvitationFactory.get_url(
                self.customer_group_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.customer_group_invitation.refresh_from_db()
        self.assertEqual(self.customer_group_invitation.is_active, False)

    def test_owner_can_not_cancel_customer_invitation(self):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.CustomerGroupInvitationFactory.get_url(
                self.customer_group_invitation, action="cancel"
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


@ddt
class GroupInvitationDeleteTest(BaseGroupInvitationTest):
    @data("staff", "customer_owner")
    def test_user_with_access_can_delete_inactive_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.project_group_invitation.cancel()

        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.delete(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.GroupInvitation.objects.filter(
                uuid=self.project_group_invitation.uuid
            ).exists()
        )

    @data("staff", "customer_owner")
    def test_user_with_access_cannot_delete_active_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.delete(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(
            models.GroupInvitation.objects.filter(
                uuid=self.project_group_invitation.uuid
            ).exists()
        )

    @data("project_admin", "user")
    def test_user_without_access_cannot_delete_project_invitation(self, user):
        self.project_group_invitation.cancel()

        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.delete(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_project_manager_can_delete_inactive_project_invitation(self):
        self.project_group_invitation.cancel()

        self.client.force_authenticate(user=self.project_manager)
        response = self.client.delete(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        # Project managers have CREATE_PROJECT_PERMISSION so they can delete invitations
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.GroupInvitation.objects.filter(
                uuid=self.project_group_invitation.uuid
            ).exists()
        )

    @data("staff", "customer_owner")
    def test_user_with_access_can_delete_inactive_customer_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.customer_group_invitation.cancel()

        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.delete(
            factories.CustomerGroupInvitationFactory.get_url(
                self.customer_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.GroupInvitation.objects.filter(
                uuid=self.customer_group_invitation.uuid
            ).exists()
        )

    def test_owner_cannot_delete_customer_invitation_without_permission(self):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.customer_group_invitation.cancel()

        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.delete(
            factories.CustomerGroupInvitationFactory.get_url(
                self.customer_group_invitation
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_deleting_group_invitation_cascades_to_permission_requests(self):
        """Test that deleting a group invitation also deletes related permission requests."""
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

        # Create a permission request for the invitation
        permission_request = factories.PermissionRequestFactory(
            invitation=self.project_group_invitation
        )

        # Cancel the invitation (required before deletion)
        self.project_group_invitation.cancel()

        # Delete the invitation
        self.client.force_authenticate(user=self.staff)
        response = self.client.delete(
            factories.ProjectGroupInvitationFactory.get_url(
                self.project_group_invitation
            )
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

        # Verify both invitation and permission request are deleted
        self.assertFalse(
            models.GroupInvitation.objects.filter(
                uuid=self.project_group_invitation.uuid
            ).exists()
        )
        self.assertFalse(
            models.PermissionRequest.objects.filter(
                uuid=permission_request.uuid
            ).exists()
        )


@ddt
class GroupInvitationUpdateTest(BaseGroupInvitationTest):
    def _get_update_url(self, invitation):
        return factories.GroupInvitationBaseFactory.get_url(invitation)

    @data("staff", "customer_owner")
    def test_user_with_access_can_update_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"auto_approve": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertTrue(self.project_group_invitation.auto_approve)

    @data("staff", "customer_owner")
    def test_user_with_access_can_update_customer_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.patch(
            self._get_update_url(self.customer_group_invitation),
            data={"auto_approve": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.customer_group_invitation.refresh_from_db()
        self.assertTrue(self.customer_group_invitation.auto_approve)

    def test_staff_can_set_is_public(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        # Use a project-scoped invitation with auto_create_project for public
        factories.ProjectGroupInvitationFactory(
            scope=self.project,
            auto_create_project=False,
        )
        # First make it a customer-scoped invitation with project role and auto_create_project
        invitation_customer = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(invitation_customer),
            data={"is_public": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation_customer.refresh_from_db()
        self.assertTrue(invitation_customer.is_public)

    def test_non_staff_cannot_set_is_public(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
        )
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.patch(
            self._get_update_url(invitation),
            data={"is_public": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_update_inactive_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.project_group_invitation.cancel()
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"auto_approve": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data("project_admin", "user")
    def test_user_without_permission_gets_404(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"auto_approve": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_public_invitation_requires_auto_create_project(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.ADMIN,
            auto_create_project=True,
            is_public=True,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(invitation),
            data={"auto_create_project": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_partial_update_single_field(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"user_email_patterns": [".*@example.com"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(
            self.project_group_invitation.user_email_patterns, [".*@example.com"]
        )

    def test_can_update_role(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"role": ProjectRole.ADMIN.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.role, ProjectRole.ADMIN)

    def test_project_manager_can_update_project_invitation(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"auto_approve": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertTrue(self.project_group_invitation.auto_approve)

    def test_can_update_custom_text(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            self._get_update_url(self.project_group_invitation),
            data={"custom_text": "Updated custom text"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(
            self.project_group_invitation.custom_text, "Updated custom text"
        )


@ddt
class RequestCreateTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )
        self.url = factories.CustomerGroupInvitationFactory.get_url(
            self.group_invitation, "submit_request"
        )

    @data("staff", "project_admin", "project_manager", "user")
    def test_create_request(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            models.PermissionRequest.objects.filter(
                invitation=self.group_invitation
            ).exists()
        )

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_with_existing_role_cannot_create_request(self):
        """customer_owner already has CUSTOMER.OWNER role, so should be rejected."""
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @mock.patch(
        "waldur_core.users.handlers.tasks."
        "send_mail_notification_about_permission_request_has_been_submitted.delay"
    )
    def test_notification_about_permission_request_has_been_submitted(
        self, mock_tasks: mock.Mock
    ):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        permission_request = models.PermissionRequest.objects.get(
            invitation=self.group_invitation
        )
        mock_tasks.assert_called_once_with(permission_request.id)


class RequestNotificationRecipientsTest(BaseInvitationTest):
    """Recipient resolution for the permission_request_submitted notification."""

    def setUp(self):
        super().setUp()
        # A customer with no owners holding the create permission, so role-based
        # resolution yields nobody and we fall back to customer-level emails.
        self.orphan_customer = structure_factories.CustomerFactory(
            email="contact@example.com",
            notification_emails="ops@example.com, ops@example.com , second@example.com",
        )
        self.orphan_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.orphan_customer
        )

    def test_get_customer_notification_emails_combines_contact_and_list(self):
        # Repeats inside the list are dropped; the task de-duplicates the rest.
        self.assertEqual(
            utils.get_customer_notification_emails(self.orphan_customer),
            ["contact@example.com", "ops@example.com", "second@example.com"],
        )

    def test_get_customer_notification_emails_empty(self):
        customer = structure_factories.CustomerFactory(email="", notification_emails="")
        self.assertEqual(utils.get_customer_notification_emails(customer), [])

    @mock.patch("waldur_core.users.tasks.broadcast_mail")
    def test_notification_sent_to_customer_emails_when_no_owners(self, mock_broadcast):
        request = factories.PermissionRequestFactory(invitation=self.orphan_invitation)
        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            request.id
        )
        mock_broadcast.assert_called_once()
        # de-duped, blanks dropped, order preserved
        self.assertEqual(
            mock_broadcast.call_args[0][3],
            ["contact@example.com", "ops@example.com", "second@example.com"],
        )

    def test_notification_includes_both_owners_and_customer_emails(self):
        # The owners are recorded as users, the configured address as an
        # address (waldur/waldur-mastermind#1654).
        enable_notifications("users.permission_request_submitted")
        self.customer.email = "owner-contact@example.com"
        self.customer.save()
        invitation = factories.CustomerGroupInvitationFactory(scope=self.customer)
        request = factories.PermissionRequestFactory(invitation=invitation)
        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            request.id
        )
        recorded = recorded_recipients("users.permission_request_submitted")
        self.assertIn((self.customer_owner, self.customer_owner.email), recorded)
        self.assertIn((None, "owner-contact@example.com"), recorded)
        self.assertEqual(
            mailed_addresses(mail.outbox), sorted(email for _, email in recorded)
        )

    def test_notification_falls_back_to_staff_when_no_recipients(self):
        enable_notifications("users.permission_request_submitted")
        customer = structure_factories.CustomerFactory(email="", notification_emails="")
        invitation = factories.CustomerGroupInvitationFactory(scope=customer)
        request = factories.PermissionRequestFactory(invitation=invitation)
        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            request.id
        )
        self.assertIn(self.staff.email, mailed_addresses(mail.outbox))
        self.assertIn(
            (self.staff, self.staff.email),
            recorded_recipients("users.permission_request_submitted"),
        )

    def test_auto_create_project_invitation_notifies_project_creators(self):
        """For an auto_create_project invitation, owners who can create projects
        (but not customers) must be notified, since they are the ones authorized
        to approve. Regression for empty recipient lists caused by resolving
        CREATE_CUSTOMER_PERMISSION from the customer scope."""
        customer = structure_factories.CustomerFactory(email="", notification_emails="")
        customer_ct = ContentType.objects.get_for_model(customer)
        # A role that can create projects within a customer but cannot create
        # customers, matching a real deployment's CUSTOMER.OWNER.
        project_creator_role = Role.objects.create(
            name="TEST.PROJECT_CREATOR", content_type=customer_ct
        )
        project_creator_role.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        approver = structure_factories.UserFactory(email="approver@example.com")
        add_user(customer, approver, project_creator_role)

        invitation = factories.CustomerGroupInvitationFactory(
            scope=customer, auto_create_project=True
        )
        request = factories.PermissionRequestFactory(invitation=invitation)

        recipients = utils.get_users_for_notification_about_request_has_been_submitted(
            request
        )
        self.assertIn(approver, recipients)

    def test_auto_create_project_invitation_ignores_customer_creators(self):
        """A user who can only create customers is not an approver for an
        auto_create_project invitation and must not be notified."""
        customer = structure_factories.CustomerFactory(email="", notification_emails="")
        customer_ct = ContentType.objects.get_for_model(customer)
        customer_creator_role = Role.objects.create(
            name="TEST.CUSTOMER_CREATOR", content_type=customer_ct
        )
        customer_creator_role.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        outsider = structure_factories.UserFactory(email="outsider@example.com")
        add_user(customer, outsider, customer_creator_role)

        invitation = factories.CustomerGroupInvitationFactory(
            scope=customer, auto_create_project=True
        )
        request = factories.PermissionRequestFactory(invitation=invitation)

        recipients = utils.get_users_for_notification_about_request_has_been_submitted(
            request
        )
        self.assertNotIn(outsider, recipients)


@ddt
class RequestRetrieveTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )
        self.permission_request = factories.PermissionRequestFactory(
            invitation=self.customer_group_invitation,
        )
        self.url = factories.PermissionRequestFactory.get_url(self.permission_request)
        self.url_list = factories.PermissionRequestFactory.get_list_url()

    @data("staff", "customer_owner")
    def test_user_can_get_request(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(self.url_list)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_permission_request_includes_created_by_email_and_template(self):
        """Test that permission request API response includes created_by_email and project_name_template fields."""
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Verify the new fields are present in the response
        self.assertIn("created_by_email", response.data)
        self.assertIn("project_name_template", response.data)

        # Verify the values are correct
        self.assertEqual(
            response.data["created_by_email"], self.permission_request.created_by.email
        )

    @data("project_admin", "project_manager", "user")
    def test_user_cannot_get_request(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(self.url_list)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_can_see_requests_submitted_by_himself(self):
        self.client.force_authenticate(user=self.permission_request.created_by)
        response = self.client.get(self.url_list)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)


@ddt
class RequestApproveTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )
        self.permission_request = factories.PermissionRequestFactory(
            invitation=self.customer_group_invitation,
        )
        self.url = factories.PermissionRequestFactory.get_url(
            self.permission_request, "approve"
        )
        self.created_by = self.permission_request.created_by

    @data("staff", "customer_owner")
    def test_user_can_approve_request(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.permission_request.refresh_from_db()
        self.assertEqual(self.permission_request.state, ReviewStates.APPROVED)
        self.assertTrue(has_user(self.customer, self.permission_request.created_by))

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    @data("customer_owner", "created_by")
    def test_user_cannot_approve_request(self, user):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(self.url)
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.permission_request.refresh_from_db()
        self.assertEqual(self.permission_request.state, ReviewStates.PENDING)

    def test_approve_grants_clone_when_user_holds_template(self):
        # The "already has the role" skip in approve is identity-strict:
        # approving a clone request for a template holder must grant the
        # clone, not silently no-op.
        clone = clone_role_for_customer(
            CustomerRole.OWNER, self.customer, conceal_template=False
        )
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer, role=clone
        )
        requester = structure_factories.UserFactory()
        add_user(self.customer, requester, CustomerRole.OWNER)
        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=requester
        )

        permission_request.approve(self.staff)

        self.assertTrue(has_user(self.customer, requester, clone, match_clones=False))

    def test_customer_owner_can_approve_project_scoped_request(self):
        project_invitation = factories.ProjectGroupInvitationFactory(scope=self.project)
        permission_request = factories.PermissionRequestFactory(
            invitation=project_invitation
        )
        url = factories.PermissionRequestFactory.get_url(permission_request, "approve")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        permission_request.refresh_from_db()
        self.assertEqual(permission_request.state, ReviewStates.APPROVED)

    def test_owner_with_only_project_create_can_approve_auto_create_request(self):
        """Approving an auto_create_project invitation creates a project and grants a
        PROJECT role, so a customer role holding PROJECT.CREATE_PERMISSION but not
        CUSTOMER.CREATE_PERMISSION must be able to approve it (it is offered the action
        in the UI)."""
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        # CREATE_PROJECT_PERMISSION stays granted on CustomerRole.OWNER (see setUp).
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{username}_project",
        )
        permission_request = factories.PermissionRequestFactory(invitation=invitation)
        url = factories.PermissionRequestFactory.get_url(permission_request, "approve")
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        permission_request.refresh_from_db()
        self.assertEqual(permission_request.state, ReviewStates.APPROVED)

    def test_approve_rejects_mismatched_role_availability(self):
        """A role limited by RoleAvailability to a different scope must not
        be granted via PermissionRequest.approve."""
        from django.contrib.contenttypes.models import ContentType

        from waldur_core.permissions.models import RoleAvailability

        other_customer = structure_factories.CustomerFactory()
        customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
        RoleAvailability.objects.create(
            role=self.customer_group_invitation.role,
            content_type=customer_ct,
            object_id=other_customer.id,
        )
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not available", str(response.data).lower())
        self.assertFalse(has_user(self.customer, self.permission_request.created_by))
        self.permission_request.refresh_from_db()
        # State already moved to APPROVED by super().approve(); the rollback
        # comes from @transaction.atomic on PermissionRequest.approve.
        self.assertEqual(self.permission_request.state, ReviewStates.PENDING)

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_approve_rejects_second_role_when_multiple_roles_disabled(self):
        add_user(self.customer, self.created_by, CustomerRole.SUPPORT)
        self.client.force_authenticate(user=self.staff)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("User already has role within this scope.", str(response.data))
        self.assertFalse(has_user(self.customer, self.created_by, CustomerRole.OWNER))
        self.permission_request.refresh_from_db()
        self.assertEqual(self.permission_request.state, ReviewStates.PENDING)


@ddt
class RequestRejectTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )
        self.permission_request = factories.PermissionRequestFactory(
            invitation=self.customer_group_invitation,
        )
        self.url = factories.PermissionRequestFactory.get_url(
            self.permission_request, "reject"
        )

    @data("staff", "customer_owner")
    def test_user_can_reject_request(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.permission_request.refresh_from_db()
        self.assertEqual(self.permission_request.state, ReviewStates.REJECTED)

    def test_owner_with_only_project_create_can_reject_auto_create_request(self):
        """Mirror of the approve case: rejecting an auto_create_project request must be
        available to a customer role with PROJECT.CREATE_PERMISSION but not
        CUSTOMER.CREATE_PERMISSION."""
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{username}_project",
        )
        permission_request = factories.PermissionRequestFactory(invitation=invitation)
        url = factories.PermissionRequestFactory.get_url(permission_request, "reject")
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        permission_request.refresh_from_db()
        self.assertEqual(permission_request.state, ReviewStates.REJECTED)

    def test_customer_owner_can_reject_project_scoped_request(self):
        project_invitation = factories.ProjectGroupInvitationFactory(scope=self.project)
        permission_request = factories.PermissionRequestFactory(
            invitation=project_invitation
        )
        url = factories.PermissionRequestFactory.get_url(permission_request, "reject")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        permission_request.refresh_from_db()
        self.assertEqual(permission_request.state, ReviewStates.REJECTED)

    @override_settings(task_always_eager=True)
    def test_rejection_notifies_requester(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        structure_factories.NotificationFactory(key="users.permission_request_rejected")
        self.permission_request.created_by.email = "requester@example.com"
        self.permission_request.created_by.save(update_fields=["email"])

        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(self.url, {"comment": "Not eligible"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["requester@example.com"])
        self.assertIn("rejected", mail.outbox[0].subject.lower())


@ddt
class RequestDestroyTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer
        )
        self.permission_request = factories.PermissionRequestFactory(
            invitation=self.customer_group_invitation,
        )
        self.url = factories.PermissionRequestFactory.get_url(self.permission_request)

    def test_staff_can_delete_permission_request(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(
            models.PermissionRequest.objects.filter(
                pk=self.permission_request.pk
            ).exists()
        )

    @data("customer_owner", "project_admin", "project_manager", "user")
    def test_non_staff_cannot_delete_permission_request(self, user):
        # Refused before the lookup, so whether the caller may see the request
        # makes no difference to the answer.
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(
            models.PermissionRequest.objects.filter(
                pk=self.permission_request.pk
            ).exists()
        )

    def test_anonymous_cannot_delete_permission_request(self):
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)


@ddt
class PermissionRequestProjectCreationTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.user_with_template = structure_factories.UserFactory(
            username="template_user",
            email="template@example.com",
            first_name="Template",
            last_name="User",
        )

    def test_create_project_with_template(self):
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{username}_custom_project",
        )

        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        permission_request.approve(self.staff)

        # Check that project was created with template name
        self.assertTrue(
            structure_models.Project.objects.filter(
                name="template_user_custom_project", customer=self.customer
            ).exists()
        )

    def test_create_project_without_template_uses_default(self):
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="",
        )

        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        permission_request.approve(self.staff)

        # Check that project was created with username (default)
        self.assertTrue(
            structure_models.Project.objects.filter(
                name="template_user", customer=self.customer
            ).exists()
        )

    def test_valid_project_name_template_placeholders(self):
        """Test that valid placeholders in project_name_template are accepted."""
        self.client.force_authenticate(user=self.staff)

        # Test each valid placeholder
        valid_templates = [
            "{username}_project",
            "{email}_workspace",
            "{full_name} Research",
            "Project for {username} - {email}",
        ]

        for template in valid_templates:
            response = self.client.post(
                factories.CustomerGroupInvitationFactory.get_list_url(),
                {
                    "scope": structure_factories.CustomerFactory.get_url(self.customer),
                    "role": CustomerRole.OWNER.uuid.hex,
                    "auto_create_project": True,
                    "project_role": ProjectRole.ADMIN.uuid.hex,
                    "project_name_template": template,
                },
            )
            self.assertEqual(
                response.status_code,
                status.HTTP_201_CREATED,
                f"Template '{template}' should be valid. Response: {response.data}",
            )

    def test_invalid_project_name_template_placeholders_rejected(self):
        """Test that invalid placeholders in project_name_template are rejected."""
        self.client.force_authenticate(user=self.staff)

        # Test invalid placeholders
        invalid_templates = [
            "{user}_project",  # Legacy placeholder not supported
            "{invalid_placeholder}_workspace",
            "{user.username}_research",
            "Project {user.full_name}",
        ]

        for template in invalid_templates:
            response = self.client.post(
                factories.CustomerGroupInvitationFactory.get_list_url(),
                {
                    "scope": structure_factories.CustomerFactory.get_url(self.customer),
                    "role": CustomerRole.OWNER.uuid.hex,
                    "auto_create_project": True,
                    "project_role": ProjectRole.ADMIN.uuid.hex,
                    "project_name_template": template,
                },
            )
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                f"Template '{template}' should be invalid",
            )
            self.assertIn("project_name_template", response.data)

    def test_invalid_template_fallback_to_username(self):
        """Test that if an invalid template somehow gets through, it falls back to username."""
        # Directly create an invitation with invalid template (bypassing validation)
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{invalid_var}_project",
        )

        # Manually set the template to bypass validation
        invitation.project_name_template = "{invalid_var}_project"
        invitation.save()

        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        # Approve should not crash, but fall back to username
        permission_request.approve(self.staff)

        # Check that project was created with fallback username
        self.assertTrue(
            structure_models.Project.objects.filter(
                name="template_user", customer=self.customer
            ).exists()
        )

    def test_approve_returns_created_project(self):
        """approve() returns the project and created flag for downstream consumers."""
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{username}_project",
        )
        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        result = permission_request.approve(self.staff)

        self.assertIsNotNone(result)
        self.assertTrue(result["project_created"])
        self.assertEqual(result["project"].name, "template_user_project")
        self.assertEqual(result["project"].customer, self.customer)

    def test_approve_returns_reused_project(self):
        """approve() reports project_created=False when the requester has the project."""
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=True,
            project_role=ProjectRole.ADMIN,
            project_name_template="{username}_project",
        )
        existing = structure_factories.ProjectFactory(
            customer=self.customer, name="template_user_project"
        )
        existing.add_user(self.user_with_template, ProjectRole.ADMIN)
        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        result = permission_request.approve(self.staff)

        self.assertFalse(result["project_created"])
        self.assertEqual(result["project"], existing)

    def test_approve_without_auto_create_project_returns_no_project(self):
        """approve() returns project=None when invitation has no auto_create_project."""
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_create_project=False,
            role=CustomerRole.OWNER,
        )
        permission_request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user_with_template
        )

        result = permission_request.approve(self.staff)

        self.assertIsNotNone(result)
        self.assertIsNone(result["project"])
        self.assertFalse(result["project_created"])


class GroupInvitationPatternTest(BaseGroupInvitationTest):
    def setUp(self):
        super().setUp()
        self.invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            user_email_patterns=[".*@example.com", "test@.*"],
            user_affiliations=["staff", "student"],
        )
        self.url = factories.CustomerGroupInvitationFactory.get_url(
            self.invitation, "submit_request"
        )

    def test_user_with_matching_email_can_submit_request(self):
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_with_matching_affiliation_can_submit_request(self):
        user = structure_factories.UserFactory(affiliations=["staff"])
        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_with_non_matching_email_and_affiliation_cannot_submit_request(self):
        user = structure_factories.UserFactory(
            email="user@other.com",
            affiliations=["other"],
        )
        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_user_can_submit_request_if_no_patterns_defined(self):
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            user_email_patterns=[],
            user_affiliations=[],
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            invitation, "submit_request"
        )
        user = structure_factories.UserFactory(
            email="any@email.com",
            affiliations=[],
        )
        self.client.force_authenticate(user=user)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_with_matching_email_pattern_can_submit_request(self):
        user = structure_factories.UserFactory(email="test@domain.com")
        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_with_no_affiliations_cannot_submit_request_if_affiliations_required(
        self,
    ):
        user = structure_factories.UserFactory(
            email="user@other.com",
        )
        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GroupInvitationAutoApprovalTest(BaseGroupInvitationTest):
    def setUp(self):
        super().setUp()
        self.auto_approve_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=True,
            user_email_patterns=[".*@example.com"],
            user_affiliations=["staff"],
        )
        self.url = factories.CustomerGroupInvitationFactory.get_url(
            self.auto_approve_invitation, "submit_request"
        )

    def test_matching_user_request_is_auto_approved(self):
        """Test that permission requests from matching users are automatically approved."""
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check that the response indicates auto-approval
        self.assertTrue(response.data["auto_approved"])

        # Check that the permission request was created and approved
        permission_request = models.PermissionRequest.objects.get(
            invitation=self.auto_approve_invitation, created_by=user
        )
        self.assertEqual(permission_request.state, ReviewStates.APPROVED)

        # Check that user has been granted the role
        self.assertTrue(
            has_user(self.customer, user, self.auto_approve_invitation.role)
        )

    def test_matching_user_by_affiliation_request_is_auto_approved(self):
        """Test that permission requests from users with matching affiliations are auto-approved."""
        user = structure_factories.UserFactory(
            email="other@different.com", affiliations=["staff"]
        )
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check that the response indicates auto-approval
        self.assertTrue(response.data["auto_approved"])

        # Check that the permission request was created and approved
        permission_request = models.PermissionRequest.objects.get(
            invitation=self.auto_approve_invitation, created_by=user
        )
        self.assertEqual(permission_request.state, ReviewStates.APPROVED)

        # Check that user has been granted the role
        self.assertTrue(
            has_user(self.customer, user, self.auto_approve_invitation.role)
        )

    def test_submit_request_response_reports_customer_scope_type(self):
        """Customer-scoped invitations report scope_type=customer in the response."""
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["scope_type"], "customer")

    def test_submit_request_response_reports_project_scope_type(self):
        """Project-scoped invitations report scope_type=project in the response.

        Without auto_create_project, project_uuid stays null while scope_uuid
        is a *project* UUID — the frontend can only route to the right
        dashboard when scope_type identifies the scope model.
        """
        project_scoped_invitation = factories.ProjectGroupInvitationFactory(
            scope=self.project,
            auto_approve=True,
            user_email_patterns=[".*@example.com"],
        )
        url = factories.ProjectGroupInvitationFactory.get_url(
            project_scoped_invitation, "submit_request"
        )
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["auto_approved"])
        self.assertEqual(response.data["scope_type"], "project")
        self.assertEqual(response.data["scope_uuid"], self.project.uuid.hex)
        self.assertIsNone(response.data.get("project_uuid"))

    def test_auto_approval_disabled_requires_manual_approval(self):
        """Test that when auto_approve is False, requests require manual approval."""
        manual_approval_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=False,
            user_email_patterns=[".*@example.com"],
            user_affiliations=["staff"],
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            manual_approval_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check that the response indicates manual approval is needed
        self.assertFalse(response.data["auto_approved"])

        # Check that the permission request was created but NOT approved
        permission_request = models.PermissionRequest.objects.get(
            invitation=manual_approval_invitation, created_by=user
        )
        self.assertEqual(permission_request.state, ReviewStates.PENDING)

        # Check that user has NOT been granted the role yet
        self.assertFalse(has_user(self.customer, user, manual_approval_invitation.role))

    @mock.patch(
        "waldur_core.users.handlers.tasks."
        "send_mail_notification_about_permission_request_has_been_submitted.delay"
    )
    def test_auto_approved_request_does_not_notify_owners(self, mock_tasks: mock.Mock):
        """Auto-approved requests grant access immediately, so owners should not
        get a 'please approve' email for them."""
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["auto_approved"])

        mock_tasks.assert_not_called()

    @mock.patch(
        "waldur_core.users.handlers.tasks."
        "send_mail_notification_about_permission_request_has_been_submitted.delay"
    )
    def test_manual_approval_request_notifies_owners(self, mock_tasks: mock.Mock):
        """Requests that actually need review should still notify owners."""
        manual_approval_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=False,
            user_email_patterns=[".*@example.com"],
            user_affiliations=["staff"],
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            manual_approval_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["auto_approved"])

        permission_request = models.PermissionRequest.objects.get(
            invitation=manual_approval_invitation, created_by=user
        )
        mock_tasks.assert_called_once_with(permission_request.id)

    def test_auto_approval_with_project_creation(self):
        """Test auto-approval works with auto_create_project enabled."""
        project_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=True,
            auto_create_project=True,
            user_email_patterns=[".*@example.com"],
            role=ProjectRole.ADMIN,
            project_role=ProjectRole.ADMIN,
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            project_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check that the response indicates auto-approval
        self.assertTrue(response.data["auto_approved"])

        # Check that the permission request was created and approved
        permission_request = models.PermissionRequest.objects.get(
            invitation=project_invitation, created_by=user
        )
        self.assertEqual(permission_request.state, ReviewStates.APPROVED)

        # Check that a project was created and user has role in it
        created_project = structure_models.Project.objects.get(
            customer=self.customer, name=user.username
        )
        self.assertTrue(has_user(created_project, user, ProjectRole.ADMIN))

        # New project_uuid / project_created fields are populated for downstream routing
        self.assertEqual(response.data["project_uuid"], created_project.uuid.hex)
        self.assertTrue(response.data["project_created"])

    def test_pending_response_omits_project_fields(self):
        """When approval is required, project_uuid and project_created are null."""
        manual_approval_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=False,
            user_email_patterns=[".*@example.com"],
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            manual_approval_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["auto_approved"])
        self.assertIsNone(response.data["project_uuid"])
        self.assertIsNone(response.data["project_created"])

    def test_auto_approval_without_project_creation_omits_project_fields(self):
        """Auto-approve at customer scope (no auto_create_project) -> no project fields."""
        # self.auto_approve_invitation has auto_create_project=False (the default)
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["auto_approved"])
        self.assertIsNone(response.data["project_uuid"])
        self.assertIsNone(response.data["project_created"])

    def test_auto_approval_reuses_existing_project(self):
        """The requester's own project of the resolved name is reused (project_created=False)."""
        project_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=True,
            auto_create_project=True,
            user_email_patterns=[".*@example.com"],
            role=ProjectRole.ADMIN,
            project_role=ProjectRole.ADMIN,
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            project_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")
        # Pre-create the project that would be auto-created.
        existing_project = structure_factories.ProjectFactory(
            customer=self.customer, name=user.username
        )
        existing_project.add_user(user, ProjectRole.ADMIN)
        self.client.force_authenticate(user=user)

        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["auto_approved"])
        self.assertEqual(response.data["project_uuid"], existing_project.uuid.hex)
        self.assertFalse(response.data["project_created"])
        self.assertTrue(has_user(existing_project, user, ProjectRole.ADMIN))


class GroupInvitationDuplicateRolePreventionTest(BaseGroupInvitationTest):
    def setUp(self):
        super().setUp()
        self.auto_approve_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=True,
            user_email_patterns=[".*@example.com"],
        )
        self.url = factories.CustomerGroupInvitationFactory.get_url(
            self.auto_approve_invitation, "submit_request"
        )

    def test_auto_approved_user_cannot_submit_duplicate_request(self):
        """Submit twice with auto_approve=True — second request should be rejected."""
        user = structure_factories.UserFactory(email="user@example.com")
        self.client.force_authenticate(user=user)

        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["auto_approved"])

        # Second submission should be blocked
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Verify only one role was granted
        role_count = UserRole.objects.filter(
            user=user,
            is_active=True,
            role=self.auto_approve_invitation.role,
        ).count()
        self.assertEqual(role_count, 1)

    def test_user_with_existing_role_cannot_submit_request(self):
        """User who already has the role via other means gets rejected."""
        user = structure_factories.UserFactory(email="user@example.com")
        add_user(self.customer, user, self.auto_approve_invitation.role)

        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_multiple_roles_disabled_blocks_group_invitation_with_existing_role(self):
        """INVITATION_DISABLE_MULTIPLE_ROLES blocks different role in same scope."""
        user = structure_factories.UserFactory(email="user@example.com")
        # Grant a different role in the same customer scope
        add_user(self.customer, user, CustomerRole.SUPPORT)

        self.client.force_authenticate(user=user)
        response = self.client.post(self.url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_manual_approve_does_not_create_duplicate_role(self):
        """Approve two requests for same scope — only one role should be created."""
        manual_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=False,
            user_email_patterns=[".*@example.com"],
        )

        user = structure_factories.UserFactory(email="user@example.com")

        # Create two pending permission requests (simulating overlapping group invitations)
        pr1 = models.PermissionRequest.objects.create(
            invitation=self.auto_approve_invitation,
            created_by=user,
        )
        pr1.submit()

        pr2 = models.PermissionRequest.objects.create(
            invitation=manual_invitation,
            created_by=user,
        )
        pr2.submit()

        # Approve both — second should silently skip role creation
        pr1.approve(self.staff)
        pr2.approve(self.staff)

        role_count = UserRole.objects.filter(
            user=user,
            is_active=True,
            role=self.auto_approve_invitation.role,
        ).count()
        self.assertEqual(role_count, 1)

    def test_soft_deleted_project_is_not_reused(self):
        """When auto_create_project=True and project was soft-deleted, a new project is created."""
        project_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            auto_approve=True,
            auto_create_project=True,
            user_email_patterns=[".*@example.com"],
            role=ProjectRole.ADMIN,
            project_role=ProjectRole.ADMIN,
        )
        url = factories.CustomerGroupInvitationFactory.get_url(
            project_invitation, "submit_request"
        )

        user = structure_factories.UserFactory(email="user@example.com")

        # Pre-create a project with the expected name and soft-delete it
        project_name = user.username
        old_project = structure_models.Project.objects.create(
            name=project_name,
            customer=self.customer,
        )
        old_project.delete()  # soft delete
        old_project.refresh_from_db()
        self.assertTrue(old_project.is_removed)

        self.client.force_authenticate(user=user)
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # A new non-deleted project should exist
        new_project = structure_models.Project.available_objects.get(
            name=project_name,
            customer=self.customer,
        )
        self.assertNotEqual(new_project.pk, old_project.pk)


class GroupInvitationEscalationTest(BaseGroupInvitationTest):
    """An invitation hands out no more than whoever creates or edits it may."""

    def setUp(self):
        super().setUp()
        self.list_url = factories.GroupInvitationBaseFactory.get_list_url()
        self.url = factories.GroupInvitationBaseFactory.get_url(
            self.project_group_invitation
        )
        self.project_url = structure_factories.ProjectFactory.get_url(self.project)
        self.customer_url = structure_factories.CustomerFactory.get_url(self.customer)

    def test_project_manager_cannot_move_invitation_to_organization(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(
            self.url,
            {
                "scope": self.customer_url,
                "role": CustomerRole.OWNER.uuid.hex,
                "auto_approve": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.scope, self.project)
        self.assertEqual(self.project_group_invitation.role, ProjectRole.MANAGER)
        self.assertFalse(self.project_group_invitation.auto_approve)

    def test_project_manager_cannot_move_invitation_to_project_they_do_not_manage(
        self,
    ):
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        other_project.add_user(self.project_manager, ProjectRole.ADMIN)
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(
            self.url,
            {"scope": structure_factories.ProjectFactory.get_url(other_project)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.scope, self.project)

    def test_owner_can_move_invitation_within_organization(self):
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.patch(
            self.url,
            {"scope": self.customer_url, "role": CustomerRole.OWNER.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.scope, self.customer)

    def _create_payload(self):
        return {
            "scope": self.project_url,
            "role": ProjectRole.ADMIN.uuid.hex,
            "project_role": ProjectRole.MANAGER.uuid.hex,
            "auto_create_project": True,
            "auto_approve": True,
        }

    def test_project_manager_cannot_create_invitation_creating_projects(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.post(self.list_url, self._create_payload())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_can_create_invitation_creating_projects(self):
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(self.list_url, self._create_payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_project_manager_cannot_make_invitation_create_projects(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(
            self.url, {"auto_create_project": True}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.project_group_invitation.refresh_from_db()
        self.assertFalse(self.project_group_invitation.auto_create_project)

    def test_project_manager_cannot_edit_invitation_that_creates_projects(self):
        self.project_group_invitation.auto_create_project = True
        self.project_group_invitation.save()
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(
            self.url, {"project_name_template": "Other"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def _force_authenticate_deputy(self):
        """Someone who runs the project's team, but may do less than a manager."""
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROJECT)
        ProjectRole.MEMBER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        ProjectRole.MEMBER.add_permission(PermissionEnum.LIST_INVITATIONS)
        deputy = structure_factories.UserFactory()
        self.project.add_user(deputy, ProjectRole.MEMBER)
        self.client.force_authenticate(user=deputy)

    def _offer(self, role):
        return self.client.post(
            self.list_url,
            {"scope": self.project_url, "role": role.uuid.hex, "auto_approve": True},
        )

    def test_role_above_own_cannot_be_offered(self):
        self._force_authenticate_deputy()
        response = self._offer(ProjectRole.MANAGER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_own_role_can_be_offered(self):
        self._force_authenticate_deputy()
        response = self._offer(ProjectRole.MEMBER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_invitation_cannot_be_raised_above_own_role(self):
        self._force_authenticate_deputy()
        created = self._offer(ProjectRole.MEMBER).data
        response = self.client.patch(
            created["url"], {"role": ProjectRole.MANAGER.uuid.hex}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitation = models.GroupInvitation.objects.get(uuid=created["uuid"])
        self.assertEqual(invitation.role, ProjectRole.MEMBER)

    def test_invitation_to_higher_role_cannot_be_opened_up(self):
        self._force_authenticate_deputy()
        response = self.client.patch(self.url, {"auto_approve": True}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.project_group_invitation.refresh_from_db()
        self.assertFalse(self.project_group_invitation.auto_approve)

    def _put(self, payload):
        """The same change by PUT, which needs no field either."""
        return self.client.put(self.url, payload, format="json")

    def test_rules_apply_to_put(self):
        self.client.force_authenticate(user=self.project_manager)
        response = self._put(
            {
                "scope": self.customer_url,
                "role": CustomerRole.SUPPORT.uuid.hex,
            }
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self._put({"auto_create_project": True})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.project_group_invitation.refresh_from_db()
        self.assertEqual(self.project_group_invitation.scope, self.project)
        self.assertFalse(self.project_group_invitation.auto_create_project)

    def test_edit_is_checked_against_a_change_made_meanwhile(self):
        invitation = self.project_group_invitation

        def make_it_create_projects():
            models.GroupInvitation.objects.filter(pk=invitation.pk).update(
                auto_create_project=True
            )

        self.client.force_authenticate(user=self.project_manager)
        with inject_before_lock(
            models.GroupInvitation, make_it_create_projects
        ) as handle:
            response = self.client.patch(self.url, {"auto_approve": True})
        self.assertTrue(handle.triggered)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        invitation.refresh_from_db()
        self.assertFalse(invitation.auto_approve)

    def test_changes_start_by_locking_the_invitation(self):
        self.client.force_authenticate(user=self.project_manager)
        cancel_url = factories.GroupInvitationBaseFactory.get_url(
            self.project_group_invitation, "cancel"
        )
        for change in (
            lambda: self.client.patch(self.url, {"custom_text": "Welcome"}),
            lambda: self.client.post(cancel_url),
        ):
            with capture_row_locks() as locks:
                response = change()
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            assert_lock_order(locks, [models.GroupInvitation], prefix=True)

    def _move_project_to_another_organization(self):
        """The project of the invitation moves, and its manager stays."""
        new_customer = structure_factories.CustomerFactory()
        move_project(self.project, new_customer, preserve_permissions=True)
        new_customer.add_user(self.project_manager, CustomerRole.OWNER)
        self.client.force_authenticate(user=self.project_manager)
        return new_customer

    def test_edit_after_a_move_does_not_reach_the_former_organization(self):
        invitation = self.project_group_invitation
        old_customer = invitation.customer
        secret = structure_factories.ProjectFactory(
            customer=old_customer, name="Secret"
        )
        new_customer = self._move_project_to_another_organization()
        response = self.client.patch(
            self.url,
            {
                "auto_create_project": True,
                "auto_approve": True,
                "project_name_template": "Secret",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertEqual(invitation.customer, new_customer)
        self.client.force_authenticate(user=self.user)
        response = self.client.post(self.url + "submit_request/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["project_created"])
        self.assertFalse(has_user(secret, self.user))
        self.assertEqual(old_customer.projects.count(), 1)

    def test_invitation_creates_no_projects_after_a_move(self):
        invitation = self.project_group_invitation
        invitation.auto_create_project = True
        invitation.auto_approve = True
        invitation.save()
        request = factories.PermissionRequestFactory(
            invitation=invitation, created_by=self.user
        )
        request.submit()
        self._move_project_to_another_organization()
        with self.assertRaises(ValidationError):
            request.approve(self.staff)
        self.client.force_authenticate(user=structure_factories.UserFactory())
        response = self.client.post(self.url + "submit_request/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_edit_does_not_revive_invitation_canceled_meanwhile(self):
        invitation = self.project_group_invitation

        def cancel():
            models.GroupInvitation.objects.filter(pk=invitation.pk).update(
                is_active=False
            )

        self.client.force_authenticate(user=self.project_manager)
        with inject_before_lock(models.GroupInvitation, cancel):
            response = self.client.patch(self.url, {"custom_text": "Welcome"})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # The refusal rolls the simulated cancellation back too, so there is only
        # the edit left to look at.
        invitation.refresh_from_db()
        self.assertNotEqual(invitation.custom_text, "Welcome")

    def test_edit_cannot_leave_created_projects_without_a_fitting_role(self):
        invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            project_role=ProjectRole.MANAGER,
            auto_create_project=True,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.patch(
            factories.GroupInvitationBaseFactory.get_url(invitation),
            {"project_role": None},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_role", response.data)

    def test_command_lists_invitations_their_authors_may_not_create(self):
        def listed():
            out = StringIO()
            call_command("list_group_invitations_to_review", stdout=out)
            return out.getvalue()

        models.GroupInvitation.objects.exclude(
            pk=self.project_group_invitation.pk
        ).delete()
        invitation = self.project_group_invitation
        invitation.created_by = self.project_manager
        invitation.save()
        self.assertIn("0 invitation(s)", listed())
        invitation.auto_create_project = True
        invitation.save()
        self.assertIn(invitation.uuid.hex, listed())
        invitation.created_by = self.customer_owner
        invitation.save()
        self.assertIn("0 invitation(s)", listed())

        # Moved to another organization, which its author has no rights in.
        invitation.customer = structure_factories.CustomerFactory()
        invitation.save()
        self.assertIn("moved", listed())

    def test_command_judges_whoever_edited_an_invitation(self):
        invitation = self.project_group_invitation
        invitation.created_by = self.customer_owner
        invitation.save()
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.patch(self.url, {"custom_text": "Welcome"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        models.GroupInvitation.objects.filter(pk=invitation.pk).update(
            auto_create_project=True
        )
        out = StringIO()
        call_command("list_group_invitations_to_review", stdout=out)
        self.assertIn(self.project_manager.username, self._listed_line(out, invitation))
        # Older events name only the scope, and the one before the edit.
        event = Event.objects.get(event_type=EventType.USER_GROUP_INVITATION_UPDATED)
        del event.context["invitation_uuid"]
        event.save()
        for scope in (self.project, structure_factories.ProjectFactory()):
            event.context["scope_uuid"] = scope.uuid.hex
            event.save()
            out = StringIO()
            call_command("list_group_invitations_to_review", stdout=out)
            self.assertIn(
                self.project_manager.username, self._listed_line(out, invitation)
            )
        # Edited again since: nothing ties the event to the invitation any more.
        models.GroupInvitation.objects.filter(pk=invitation.pk).update(
            modified=timezone.now() + timedelta(days=1)
        )
        out = StringIO()
        call_command("list_group_invitations_to_review", stdout=out)
        older = out.getvalue().split("1 older edit(s)")[1]
        self.assertIn(self.project_manager.username, older)

    def _listed_line(self, out, invitation):
        [line] = [
            line
            for line in out.getvalue().splitlines()
            if line.startswith(invitation.uuid.hex)
        ]
        return line


class RequestedProjectNameTest(BaseGroupInvitationTest):
    """Whoever submits a request gets no role in a project by naming it."""

    def setUp(self):
        super().setUp()
        self.invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=ProjectRole.MANAGER,
            auto_create_project=True,
            auto_approve=True,
            allow_custom_project_details=True,
            allow_multiple_requests=True,
        )
        self.client.force_authenticate(user=self.user)

    def _submit(self, **payload):
        return self.client.post(
            factories.GroupInvitationBaseFactory.get_url(
                self.invitation, "submit_request"
            ),
            payload,
        )

    def _assert_refused(self, response):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_name", response.data)
        self.assertFalse(has_user(self.project, self.user))
        self.assertFalse(
            models.PermissionRequest.objects.filter(created_by=self.user).exists()
        )

    def test_name_of_existing_project_is_refused(self):
        self._assert_refused(self._submit(project_name=self.project.name))

    def test_name_of_existing_project_is_refused_without_auto_approval(self):
        self.invitation.auto_approve = False
        self.invitation.save()
        self._assert_refused(self._submit(project_name=self.project.name))

    def test_member_cannot_raise_their_role_by_naming_the_project(self):
        self.project.add_user(self.user, ProjectRole.ADMIN)
        response = self._submit(project_name=self.project.name)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_name", response.data)
        self.assertFalse(has_user(self.project, self.user, ProjectRole.MANAGER))

    def _use_template(self, template, name):
        self.invitation.project_name_template = template
        self.invitation.save()
        self.project.name = name
        self.project.save()

    def test_requester_does_not_join_project_that_has_their_name(self):
        for template, name in (
            ("{full_name}", self.user.get_full_name()),
            ("{email}", self.user.email),
            ("{username}", self.user.username),
            ("", self.user.username),
        ):
            with self.subTest(template=template):
                self._use_template(template, name)
                response = self._submit()
                self.assertEqual(
                    response.status_code, status.HTTP_200_OK, response.data
                )
                self.assertFalse(has_user(self.project, self.user))
                self.assertTrue(response.data["project_created"])
                created = structure_models.Project.objects.get(
                    uuid=response.data["project_uuid"]
                )
                self.assertNotEqual(created.name, name)
                self.assertTrue(created.name.startswith(name))
                self.assertTrue(has_user(created, self.user, ProjectRole.MANAGER))
                # Another request would lead to it.
                created.delete()

    def test_people_with_the_same_full_name_get_their_own_projects(self):
        self._use_template("{full_name}", "Unrelated")
        projects = set()
        for username in ("jsmith", "john.smith"):
            user = structure_factories.UserFactory(
                username=username, first_name="John", last_name="Smith"
            )
            self.client.force_authenticate(user=user)
            response = self._submit()
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            projects.add(
                structure_models.Project.objects.get(
                    uuid=response.data["project_uuid"]
                ).name
            )
        self.assertEqual(projects, {"John Smith", "John Smith (john.smith)"})

    def test_everyone_joins_the_project_of_a_fixed_name(self):
        self._use_template("Course", "Course")
        response = self._submit()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["project_created"])
        self.assertTrue(has_user(self.project, self.user, ProjectRole.MANAGER))

    def test_repeated_requests_lead_to_the_same_project(self):
        self._use_template("", self.user.username)
        first = self._submit()
        second = self._submit()
        self.assertTrue(first.data["project_created"])
        self.assertFalse(second.data["project_created"])
        self.assertEqual(first.data["project_uuid"], second.data["project_uuid"])

    def test_request_is_approved_once(self):
        permission_request = factories.PermissionRequestFactory(
            invitation=self.invitation, created_by=self.user
        )
        permission_request.submit()
        stale = models.PermissionRequest.objects.get(pk=permission_request.pk)
        with capture_row_locks() as captured:
            permission_request.approve(self.staff)
        assert_lock_order(captured, [models.PermissionRequest], prefix=True)
        with self.assertRaises(ValidationError):
            stale.approve(self.staff)

    def test_unusable_template_falls_back_to_the_username(self):
        for template in ("{}", "}", "{0}"):
            self.invitation.project_name_template = template
            self.assertEqual(
                self.invitation.resolve_project_name(self.user), self.user.username
            )

    def test_unusable_template_does_not_open_a_project_named_like_the_user(self):
        self._use_template("Course}", self.user.username)
        self._submit()
        self.assertFalse(has_user(self.project, self.user, ProjectRole.MANAGER))

    def test_unusable_template_is_refused(self):
        self.client.force_authenticate(user=self.staff)
        for template in ("Course}", "{", "{}"):
            with self.subTest(template):
                response = self.client.patch(
                    factories.GroupInvitationBaseFactory.get_url(self.invitation),
                    {"project_name_template": template},
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("project_name_template", response.data)

    def test_long_name_is_shortened_to_fit(self):
        name = "x" * 500
        structure_factories.ProjectFactory(customer=self.customer, name=name)
        permission_request = factories.PermissionRequestFactory(
            invitation=self.invitation, created_by=self.user
        )
        _, free = permission_request._own_project(name)
        self.assertEqual(len(free), 500)
        self.assertIn(self.user.username, free)

    def test_project_created_meanwhile_is_not_joined(self):
        def create_project():
            structure_factories.ProjectFactory(customer=self.customer, name="Unused")

        with inject_before_lock(structure_models.Customer, create_project) as handle:
            response = self._submit(project_name="Unused")
        self.assertTrue(handle.triggered)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("project_name", response.data)
        self.assertFalse(
            models.PermissionRequest.objects.filter(created_by=self.user).exists()
        )

    def test_unused_name_creates_project(self):
        response = self._submit(project_name="Unused")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["project_created"])
        # Naming it again gives the same user nothing new.
        response = self._submit(project_name="Unused")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(response.data["project_created"])

    def test_pending_request_naming_existing_project_is_not_approved(self):
        permission_request = factories.PermissionRequestFactory(
            invitation=self.invitation,
            created_by=self.user,
            project_name=self.project.name,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.PermissionRequestFactory.get_url(permission_request, "approve")
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(has_user(self.project, self.user))
        permission_request.refresh_from_db()
        self.assertEqual(permission_request.state, ReviewStates.PENDING)


@ddt
class ReviewOnceTest(APITestCase):
    """A request is reviewed once, also when two reviews meet."""

    ACTIONS = {
        "approve": ReviewStates.APPROVED,
        "reject": ReviewStates.REJECTED,
        "cancel": ReviewStates.CANCELED,
    }

    def setUp(self):
        self.request = factories.PermissionRequestFactory(state=ReviewStates.PENDING)
        self.staff = structure_factories.UserFactory(is_staff=True)

    def _review(self, request, action):
        args = [] if action == "cancel" else [self.staff]
        getattr(request, action)(*args)

    @data(*itertools.product(ACTIONS, repeat=2))
    def test_second_review_is_refused(self, actions):
        first, second = actions
        stale = models.PermissionRequest.objects.get(pk=self.request.pk)
        self._review(self.request, first)
        with (
            mock.patch(
                "waldur_core.users.tasks.send_mail_notification_about_permission_request_has_been_rejected.delay"
            ) as send_mail,
            self.captureOnCommitCallbacks(execute=True),
            self.assertRaises(ValidationError),
        ):
            self._review(stale, second)
        send_mail.assert_not_called()
        self.request.refresh_from_db()
        self.assertEqual(self.request.state, self.ACTIONS[first])

    @data("approve", "reject", "cancel_request")
    def test_request_approved_meanwhile_answers_400(self, action):
        self.client.force_authenticate(self.staff)
        url = factories.PermissionRequestFactory.get_url(self.request, action)
        rows = models.PermissionRequest.objects.filter(pk=self.request.pk)
        with inject_before_lock(
            models.PermissionRequest,
            lambda: rows.update(state=ReviewStates.APPROVED),
        ):
            response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_draft_can_be_canceled(self):
        request = factories.PermissionRequestFactory(state=ReviewStates.DRAFT)
        request.cancel()
        request.refresh_from_db()
        self.assertEqual(request.state, ReviewStates.CANCELED)
