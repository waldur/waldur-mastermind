import datetime
from datetime import timedelta
from typing import Any, cast
from unittest import mock
from uuid import uuid4

import httpx
import jwt
import respx
from ddt import data, ddt
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.core.cache import cache
from django.db import connection
from django.template.loader import render_to_string
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from django.utils.formats import date_format
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import models as core_models
from waldur_core.core.enums import ReviewStates
from waldur_core.core.tests.helpers import (
    create_pat,
    override_waldur_core_settings,
    present,
)
from waldur_core.logging import models as logging_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import (
    CallRole,
    CustomerRole,
    ProjectRole,
    ProposalRole,
)
from waldur_core.permissions.models import (
    CustomerRoleConcealment,
    Role,
    RoleAvailability,
)
from waldur_core.permissions.serializers import clone_role_for_customer
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users import models, tasks
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories
from waldur_core.users.utils import (
    get_invitation_context,
    get_invitation_link,
    get_invitation_token,
)
from waldur_core.users.views import InvitationViewSet
from waldur_mastermind.proposal.tests.factories import CallFactory, ProposalFactory


class InvitationFieldValidationTest(test.APITestCase):
    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer = structure_factories.CustomerFactory()
        self.customer_owner = structure_factories.UserFactory()
        self.customer.add_user(self.customer_owner, CustomerRole.OWNER)

        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVITATIONS)

    def test_extra_invitation_text_within_limit(self):
        """Test that extra_invitation_text with 2000 characters or less is valid"""
        self.client.force_authenticate(user=self.staff)

        valid_text = "a" * 2000  # Exactly 2000 characters
        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
            "extra_invitation_text": valid_text,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the text was saved correctly
        invitation = models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.extra_invitation_text, valid_text)

    def test_extra_invitation_text_exceeds_limit(self):
        """Test that extra_invitation_text with more than 2000 characters is invalid"""
        self.client.force_authenticate(user=self.staff)

        invalid_text = "a" * 2001  # 2001 characters - exceeds limit
        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
            "extra_invitation_text": invalid_text,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("extra_invitation_text", response.data)

    def test_extra_invitation_text_empty_is_valid(self):
        """Test that empty extra_invitation_text is valid"""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
            "extra_invitation_text": "",
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the text was saved correctly
        invitation = models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.extra_invitation_text, "")

    def test_extra_invitation_text_omitted_is_valid(self):
        """Test that omitting extra_invitation_text is valid (defaults to empty)"""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Verify the text defaults to empty
        invitation = models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.extra_invitation_text, "")


class BaseInvitationTest(test.APITestCase):
    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        ProjectRole.ADMIN.add_permission(PermissionEnum.LIST_PROJECTS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_PROJECTS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_PROJECTS)

        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVITATIONS)
        ProjectRole.ADMIN.add_permission(PermissionEnum.LIST_INVITATIONS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_INVITATIONS)

        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer_owner = structure_factories.UserFactory()
        self.project_admin = structure_factories.UserFactory()
        self.project_manager = structure_factories.UserFactory()
        self.user = structure_factories.UserFactory()

        self.customer = structure_factories.CustomerFactory()
        self.second_customer = structure_factories.CustomerFactory()
        self.customer.add_user(self.customer_owner, CustomerRole.OWNER)

        self.extra_invitation_text = "invitation text"
        self.customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            extra_invitation_text=self.extra_invitation_text,
        )

        self.project = structure_factories.ProjectFactory(customer=self.customer)
        self.project.add_user(self.project_admin, ProjectRole.ADMIN)
        self.project.add_user(self.project_manager, ProjectRole.MANAGER)

        self.project_invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
        )


class InvitationDuplicateCheckTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(user=self.staff)
        self.check_duplicates_url = factories.InvitationBaseFactory.get_list_url(
            action="check-duplicates"
        )

    def test_returns_duplicates_for_pending_invitations(self):
        invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email="dup@example.com",
            state=InvitationState.PENDING,
        )
        payload = {
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "invitations": [
                {"email": "Dup@example.com", "role": CustomerRole.OWNER.uuid.hex},
                {"email": "unique@example.com", "role": CustomerRole.OWNER.uuid.hex},
                {"email": "dup@example.com", "role": CustomerRole.OWNER.uuid.hex},
            ],
        }

        response = self.client.post(self.check_duplicates_url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "duplicates": [
                    {
                        "email": "Dup@example.com",
                        "role": CustomerRole.OWNER.uuid.hex,
                        "existing_invitation_uuid": str(invitation.uuid),
                    }
                ],
                "existing_roles": [],
            },
        )

    def test_does_not_return_duplicates_for_other_scope_or_role(self):
        factories.CustomerInvitationFactory(
            scope=self.second_customer,
            role=CustomerRole.OWNER,
            email="dup@example.com",
            state=InvitationState.PENDING,
        )
        factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email="roledup@example.com",
            state=InvitationState.PENDING,
        )
        payload = {
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "invitations": [
                {"email": "dup@example.com", "role": CustomerRole.OWNER.uuid.hex},
                {"email": "roledup@example.com", "role": CustomerRole.SUPPORT.uuid.hex},
            ],
        }

        response = self.client.post(self.check_duplicates_url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"duplicates": [], "existing_roles": []})

    def test_returns_duplicates_within_request(self):
        payload = {
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "invitations": [
                {"email": "dup@example.com", "role": CustomerRole.OWNER.uuid.hex},
                {"email": "dup@example.com", "role": CustomerRole.OWNER.uuid.hex},
            ],
        }

        response = self.client.post(self.check_duplicates_url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            {
                "duplicates": [
                    {
                        "email": "dup@example.com",
                        "role": CustomerRole.OWNER.uuid.hex,
                        "existing_invitation_uuid": None,
                    }
                ],
                "existing_roles": [],
            },
        )

    def check_project_duplicates(self, email, role):
        payload = {
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "invitations": [{"email": email, "role": role.uuid.hex}],
        }
        response = self.client.post(self.check_duplicates_url, data=payload)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["existing_roles"]

    def test_returns_existing_role_when_user_has_same_role_in_scope(self):
        existing_roles = self.check_project_duplicates(
            self.project_admin.email, ProjectRole.ADMIN
        )

        self.assertEqual(
            existing_roles,
            [
                {
                    "email": self.project_admin.email,
                    "role": ProjectRole.ADMIN.uuid.hex,
                    "existing_role": ProjectRole.ADMIN.uuid.hex,
                    "existing_role_name": ProjectRole.ADMIN.name,
                    "existing_role_description": ProjectRole.ADMIN.description,
                    "is_same_role": True,
                }
            ],
        )

    def test_returns_existing_role_when_user_has_different_role_in_scope(self):
        existing_roles = self.check_project_duplicates(
            self.project_admin.email, ProjectRole.MANAGER
        )

        self.assertEqual(
            existing_roles,
            [
                {
                    "email": self.project_admin.email,
                    "role": ProjectRole.MANAGER.uuid.hex,
                    "existing_role": ProjectRole.ADMIN.uuid.hex,
                    "existing_role_name": ProjectRole.ADMIN.name,
                    "existing_role_description": ProjectRole.ADMIN.description,
                    "is_same_role": False,
                }
            ],
        )

    def test_does_not_return_existing_roles_for_user_without_role_in_scope(self):
        self.assertEqual(
            self.check_project_duplicates(self.user.email, ProjectRole.ADMIN), []
        )

    def test_matches_existing_roles_by_email_case_insensitively(self):
        existing_roles = self.check_project_duplicates(
            self.project_admin.email.upper(), ProjectRole.ADMIN
        )

        self.assertEqual(len(existing_roles), 1)
        self.assertEqual(existing_roles[0]["email"], self.project_admin.email.upper())
        self.assertTrue(existing_roles[0]["is_same_role"])

    def test_ignores_revoked_roles(self):
        self.project.add_user(self.user, ProjectRole.MANAGER)
        get_permissions(self.project, self.user).update(is_active=False)

        self.assertEqual(
            self.check_project_duplicates(self.user.email, ProjectRole.ADMIN), []
        )

    def test_reports_every_user_sharing_the_same_email(self):
        # User.email carries no unique constraint, so an email may resolve to
        # several accounts, each with its own role in the scope.
        namesake = structure_factories.UserFactory(email=self.project_admin.email)
        self.project.add_user(namesake, ProjectRole.MANAGER)

        existing_roles = self.check_project_duplicates(
            self.project_admin.email, ProjectRole.ADMIN
        )

        # Ordered by role name across both accounts, not by whatever order the
        # database returned the users in.
        self.assertEqual(
            [item["existing_role_name"] for item in existing_roles],
            [ProjectRole.ADMIN.name, ProjectRole.MANAGER.name],
        )

    def test_reports_each_case_variant_of_the_same_email(self):
        payload = {
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "invitations": [
                {
                    "email": self.project_admin.email.upper(),
                    "role": ProjectRole.ADMIN.uuid.hex,
                },
                {
                    "email": self.project_admin.email,
                    "role": ProjectRole.ADMIN.uuid.hex,
                },
            ],
        }

        response = self.client.post(self.check_duplicates_url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Both rows are reported with their own spelling, so a caller matching
        # entries back to rows by email flags both of them.
        self.assertEqual(
            [item["email"] for item in response.data["existing_roles"]],
            [self.project_admin.email.upper(), self.project_admin.email],
        )

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_reports_existing_roles_when_multiple_roles_are_disabled(self):
        self.assertEqual(
            self.check_project_duplicates(
                self.project_admin.email, ProjectRole.MANAGER
            ),
            self.expected_different_role_entry(),
        )

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=False)
    def test_reports_existing_roles_when_multiple_roles_are_allowed(self):
        self.assertEqual(
            self.check_project_duplicates(
                self.project_admin.email, ProjectRole.MANAGER
            ),
            self.expected_different_role_entry(),
        )

    def expected_different_role_entry(self):
        return [
            {
                "email": self.project_admin.email,
                "role": ProjectRole.MANAGER.uuid.hex,
                "existing_role": ProjectRole.ADMIN.uuid.hex,
                "existing_role_name": ProjectRole.ADMIN.name,
                "existing_role_description": ProjectRole.ADMIN.description,
                "is_same_role": False,
            }
        ]


@ddt
class InvitationRetrieveTest(BaseInvitationTest):
    def test_unauthorized_user_can_not_list_invitations(self):
        self.project_invitation
        self.client.force_authenticate(user=self.user)
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    @data("staff", "customer_owner")
    def test_authorized_user_can_retrieve_project_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(
            factories.ProjectInvitationFactory.get_url(self.project_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        #  test list
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_project_manager_can_retrieve_project_invitation(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.project_manager)
        response = self.client.get(
            factories.ProjectInvitationFactory.get_url(self.project_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        #  test list
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(
            response.data[0]["execution_state"],
            models.Invitation.ExecutionState.SCHEDULED,
        )

    def test_unauthorized_user_cannot_retrieve_project_invitation(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get(
            factories.ProjectInvitationFactory.get_url(self.project_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        #  test list
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    @data("staff", "customer_owner")
    def test_authorized_user_can_retrieve_customer_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(
            factories.CustomerInvitationFactory.get_url(self.customer_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("project_admin", "project_manager", "user")
    def test_unauthorized_user_cannot_retrieve_customer_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.get(
            factories.CustomerInvitationFactory.get_url(self.customer_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_filtering_by_customer_uuid_includes_project_invitations_for_that_customer_too(
        self,
    ):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url(),
            {"customer_uuid": self.customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)

    def test_filtering_by_customer_url_includes_project_invitations_for_that_customer_too(
        self,
    ):
        self.client.force_authenticate(user=self.staff)
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url(),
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
            factories.InvitationBaseFactory.get_list_url(),
            {"customer_uuid": other_customer.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)


class RetrievePendingInvitationDetailsTest(BaseInvitationTest):
    def get_details(self, user, invitation):
        self.client.force_authenticate(user=user)
        return self.client.get(
            factories.CustomerInvitationFactory.get_url(invitation, action="details")
        )

    def test_if_user_has_civil_number_only_matching_invitation_is_shown(self):
        customer_invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            civil_number="123456789",
        )
        self.user.civil_number = "123456789"
        self.user.save()
        response = self.get_details(self.user, customer_invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_customer_uuid_exists_in_response(self):
        customer_invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
        )
        response = self.get_details(self.user, customer_invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(str(response.data["customer_uuid"]), self.customer.uuid.hex)

    def test_if_user_has_civil_number_non_matching_invitation_is_concealed(self):
        customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            civil_number="123456789",
        )
        response = self.get_details(self.user, customer_invitation)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_if_email_validation_is_enabled_matching_invitation_is_shown(
        self,
    ):
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email=self.user.email
        )
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_if_email_validation_is_enabled_non_matching_invitation_is_concealed(
        self,
    ):
        invitation = factories.CustomerInvitationFactory(created_by=self.customer_owner)
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=False)
    def test_if_email_validation_is_disabled_non_matching_invitation_is_shown(
        self,
    ):
        invitation = factories.CustomerInvitationFactory(created_by=self.customer_owner)
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_user_can_fetch_expired_invitation_details_with_matching_email(self):
        invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.EXPIRED,
        )
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["state"], InvitationState.EXPIRED)

    def test_user_can_fetch_canceled_invitation_details_with_matching_email(self):
        invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.CANCELED,
        )
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["state"], InvitationState.CANCELED)

    def test_user_cannot_fetch_accepted_invitation_details(self):
        invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.ACCEPTED,
        )
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_user_cannot_fetch_expired_invitation_with_non_matching_email(self):
        invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            email="different@example.com",
            state=InvitationState.EXPIRED,
        )
        response = self.get_details(self.user, invitation)
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class InvitationRetrieveByEmailTest(BaseInvitationTest):
    def get_list(self, user):
        self.client.force_authenticate(user=user)
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def test_user_can_fetch_pending_invitations_with_matching_email(self):
        pending_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.PENDING,
        )
        pending_project_invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            email=self.user.email,
            state=InvitationState.PENDING_PROJECT,
        )

        response_data = self.get_list(self.user)
        invitation_uuids = [inv["uuid"] for inv in response_data]
        self.assertIn(str(pending_invitation.uuid), invitation_uuids)
        self.assertIn(str(pending_project_invitation.uuid), invitation_uuids)

        # Verify the invitation details
        invitation_data = next(
            inv for inv in response_data if inv["uuid"] == str(pending_invitation.uuid)
        )
        self.assertEqual(invitation_data["email"], self.user.email)
        self.assertEqual(invitation_data["state"], InvitationState.PENDING)

        project_invitation_data = next(
            inv
            for inv in response_data
            if inv["uuid"] == str(pending_project_invitation.uuid)
        )
        self.assertEqual(project_invitation_data["email"], self.user.email)
        self.assertEqual(
            project_invitation_data["state"], InvitationState.PENDING_PROJECT
        )

    def test_user_cannot_fetch_invitation_with_different_email(self):
        different_email_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email="different@example.com",
            state=InvitationState.PENDING,
        )

        response_data = self.get_list(self.user)

        invitation_uuids = [inv["uuid"] for inv in response_data]
        self.assertNotIn(str(different_email_invitation.uuid), invitation_uuids)

    def test_user_can_fetch_invitation_with_case_insensitive_email_match(self):
        uppercase_email_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email.upper(),
            state=InvitationState.PENDING,
        )

        response_data = self.get_list(self.user)

        # Should include invitation with case-insensitive email match
        invitation_uuids = [inv["uuid"] for inv in response_data]
        self.assertIn(str(uppercase_email_invitation.uuid), invitation_uuids)

    def test_user_cannot_fetch_non_pending_invitation_with_matching_email(self):
        accepted_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.ACCEPTED,
        )

        response_data = self.get_list(self.user)

        # Should not include non-pending invitations
        invitation_uuids = [inv["uuid"] for inv in response_data]
        self.assertNotIn(str(accepted_invitation.uuid), invitation_uuids)

    def test_user_cannot_send_pending_invitation_with_matching_email(self):
        pending_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.PENDING,
        )

        self.client.force_authenticate(user=self.user)
        url = factories.InvitationBaseFactory.get_url(pending_invitation, action="send")

        response = self.client.post(url)
        self.assertIn(response.status_code, [status.HTTP_404_NOT_FOUND])

    def test_user_cannot_cancel_pending_invitation_with_matching_email(self):
        pending_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email=self.user.email,
            state=InvitationState.PENDING,
        )

        self.client.force_authenticate(user=self.user)
        url = factories.InvitationBaseFactory.get_url(
            pending_invitation, action="cancel"
        )

        response = self.client.post(url)
        self.assertIn(response.status_code, [status.HTTP_404_NOT_FOUND])

        pending_invitation.refresh_from_db()
        self.assertEqual(pending_invitation.state, InvitationState.PENDING)


@ddt
class InvitationCreateTest(BaseInvitationTest):
    @data("staff", "customer_owner")
    def test_authorized_user_can_create_project_admin_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation,
            role=ProjectRole.ADMIN,
        )
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @data("staff", "customer_owner")
    def test_authorized_user_can_create_project_manager_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation, role=ProjectRole.MANAGER
        )
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def create_with_civil_number(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        payload["civil_number"] = "123456789"
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return models.Invitation.objects.get(uuid=response.data["uuid"])

    @override_config(INVITATION_ALLOWED_FIELDS=["full_name", "civil_number"])
    def test_civil_number_is_saved_when_it_is_allowed(self):
        self.assertEqual(self.create_with_civil_number().civil_number, "123456789")

    def test_civil_number_is_ignored_by_default(self):
        self.assertEqual(self.create_with_civil_number().civil_number, "")

    def test_owner_can_create_project_manager_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation, role=ProjectRole.MANAGER
        )
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_cannot_create_project_manager_invitation_when_limit_reached(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation, role=ProjectRole.MANAGER
        )

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["non_field_errors"][0],
            "Project already has an active project manager.",
        )

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_can_create_project_admin_invitation_when_limit_reached(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation, role=ProjectRole.ADMIN
        )

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_can_create_project_manager_invitation_when_project_has_no_manager(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        project = structure_factories.ProjectFactory(customer=self.customer)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_project_invitation_payload(
            factories.ProjectInvitationFactory.build(scope=project),
            role=ProjectRole.MANAGER,
        )

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_project_admin_cannot_create_project_invitation(self):
        self.client.force_authenticate(user=self.project_admin)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation filtering prevents them from seeing it
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            response.data,
            {"detail": "Not found."},
        )

    def test_unauthorized_user_cannot_create_project_invitation(self):
        self.client.force_authenticate(user=self.user)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data("staff", "customer_owner")
    def test_authorized_user_can_create_customer_owner_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_owner_can_not_create_customer_owner_invitation(
        self,
    ):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation filtering prevents them from seeing it
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "customer_owner")
    def test_user_which_created_invitation_is_stored_in_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        invitation = models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.created_by, getattr(self, user))

    @data("project_admin", "project_manager")
    def test_unauthorized_user_cannot_create_customer_owner_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data(
        "user",
    )
    def test_user_without_access_cannot_create_customer_owner_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data(
        "project_manager",
    )
    def test_user_can_create_project_invitation(self, user):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_user_cannot_create_project_invitation_if_he_is_manager_in_another_project(
        self,
    ):
        user = self.project_admin
        another_project = structure_factories.ProjectFactory()
        another_project.add_user(user, ProjectRole.MANAGER)
        self.client.force_authenticate(user=user)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_cannot_create_invitation_without_scope(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        payload.pop("scope")

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {"scope": ["This field is required."]})

    def test_user_cannot_create_project_invitation_without_role(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        payload.pop("role")

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {"role": ["This field is required."]})

    def test_user_cannot_create_duplicate_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        existing = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            email="dup@example.com",
            state=InvitationState.PENDING,
        )
        payload = {
            "email": existing.email,
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_user_cannot_create_customer_invitation_without_role(self):
        self.client.force_authenticate(user=self.staff)
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        payload.pop("role")

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, {"role": ["This field is required."]})

    def test_user_can_create_invitation_for_existing_user(self):
        self.client.force_authenticate(user=self.staff)
        email = "test@example.com"
        structure_factories.UserFactory(email=email)
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        payload["email"] = email

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    @override_waldur_core_settings(ONLY_STAFF_CAN_INVITE_USERS=True)
    def test_if_only_staff_can_create_invitation_then_owner_creates_invitation_request(
        self,
    ):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        invitation = models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertEqual(invitation.state, InvitationState.REQUESTED)

    @data("customer_owner", "staff")
    def test_staff_and_owner_can_pass_extra_invitation_text(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_customer_invitation_payload(self.customer_invitation)
        payload["extra_invitation_text"] = self.extra_invitation_text
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.data["extra_invitation_text"], self.extra_invitation_text
        )

    @data("project_manager")
    def test_manager_can_pass_extra_invitation_text(self, user):
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        payload = self._get_valid_project_invitation_payload(self.project_invitation)
        payload["extra_invitation_text"] = self.extra_invitation_text
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            response.data["extra_invitation_text"], self.extra_invitation_text
        )

    def test_state_is_pending_project_if_project_has_start_date(self):
        self.client.force_authenticate(user=self.staff)
        present(self.project_invitation.scope).start_date = (
            datetime.date.today() + datetime.timedelta(weeks=1)
        )
        present(self.project_invitation.scope).save()
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation,
            role=ProjectRole.ADMIN,
        )
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["state"], InvitationState.PENDING_PROJECT)

    def test_organisation_can_send_invitation_before_project_start(self):
        self.client.force_authenticate(user=self.staff)
        project = self.project_invitation.scope
        assert project is not None
        project.customer.allow_project_invitations_before_start = True
        project.customer.save(update_fields=["allow_project_invitations_before_start"])
        project.start_date = datetime.date.today() + datetime.timedelta(weeks=1)
        project.save(update_fields=["start_date"])
        payload = self._get_valid_project_invitation_payload(
            self.project_invitation,
            role=ProjectRole.ADMIN,
        )
        with mock.patch("waldur_core.users.tasks.process_invitation.delay") as send:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    factories.InvitationBaseFactory.get_list_url(), data=payload
                )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(response.data["state"], InvitationState.PENDING)
        send.assert_called_once()

    def test_proposal_creator_can_create_invitation(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        proposal = ProposalFactory()
        proposal.add_user(proposal.created_by, ProposalRole.MANAGER)
        scope = ProposalFactory.get_url(proposal)
        self.client.force_authenticate(user=proposal.created_by)
        payload = self._get_valid_proposal_invitation_payload(scope)
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    # Helper methods
    def _get_valid_project_invitation_payload(
        self, invitation: models.Invitation | None = None, role: Role | None = None
    ):
        invitation = invitation or factories.ProjectInvitationFactory.build()
        email = f"invite-{uuid4().hex}@example.com"
        role = role or ProjectRole.ADMIN
        return {
            "email": email,
            "scope": structure_factories.ProjectFactory.get_url(invitation.scope),
            "role": role.uuid.hex,
        }

    def _get_valid_customer_invitation_payload(
        self, invitation: models.Invitation | None = None, role: Role | None = None
    ):
        invitation = invitation or factories.CustomerInvitationFactory.build()
        email = f"invite-{uuid4().hex}@example.com"
        role = role or CustomerRole.OWNER
        return {
            "email": email,
            "scope": structure_factories.CustomerFactory.get_url(invitation.scope),
            "role": role.uuid.hex,
        }

    def _get_valid_proposal_invitation_payload(self, scope):
        email = "john@doe.com"
        role = ProposalRole.MEMBER
        return {
            "email": email,
            "scope": scope,
            "role": role.uuid.hex,
        }


class InvitationReminderTest(BaseInvitationTest):
    @override_config(HOMEPORT_URL="TEST")
    def test_send_reminder_for_pending_invitations(self):
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")

        with self.settings(WALDUR_CORE=waldur_section):
            factories.ProjectInvitationFactory(
                created=timezone.now()
                - waldur_section["INVITATION_LIFETIME"]
                + timedelta(days=1),
                created_by=self.project_admin,
            )
            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue("REMINDER" in mail.outbox[0].subject)
        expected_sender = self.project_admin.full_name
        self.assertIn(expected_sender, mail.outbox[0].body)
        self.assertNotIn(self.project_admin.email, mail.outbox[0].body)

    @override_config(HOMEPORT_URL="TEST")
    def test_send_reminder_uses_username_when_inviter_has_no_full_name(self):
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")

        inviter = structure_factories.UserFactory(
            first_name="",
            last_name="",
            username="svc_inviter_01",
            email="",
        )

        with self.settings(WALDUR_CORE=waldur_section):
            factories.ProjectInvitationFactory(
                created=timezone.now()
                - waldur_section["INVITATION_LIFETIME"]
                + timedelta(days=1),
                created_by=inviter,
            )
            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("svc_inviter_01", mail.outbox[0].body)
        self.assertNotIn("inviter-not-in-body@example.com", mail.outbox[0].body)

    @override_config(HOMEPORT_URL="TEST")
    def test_send_reminder_uses_email_when_inviter_has_no_full_name(self):
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")

        inviter = structure_factories.UserFactory(
            first_name="",
            last_name="",
            username="svc_inviter_01",
            email="inviter-in-body@example.com",
        )

        with self.settings(WALDUR_CORE=waldur_section):
            factories.ProjectInvitationFactory(
                created=timezone.now()
                - waldur_section["INVITATION_LIFETIME"]
                + timedelta(days=1),
                created_by=inviter,
            )
            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 1)
        self.assertNotIn("svc_inviter_01", mail.outbox[0].body)
        self.assertIn("inviter-in-body@example.com", mail.outbox[0].body)

    @freeze_time("2025-02-07")
    @override_config(HOMEPORT_URL="TEST")
    def test_send_reminder_uses_project_start_date(self):
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(days=7)
        waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")

        self.project.start_date = datetime.date(2025, 2, 1)
        self.project.save()

        with self.settings(WALDUR_CORE=waldur_section):
            factories.ProjectInvitationFactory(
                scope=self.project,
                state=InvitationState.PENDING,
                created=timezone.now() - timedelta(days=40),
                created_by=self.project_admin,
            )
            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue("REMINDER" in mail.outbox[0].subject)

    @override_config(HOMEPORT_URL="TEST")
    def test_send_reminder_skips_soft_deleted_project_invitation(self):
        """Pending invites for terminated projects must not get reminder emails."""
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")

        with self.settings(WALDUR_CORE=waldur_section):
            factories.ProjectInvitationFactory(
                scope=self.project,
                created=timezone.now()
                - waldur_section["INVITATION_LIFETIME"]
                + timedelta(days=1),
                created_by=self.project_admin,
            )
            self.project.delete()
            self.assertTrue(self.project.is_removed)

            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 0)


@override_config(HOMEPORT_URL="TEST")
class InvitationReminderTimingTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.waldur_section = settings.WALDUR_CORE.copy()
        self.waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        self.waldur_section["TRANSLATION_DOMAIN"] = "TEST"
        structure_factories.NotificationFactory(key="users.invitation_created")

    def _create_invitation_expiring_in(self, delta):
        # An address of its own: the project and customer invitation factories
        # number their emails apart, so a sequence address can be one that an
        # invitation from setUp already has, depending on the tests run before.
        return factories.ProjectInvitationFactory(
            email=f"reminder-{uuid4().hex}@invitation.com",
            scope=self.project,
            created=timezone.now() - self.waldur_section["INVITATION_LIFETIME"] + delta,
            created_by=self.project_admin,
        )

    def _send_reminders(self):
        with self.settings(WALDUR_CORE=self.waldur_section):
            tasks.send_reminder_for_pending_invitations()

    def test_reminder_is_sent_72_hours_before_expiration_by_default(self):
        invitation = self._create_invitation_expiring_in(timedelta(hours=71))

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [invitation.email])
        invitation.refresh_from_db()
        self.assertIsNotNone(invitation.reminder_sent_at)

    def test_reminder_is_not_sent_before_lead_time(self):
        invitation = self._create_invitation_expiring_in(timedelta(hours=73))

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 0)
        invitation.refresh_from_db()
        self.assertIsNone(invitation.reminder_sent_at)

    @override_config(INVITATION_REMINDER_HOURS_BEFORE_EXPIRATION=24)
    def test_lead_time_is_configurable(self):
        self._create_invitation_expiring_in(timedelta(hours=30))
        self._send_reminders()
        self.assertEqual(len(mail.outbox), 0)

        self._create_invitation_expiring_in(timedelta(hours=20))
        self._send_reminders()
        self.assertEqual(len(mail.outbox), 1)

    @override_config(INVITATION_REMINDER_HOURS_BEFORE_EXPIRATION=0)
    def test_zero_lead_time_disables_reminders(self):
        self._create_invitation_expiring_in(timedelta(hours=1))

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 0)

    def test_reminder_is_not_sent_for_expired_invitation(self):
        # Expired but not yet cancelled by cancel_expired_invitations.
        invitation = self._create_invitation_expiring_in(-timedelta(hours=1))
        self.assertEqual(invitation.state, InvitationState.PENDING)

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 0)

    def test_reminder_is_sent_only_once(self):
        self._create_invitation_expiring_in(timedelta(hours=48))

        self._send_reminders()
        self._send_reminders()

        self.assertEqual(len(mail.outbox), 1)

    def test_reminder_is_sent_again_after_invitation_is_renewed(self):
        invitation = self._create_invitation_expiring_in(timedelta(hours=48))
        self._send_reminders()
        self.assertEqual(len(mail.outbox), 1)

        # Resending an expired invitation resets its creation time.
        invitation.refresh_from_db()
        invitation.created = timezone.now()
        invitation.save(update_fields=["created"])

        with freeze_time(
            timezone.now()
            + self.waldur_section["INVITATION_LIFETIME"]
            - timedelta(hours=48)
        ):
            self._send_reminders()

        # The invitations from setUp are due by now too; count only this one.
        reminders = [m for m in mail.outbox if m.to == [invitation.email]]
        self.assertEqual(len(reminders), 2)

    @override_config(SITE_NAME="Test Site")
    def test_reminder_is_sent_for_invitation_without_inviter(self):
        invitation = self._create_invitation_expiring_in(timedelta(hours=48))
        invitation.created_by = None
        invitation.save(update_fields=["created_by"])

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [invitation.email])
        self.assertIn("Test Site has invited you", mail.outbox[0].body)
        self.assertNotIn("None has invited you", mail.outbox[0].body)

    def test_invitations_not_due_yet_are_not_loaded(self):
        self._create_invitation_expiring_in(timedelta(days=5))
        with CaptureQueriesContext(connection) as one_pending:
            self._send_reminders()

        for _ in range(5):
            self._create_invitation_expiring_in(timedelta(days=5))
        with CaptureQueriesContext(connection) as many_pending:
            self._send_reminders()

        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(len(one_pending), len(many_pending))

    @override_config(INVITATION_REMINDER_HOURS_BEFORE_EXPIRATION=72)
    def test_reminder_is_skipped_when_lead_time_exceeds_lifetime(self):
        self.waldur_section["INVITATION_LIFETIME"] = timedelta(days=2)
        self._create_invitation_expiring_in(timedelta(hours=47))

        self._send_reminders()

        self.assertEqual(len(mail.outbox), 0)


class InvitationEmailRestrictionTest(test.APITestCase):
    def setUp(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.customer)

    def test_invitation_blocked_when_email_does_not_match_customer_pattern(self):
        self.customer.user_email_patterns = [r".*@example\.com$"]
        self.customer.save()

        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": "user@gmail.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_invitation_allowed_when_email_matches_customer_pattern(self):
        self.customer.user_email_patterns = [r".*@example\.com$"]
        self.customer.save()

        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": "user@example.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

    def test_invitation_blocked_for_lookalike_domain(self):
        # Deliberately without "$": the pattern must still cover the whole address.
        self.customer.user_email_patterns = [r".*@example\.com"]
        self.customer.save()

        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": "user@example.com.attacker.net",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_invitation_blocked_by_parent_customer_pattern_for_project_scope(self):
        self.customer.user_email_patterns = [r".*@example\.com$"]
        self.customer.save()

        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": "user@gmail.com",
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "role": ProjectRole.ADMIN.uuid.hex,
        }
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email", response.data)

    def test_invitation_allowed_when_no_patterns_configured(self):
        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": "anyone@anywhere.com",
            "scope": structure_factories.CustomerFactory.get_url(self.customer),
            "role": CustomerRole.OWNER.uuid.hex,
        }
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)


@ddt
class InvitationCancelTest(BaseInvitationTest):
    @data("staff", "customer_owner", "project_manager")
    def test_authorized_user_can_cancel_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.CANCELED)

    @data("project_admin", "user")
    def test_user_without_access_cannot_cancel_project_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "customer_owner")
    def test_authorized_user_can_cancel_customer_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.customer_invitation.refresh_from_db()
        self.assertEqual(self.customer_invitation.state, InvitationState.CANCELED)

    def test_owner_can_not_cancel_customer_invitation(self):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="cancel"
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_invitation_is_canceled_after_expiration_date(self):
        event_type = "invitation_expired"
        structure_factories.NotificationFactory(key=f"users.{event_type}")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)

        with self.settings(WALDUR_CORE=waldur_section):
            invitation = factories.ProjectInvitationFactory(
                created=timezone.now() - timedelta(weeks=1),
                created_by=self.project_admin,
            )
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        self.assertEqual(
            models.Invitation.objects.get(uuid=invitation.uuid).state,
            InvitationState.EXPIRED,
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue("expired" in mail.outbox[0].subject)

    @data("system_robot", "openportal_robot")
    def test_expiration_mail_is_not_sent_when_invitation_created_by_robot(
        self, username
    ):
        # Robot accounts use SITE_EMAIL, so notifying them about expired
        # invitations floods the helpdesk with a ticket per expiration.
        event_type = "invitation_expired"
        structure_factories.NotificationFactory(key=f"users.{event_type}")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        robot = structure_factories.UserFactory(username=username, is_staff=True)

        with self.settings(WALDUR_CORE=waldur_section):
            invitation = factories.ProjectInvitationFactory(
                created=timezone.now() - timedelta(weeks=1),
                created_by=robot,
            )
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.EXPIRED)
        self.assertEqual(len(mail.outbox), 0)

    def test_expired_invitation_without_a_creator_does_not_stop_the_others(self):
        structure_factories.NotificationFactory(key="users.invitation_expired")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)

        with self.settings(WALDUR_CORE=waldur_section):
            created = timezone.now() - timedelta(weeks=1)
            factories.ProjectInvitationFactory(created=created, created_by=None)
            factories.ProjectInvitationFactory(
                created=created, created_by=self.project_admin
            )
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.project_admin.email])

    @freeze_time("2025-01-10")
    def test_invitation_with_future_project_start_does_not_expire_early(self):
        event_type = "invitation_expired"
        structure_factories.NotificationFactory(key=f"users.{event_type}")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(days=7)

        self.project.start_date = datetime.date(2025, 2, 1)
        self.project.save()

        with self.settings(WALDUR_CORE=waldur_section):
            invitation = factories.ProjectInvitationFactory(
                scope=self.project,
                state=InvitationState.PENDING_PROJECT,
                created=timezone.now() - timedelta(days=20),
                created_by=self.project_admin,
            )
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)

    @freeze_time("2025-02-09")
    def test_invitation_expires_after_project_start_date_lifetime(self):
        event_type = "invitation_expired"
        structure_factories.NotificationFactory(key=f"users.{event_type}")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(days=7)

        self.project.start_date = datetime.date(2025, 2, 1)
        self.project.save()

        with self.settings(WALDUR_CORE=waldur_section):
            invitation = factories.ProjectInvitationFactory(
                scope=self.project,
                state=InvitationState.PENDING_PROJECT,
                created=timezone.now() - timedelta(days=40),
                created_by=self.project_admin,
            )
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.EXPIRED)


class CancelInvitationsOnProjectDeletionTest(TestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.customer = self.project.customer

    def test_pending_invitation_is_canceled_on_soft_delete(self):
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            state=InvitationState.PENDING,
        )

        self.project.delete()

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)

    def test_pending_project_invitation_is_canceled_on_soft_delete(self):
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            state=InvitationState.PENDING_PROJECT,
        )

        self.project.delete()

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)

    def test_requested_invitation_is_canceled_on_soft_delete(self):
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            state=InvitationState.REQUESTED,
        )

        self.project.delete()

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)

    def test_accepted_invitation_is_not_changed(self):
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            state=InvitationState.ACCEPTED,
        )

        self.project.delete()

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.ACCEPTED)

    def test_group_invitation_is_deactivated_on_soft_delete(self):
        group_invitation = factories.ProjectGroupInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            is_active=True,
        )

        self.project.delete()

        group_invitation.refresh_from_db()
        self.assertFalse(group_invitation.is_active)

    def test_customer_invitations_are_not_affected(self):
        customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            state=InvitationState.PENDING,
        )
        customer_group_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            is_active=True,
        )
        other_project = structure_factories.ProjectFactory(customer=self.customer)
        other_invitation = factories.ProjectInvitationFactory(
            scope=other_project,
            role=ProjectRole.ADMIN,
            state=InvitationState.PENDING,
        )

        self.project.delete()

        customer_invitation.refresh_from_db()
        customer_group_invitation.refresh_from_db()
        other_invitation.refresh_from_db()
        self.assertEqual(customer_invitation.state, InvitationState.PENDING)
        self.assertTrue(customer_group_invitation.is_active)
        self.assertEqual(other_invitation.state, InvitationState.PENDING)


@ddt
class InvitationSendTest(BaseInvitationTest):
    @data("staff", "customer_owner")
    @override_settings(task_always_eager=True)
    def test_authorized_user_can_send_customer_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.customer_invitation.refresh_from_db()
        self.assertEqual(
            self.customer_invitation.execution_state,
            models.Invitation.ExecutionState.OK,
        )

    @override_settings(task_always_eager=True)
    def test_invitation_email_is_rendered_correctly(self):
        event_type = "invitation_created"
        structure_factories.NotificationFactory(key=f"users.{event_type}")
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(self.customer_invitation.email, mail.outbox[0].to[0])
        link = get_invitation_link(self.customer_invitation.uuid.hex)
        self.assertTrue(link in mail.outbox[0].body)
        self.assertTrue(self.extra_invitation_text in mail.outbox[0].body)

    def test_owner_can_not_send_customer_invitation(self):
        CustomerRole.OWNER.delete_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="send"
            )
        )
        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @data("staff", "customer_owner", "project_manager")
    def test_authorized_user_can_send_project_invitation(self, user):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        ProjectRole.MANAGER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_owner_can_send_project_invitation(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    @data("project_admin", "user")
    def test_user_without_access_cannot_send_project_invitation(self, user):
        self.client.force_authenticate(user=getattr(self, user))
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    @freeze_time("2018-05-15")
    def test_user_can_resend_expired_invitation(self):
        customer_expired_invitation = factories.CustomerInvitationFactory(
            state=InvitationState.EXPIRED
        )

        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                customer_expired_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        customer_expired_invitation.refresh_from_db()
        self.assertEqual(customer_expired_invitation.state, InvitationState.PENDING)
        self.assertEqual(customer_expired_invitation.created, timezone.now())

    @freeze_time("2018-05-15")
    def test_resend_for_future_project_marks_pending_project(self):
        self.project.start_date = datetime.date(2018, 6, 1)
        self.project.save()
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            state=InvitationState.EXPIRED,
            created=timezone.now() - timedelta(days=10),
        )

        self.client.force_authenticate(user=self.staff)
        with mock.patch(
            "waldur_core.users.tasks.send_invitation_created.delay"
        ) as send_invitation:
            response = self.client.post(
                factories.ProjectInvitationFactory.get_url(invitation, action="send")
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)
        self.assertEqual(invitation.created, timezone.now())
        send_invitation.assert_not_called()

    @freeze_time("2018-05-15")
    def test_resend_before_start_sends_when_organisation_allows_it(self):
        self.project.customer.allow_project_invitations_before_start = True
        self.project.customer.save(
            update_fields=["allow_project_invitations_before_start"]
        )
        self.project.start_date = datetime.date(2018, 6, 1)
        self.project.save(update_fields=["start_date"])
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            state=InvitationState.EXPIRED,
            created=timezone.now() - timedelta(days=10),
        )

        self.client.force_authenticate(user=self.staff)
        with mock.patch(
            "waldur_core.users.tasks.send_invitation_created.delay"
        ) as send_invitation:
            response = self.client.post(
                factories.ProjectInvitationFactory.get_url(invitation, action="send")
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        sender = self.staff.full_name or self.staff.username
        send_invitation.assert_called_once_with(invitation.uuid.hex, sender)

    def test_resend_releases_a_held_invitation_when_organisation_allows_it(self):
        self.project.customer.allow_project_invitations_before_start = True
        self.project.customer.save(
            update_fields=["allow_project_invitations_before_start"]
        )
        self.project.start_date = timezone.now().date() + timedelta(days=14)
        self.project.save(update_fields=["start_date"])
        creator = structure_factories.UserFactory(
            first_name="Ada", last_name="Lovelace"
        )
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            state=InvitationState.PENDING_PROJECT,
            created_by=creator,
        )
        self.client.force_authenticate(user=self.staff)
        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    factories.ProjectInvitationFactory.get_url(
                        invitation, action="send"
                    )
                )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        process.delay.assert_called_once_with(invitation.uuid.hex, creator.full_name)

    def test_resend_releases_a_held_invitation_once_the_start_date_has_arrived(self):
        self.project.start_date = timezone.now().date()
        self.project.save(update_fields=["start_date"])
        creator = structure_factories.UserFactory(
            first_name="Ada", last_name="Lovelace"
        )
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            state=InvitationState.PENDING_PROJECT,
            created_by=creator,
        )
        self.client.force_authenticate(user=self.staff)
        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    factories.ProjectInvitationFactory.get_url(
                        invitation, action="send"
                    )
                )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        process.delay.assert_called_once_with(invitation.uuid.hex, creator.full_name)

    def test_resend_of_a_held_invitation_is_refused_while_the_project_waits(self):
        self.project.start_date = timezone.now().date() + timedelta(days=14)
        self.project.save(update_fields=["start_date"])
        invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            state=InvitationState.PENDING_PROJECT,
        )
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(invitation, action="send")
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "held until the project start date",
            str(response.data),
        )
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)

    def test_resend_after_early_acceptance_is_turned_off_keeps_a_sent_invitation(self):
        self.project.customer.allow_project_invitations_before_start = True
        self.project.customer.save(
            update_fields=["allow_project_invitations_before_start"]
        )
        self.project.start_date = timezone.now().date() + timedelta(days=30)
        self.project.save(update_fields=["start_date"])
        invitation = factories.ProjectInvitationFactory(
            scope=self.project, state=InvitationState.PENDING
        )
        self.project.customer.allow_project_invitations_before_start = False
        self.project.customer.save()

        self.client.force_authenticate(user=self.staff)
        with mock.patch(
            "waldur_core.users.tasks.send_invitation_created.delay"
        ) as send_invitation:
            response = self.client.post(
                factories.ProjectInvitationFactory.get_url(invitation, action="send")
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        send_invitation.assert_called_once()

    def test_resend_after_the_start_date_moves_later_keeps_a_sent_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            scope=self.project, state=InvitationState.PENDING
        )
        self.project.start_date = timezone.now().date() + timedelta(days=30)
        self.project.save(update_fields=["start_date"])

        self.client.force_authenticate(user=self.staff)
        with mock.patch(
            "waldur_core.users.tasks.send_invitation_created.delay"
        ) as send_invitation:
            response = self.client.post(
                factories.ProjectInvitationFactory.get_url(invitation, action="send")
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        send_invitation.assert_called_once()

    @override_settings(task_always_eager=True)
    def test_creating_of_email_log(self):
        structure_factories.NotificationFactory(key="users.invitation_created")
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.customer_invitation.refresh_from_db()
        self.assertTrue(
            logging_models.EmailLog.objects.filter(
                emails=[self.customer_invitation.email],
                subject=f"Invitation to {self.customer_invitation.customer.name} organization",
            ).exists()
        )


class InvitationAcceptTest(BaseInvitationTest):
    def test_authenticated_user_can_accept_project_invitation(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(self.project.has_user(self.user, self.project_invitation.role))

    def test_user_can_accept_before_project_start_when_organisation_allows_it(self):
        self.project.customer.allow_project_invitations_before_start = True
        self.project.customer.save(
            update_fields=["allow_project_invitations_before_start"]
        )
        self.project.start_date = timezone.now().date() + timedelta(days=14)
        self.project.save(update_fields=["start_date"])
        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": self.user.email,
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "role": ProjectRole.ADMIN.uuid.hex,
        }
        with mock.patch("waldur_core.users.tasks.process_invitation.delay"):
            with self.captureOnCommitCallbacks(execute=True):
                created = self.client.post(
                    factories.InvitationBaseFactory.get_list_url(), data=payload
                )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        invitation = models.Invitation.objects.get(uuid=created.data["uuid"])

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.InvitationBaseFactory.get_url(invitation, action="accept")
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(self.project.has_user(self.user, ProjectRole.ADMIN))

    def test_user_cannot_accept_before_project_start_by_default(self):
        self.project.start_date = timezone.now().date() + timedelta(days=14)
        self.project.save(update_fields=["start_date"])
        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": self.user.email,
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "role": ProjectRole.ADMIN.uuid.hex,
        }
        created = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["state"], InvitationState.PENDING_PROJECT)
        invitation = models.Invitation.objects.get(uuid=created.data["uuid"])

        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.InvitationBaseFactory.get_url(invitation, action="accept")
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)
        self.assertFalse(self.project.has_user(self.user, ProjectRole.ADMIN))

    def test_authenticated_user_can_accept_customer_invitation(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.customer_invitation.refresh_from_db()
        self.assertEqual(self.customer_invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(
            self.customer.has_user(self.user, self.customer_invitation.role)
        )

    def test_user_with_invalid_civil_number_cannot_accept_invitation(self):
        customer_invitation = factories.CustomerInvitationFactory(
            customer=self.customer,
            role=CustomerRole.OWNER,
            civil_number="123456789",
        )
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                customer_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_user_which_already_has_role_within_customer_cannot_accept_invitation(self):
        customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer, role=CustomerRole.OWNER
        )
        self.client.force_authenticate(user=self.user)
        self.customer.add_user(self.user, customer_invitation.role)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                customer_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data, ["User has already the same role in this scope."]
        )

    def test_user_which_already_has_role_within_project_cannot_accept_invitation(self):
        project_invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
        )
        self.client.force_authenticate(user=self.user)
        self.project.add_user(self.user, project_invitation.role)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                project_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data, ["User has already the same role in this scope."]
        )

    def test_template_holder_can_accept_invitation_to_org_scoped_clone(self):
        # The duplicate-role guard is identity-strict: holding the system role
        # must not block accepting an invitation to its organization clone.
        clone = clone_role_for_customer(
            ProjectRole.ADMIN, self.customer, conceal_template=False
        )
        project_invitation = factories.ProjectInvitationFactory(
            scope=self.project, role=clone
        )
        self.project.add_user(self.user, ProjectRole.ADMIN)
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                project_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            get_permissions(self.project, self.user).filter(role=clone).exists()
        )

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_user_cannot_have_multiple_roles_in_same_scope_when_disabled(self):
        # Create an invitation for the same customer where customer_owner already has a role
        same_customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.SUPPORT,
        )

        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                same_customer_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, ["User already has role within this scope."])

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_user_can_have_roles_in_different_scopes_when_multiple_roles_disabled(self):
        # User with existing role in customer can accept invitation to different project
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.ACCEPTED)

    def test_user_which_created_invitation_is_stored_in_permission(self):
        invitation = factories.CustomerInvitationFactory(created_by=self.customer_owner)
        self.client.force_authenticate(user=self.user)
        self.client.post(
            factories.CustomerInvitationFactory.get_url(invitation, action="accept")
        )
        permission = get_permissions(invitation.customer, self.user).get()
        self.assertEqual(permission.created_by, self.customer_owner)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_user_can_accept_invitation_if_emails_match_and_validation_of_emails_is_on(
        self,
    ):
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email=self.user.email
        )
        self.client.force_authenticate(user=self.user)
        url = factories.CustomerInvitationFactory.get_url(invitation, action="accept")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.user.refresh_from_db()
        self.assertEqual(self.user.email, invitation.email)

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=True)
    def test_user_can_not_accept_invitation_if_emails_are_not_equal(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="accept"
            )
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.PENDING)

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=True)
    def test_user_can_accept_invitation_with_different_case_emails(self):
        """Test that a user can accept an invitation if emails match case-insensitively."""
        # Create the invitation with uppercase email
        uppercase_email = self.user.email.upper()
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email=uppercase_email
        )
        self.client.force_authenticate(user=self.user)
        url = factories.CustomerInvitationFactory.get_url(invitation, action="accept")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.ACCEPTED)

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=True)
    def test_user_can_accept_invitation_with_mixed_case_emails(self):
        """Test that a user can accept an invitation if emails match case-insensitively with mixed casing."""
        # Create a user with mixed case email
        mixed_case_user = structure_factories.UserFactory(
            email="MixEd.CaSe@example.com"
        )
        # Create invitation with different case
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email="mixed.case@EXAMPLE.com"
        )
        self.client.force_authenticate(user=mixed_case_user)
        url = factories.CustomerInvitationFactory.get_url(invitation, action="accept")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(
            present(invitation.scope).has_user(mixed_case_user, invitation.role)
        )

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=True)
    def test_user_cannot_accept_invitation_with_different_emails_despite_casefolding(
        self,
    ):
        """Test that a user cannot accept an invitation if emails don't match even after casefolding."""
        # Create invitation with completely different email
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email="different@example.com"
        )
        self.client.force_authenticate(user=self.user)
        url = factories.CustomerInvitationFactory.get_url(invitation, action="accept")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        self.assertFalse(present(invitation.scope).has_user(self.user, invitation.role))
        # Check that the error message is about emails not being equal
        self.assertIn(
            "User’s email and email of the invitation are not equal",
            str(response.data[0]),
        )

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=False)
    def test_user_can_accept_invitation_with_different_emails_when_strict_check_disabled(
        self,
    ):
        """Test that a user can accept an invitation with different emails if strict checking is disabled."""
        invitation = factories.CustomerInvitationFactory(
            created_by=self.project_admin, email="different@example.com"
        )
        self.client.force_authenticate(user=self.user)
        url = factories.CustomerInvitationFactory.get_url(invitation, action="accept")

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(present(invitation.scope).has_user(self.user, invitation.role))


OIDC_INTROSPECTION_URL = "http://oidc.example.com/introspect"
IMPERSONATED_USER_HEADER = settings.WALDUR_CORE["REQUEST_HEADER_IMPERSONATED_USER_UUID"]


@ddt
class InvitationAcceptOnBehalfTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.invitee = structure_factories.UserFactory(
            email=self.project_invitation.email
        )
        self.url = factories.ProjectInvitationFactory.get_url(
            self.project_invitation, action="accept"
        )

    def accept_for(self, user, data_extra=None, **extra):
        data = {"user": user.uuid.hex, **(data_extra or {})}
        return self.client.post(self.url, data, **extra)

    def assert_not_accepted(self):
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.PENDING)
        self.assertFalse(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    def test_staff_accepts_invitation_for_named_user(self):
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )
        self.assertFalse(get_permissions(self.project, self.staff).exists())

    def test_role_granted_event_names_the_staff_caller(self):
        self.project_invitation.created_by = self.customer_owner
        self.project_invitation.save(update_fields=["created_by"])
        self.client.force_authenticate(user=self.staff)

        self.accept_for(self.invitee)

        event = logging_models.Event.objects.get(
            event_type="role_granted",
            context__affected_user_uuid=self.invitee.uuid.hex,
        )
        self.assertIn(
            f"accepted on behalf of the user by {self.staff.username}",
            event.message,
        )
        self.assertEqual(event.context["acting_user_uuid"], self.staff.uuid.hex)
        # The role is still granted on the inviter's authority.
        self.assertEqual(event.context["user_uuid"], self.customer_owner.uuid.hex)

    @override_config(
        OIDC_INTROSPECTION_URL=OIDC_INTROSPECTION_URL,
        OIDC_CLIENT_ID="test-client",
        OIDC_CLIENT_SECRET="test-secret",
        OIDC_USER_FIELD="username",
    )
    @respx.mock
    def test_service_account_with_oidc_bearer_token_accepts_for_named_user(self):
        service_account = structure_factories.UserFactory(
            username="service-account", is_staff=True
        )
        respx.post(OIDC_INTROSPECTION_URL).mock(
            return_value=httpx.Response(
                200, json={"active": True, "username": service_account.username}
            )
        )
        token = jwt.encode(
            {"exp": 9999999999, "username": service_account.username},
            "test-secret-of-at-least-32-bytes!",
        )

        self.addCleanup(cache.clear)

        response = self.accept_for(self.invitee, HTTP_AUTHORIZATION=f"Bearer {token}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )
        self.assertFalse(get_permissions(self.project, service_account).exists())

    @override_config(
        OIDC_INTROSPECTION_URL=OIDC_INTROSPECTION_URL,
        OIDC_CLIENT_ID="test-client",
        OIDC_CLIENT_SECRET="test-secret",
        OIDC_USER_FIELD="username",
    )
    @respx.mock
    def test_oidc_bearer_token_with_impersonation_header_is_rejected(self):
        # The header used to be ignored on this path, which granted the role
        # to the service account and returned 200.
        service_account = structure_factories.UserFactory(
            username="service-account", is_staff=True
        )
        respx.post(OIDC_INTROSPECTION_URL).mock(
            return_value=httpx.Response(
                200, json={"active": True, "username": service_account.username}
            )
        )
        token = jwt.encode(
            {"exp": 9999999999, "username": service_account.username},
            "test-secret-of-at-least-32-bytes!",
        )

        self.addCleanup(cache.clear)

        response = self.client.post(
            self.url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
            **cast(dict[str, Any], {IMPERSONATED_USER_HEADER: self.invitee.uuid.hex}),
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_not_accepted()
        self.assertFalse(get_permissions(self.project, service_account).exists())

    @override_config(PAT_ENABLED=True)
    def test_staff_token_with_impersonation_header_is_rejected(self):
        self.staff.can_use_personal_access_tokens = True
        self.staff.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(self.staff, scopes=[PermissionEnum.STAFF_ACCESS.value])

        response = self.client.post(
            self.url,
            HTTP_AUTHORIZATION=f"Bearer {token}",
            **cast(dict[str, Any], {IMPERSONATED_USER_HEADER: self.invitee.uuid.hex}),
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_not_accepted()
        self.assertFalse(get_permissions(self.project, self.staff).exists())

    @override_config(PAT_ENABLED=True)
    def test_staff_token_without_staff_scope_cannot_accept_for_another_user(self):
        self.staff.can_use_personal_access_tokens = True
        self.staff.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(self.staff, scopes=[PermissionEnum.LIST_PROJECTS.value])

        response = self.accept_for(self.invitee, HTTP_AUTHORIZATION=f"Bearer {token}")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_not_accepted()

    @override_config(PAT_ENABLED=True)
    def test_staff_token_with_staff_scope_accepts_for_another_user(self):
        self.staff.can_use_personal_access_tokens = True
        self.staff.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(self.staff, scopes=[PermissionEnum.STAFF_ACCESS.value])

        response = self.accept_for(self.invitee, HTTP_AUTHORIZATION=f"Bearer {token}")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    @data(None, "")
    def test_empty_user_accepts_for_the_caller(self, value):
        self.client.force_authenticate(user=self.invitee)

        response = self.client.post(self.url, {"user": value}, format="json")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    def test_empty_form_field_accepts_for_the_caller(self):
        self.client.force_authenticate(user=self.invitee)

        response = self.client.post(self.url, {"user": ""}, format="multipart")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=False)
    def test_staff_naming_themselves_accepts_as_the_caller(self):
        # The staff email differs from the invitation's; as an ordinary
        # acceptance that is allowed while the strict check is off.
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.staff)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.project.has_user(self.staff, self.project_invitation.role))
        event = logging_models.Event.objects.get(
            event_type="role_granted",
            context__affected_user_uuid=self.staff.uuid.hex,
        )
        self.assertNotIn("on behalf", event.message)
        self.assertNotIn("acting_user_uuid", event.context)

    def test_non_staff_naming_themselves_accepts_as_the_caller(self):
        self.client.force_authenticate(user=self.invitee)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_email_case_is_ignored_when_invitation_email_is_validated(self):
        self.invitee.email = self.invitee.email.upper()
        self.invitee.save(update_fields=["email"])
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_accepted_invitation_cannot_be_accepted_again(self):
        self.client.force_authenticate(user=self.staff)
        self.accept_for(self.invitee)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_invitation_accepted_concurrently_is_not_accepted_twice(self):
        # Another request accepted it after this one looked it up.
        stale = models.Invitation.objects.get(pk=self.project_invitation.pk)
        models.Invitation.objects.filter(pk=stale.pk).update(
            state=InvitationState.ACCEPTED
        )
        self.client.force_authenticate(user=self.staff)

        with mock.patch.object(InvitationViewSet, "get_object", return_value=stale):
            response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    def test_non_staff_cannot_accept_for_another_user(self):
        self.client.force_authenticate(user=self.user)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assert_not_accepted()
        self.assertFalse(get_permissions(self.project, self.user).exists())

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=False)
    def test_email_mismatch_is_rejected_even_when_strict_check_is_off(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(other)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))
        self.assert_not_accepted()

    def test_email_mismatch_is_accepted_when_allowed(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(other, data_extra={"allow_email_mismatch": True})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.ACCEPTED)
        self.assertTrue(self.project.has_user(other, self.project_invitation.role))
        self.assertFalse(get_permissions(self.project, self.staff).exists())
        event = logging_models.Event.objects.get(
            event_type="role_granted",
            context__affected_user_uuid=other.uuid.hex,
        )
        self.assertIn(
            f"accepted on behalf of the user by {self.staff.username} "
            "(email check bypassed)",
            event.message,
        )
        self.assertEqual(event.context["acting_user_uuid"], self.staff.uuid.hex)
        self.assertIs(event.context["email_check_bypassed"], True)
        self.assertEqual(
            event.context["invitation_uuid"], self.project_invitation.uuid.hex
        )
        self.assertEqual(
            event.context["invitation_email"], self.project_invitation.email
        )

    @override_config(ENABLE_STRICT_CHECK_ACCEPTING_INVITATION=True)
    def test_strict_check_blocks_allowed_email_mismatch(self):
        # A deployment that requires matching emails allows no exceptions,
        # not even for staff who say they have verified the person.
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(other, data_extra={"allow_email_mismatch": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))
        self.assert_not_accepted()

    def test_allowing_mismatch_does_not_mark_matching_accept_as_bypassed(self):
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(
            self.invitee, data_extra={"allow_email_mismatch": True}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        event = logging_models.Event.objects.get(
            event_type="role_granted",
            context__affected_user_uuid=self.invitee.uuid.hex,
        )
        self.assertIn("on behalf of the user", event.message)
        self.assertNotIn("bypassed", event.message)
        self.assertNotIn("email_check_bypassed", event.context)
        self.assertNotIn("invitation_email", event.context)

    @override_waldur_core_settings(VALIDATE_INVITATION_EMAIL=True)
    def test_allowed_email_mismatch_does_not_override_deployment_validation(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(other, data_extra={"allow_email_mismatch": True})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))

    def test_allowing_mismatch_without_user_is_rejected(self):
        self.client.force_authenticate(user=self.invitee)

        response = self.client.post(self.url, {"allow_email_mismatch": True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("allow_email_mismatch", response.data)
        self.assert_not_accepted()

    def test_allowing_mismatch_when_naming_oneself_is_rejected(self):
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(
            self.staff, data_extra={"allow_email_mismatch": True}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(get_permissions(self.project, self.staff).exists())

    def test_email_mismatch_with_flag_false_is_rejected(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(other, data_extra={"allow_email_mismatch": False})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))

    def test_email_mismatch_allowed_by_form_field(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.staff)

        response = self.client.post(
            self.url,
            {"user": other.uuid.hex, "allow_email_mismatch": "true"},
            format="multipart",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.project.has_user(other, self.project_invitation.role))

    @data(None, "")
    def test_empty_allow_email_mismatch_accepts_for_the_caller(self, value):
        self.client.force_authenticate(user=self.invitee)

        response = self.client.post(
            self.url, {"allow_email_mismatch": value}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    @override_config(PAT_ENABLED=True)
    def test_staff_token_without_staff_scope_cannot_allow_email_mismatch(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.staff.can_use_personal_access_tokens = True
        self.staff.save(update_fields=["can_use_personal_access_tokens"])
        _, token = create_pat(self.staff, scopes=[PermissionEnum.LIST_PROJECTS.value])

        response = self.accept_for(
            other,
            data_extra={"allow_email_mismatch": True},
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))

    def test_non_staff_cannot_allow_email_mismatch(self):
        other = structure_factories.UserFactory(email="someone-else@example.com")
        self.client.force_authenticate(user=self.user)

        response = self.accept_for(other, data_extra={"allow_email_mismatch": True})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.project.has_user(other, self.project_invitation.role))
        self.assert_not_accepted()

    def test_email_match_is_case_insensitive(self):
        self.invitee.email = self.invitee.email.upper()
        self.invitee.save(update_fields=["email"])
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    def test_civil_number_is_matched_against_named_user(self):
        self.project_invitation.civil_number = "123456789"
        self.project_invitation.save(update_fields=["civil_number"])
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assert_not_accepted()

        self.invitee.civil_number = "123456789"
        self.invitee.save(update_fields=["civil_number"])

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_named_user_who_already_has_the_role_is_rejected(self):
        self.project.add_user(self.invitee, self.project_invitation.role)
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data, ["User has already the same role in this scope."]
        )

    @override_config(INVITATION_DISABLE_MULTIPLE_ROLES=True)
    def test_multiple_roles_check_applies_to_named_user(self):
        self.project.add_user(self.invitee, ProjectRole.MANAGER)
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data, ["User already has role within this scope."])

    def test_scope_restrictions_apply_to_named_user(self):
        # The caller passes the restriction and the named user does not, so a
        # check made against the caller would let this through.
        self.customer.user_email_patterns = [r".*@restricted\.example$"]
        self.customer.save()
        self.staff.email = "operator@restricted.example"
        self.staff.save(update_fields=["email"])
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_not_accepted()

    def test_non_staff_gets_same_answer_for_unknown_user(self):
        self.client.force_authenticate(user=self.user)

        response = self.client.post(self.url, {"user": uuid4().hex})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_unknown_user_is_rejected(self):
        self.client.force_authenticate(user=self.staff)

        response = self.client.post(self.url, {"user": uuid4().hex})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("user", response.data)

    def test_inactive_user_is_rejected(self):
        self.invitee.is_active = False
        self.invitee.save(update_fields=["is_active"])
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("user", response.data)

    def test_user_cannot_be_combined_with_impersonation_header(self):
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(
            self.invitee, **{IMPERSONATED_USER_HEADER: self.invitee.uuid.hex}
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_not_accepted()

    def test_empty_impersonation_header_is_not_impersonation(self):
        self.client.force_authenticate(user=self.staff)

        response = self.accept_for(self.invitee, **{IMPERSONATED_USER_HEADER: ""})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )

    def test_accept_without_body_still_accepts_for_caller(self):
        self.client.force_authenticate(user=self.invitee)

        response = self.client.post(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(
            self.project.has_user(self.invitee, self.project_invitation.role)
        )


class InvitationApproveTest(BaseInvitationTest):
    def test_anonymous_user_can_approve_requested_invitation(self):
        self.project_invitation.state = InvitationState.REQUESTED
        self.project_invitation.save()
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("approve"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.PENDING)

    def test_anonymous_user_can_not_approve_pending_invitation(self):
        self.project_invitation.state = InvitationState.PENDING
        self.project_invitation.save()
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("approve"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class InvitationRejectTest(BaseInvitationTest):
    def test_anonymous_user_can_reject_requested_invitation(self):
        self.project_invitation.state = InvitationState.REQUESTED
        self.project_invitation.save()

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("reject"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.state, InvitationState.REJECTED)

    def test_rejected_invitation_without_a_creator_notifies_nobody(self):
        structure_factories.NotificationFactory(key="users.invitation_rejected")
        self.project_invitation.created_by = None
        self.project_invitation.save()

        tasks.send_invitation_rejected(self.project_invitation.uuid.hex, "")

        self.assertEqual(len(mail.outbox), 0)

    def test_anonymous_user_can_not_reject_rejected_invitation(self):
        self.project_invitation.state = InvitationState.REJECTED
        self.project_invitation.save()

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("reject"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class InvitationScopeDescriptionTest(test.APITestCase):
    """Test cases for the scope_description field in invitation serializer."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer_owner = structure_factories.UserFactory()

        # Create customer with description
        self.customer_with_description = structure_factories.CustomerFactory(
            name="Test Customer", description="This is a customer with description"
        )
        self.customer_with_description.add_user(self.customer_owner, CustomerRole.OWNER)

        # Create customer without description (empty)
        self.customer_without_description = structure_factories.CustomerFactory(
            name="Customer No Desc", description=""
        )

        # Create project with description (projects also have DescribableMixin)
        self.project_with_description = structure_factories.ProjectFactory(
            customer=self.customer_with_description,
            description="This is a project with description",
        )

        # Create project without description (empty)
        self.project_without_description = structure_factories.ProjectFactory(
            customer=self.customer_with_description, description=""
        )

        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVITATIONS)

    def test_invitation_includes_scope_description_for_customer_with_description(self):
        """Test that invitation for customer with description includes scope_description field."""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(
                self.customer_with_description
            ),
            "role": CustomerRole.OWNER.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Check that scope_description is present and correct
        self.assertIn("scope_description", response.data)
        self.assertEqual(
            response.data["scope_description"], "This is a customer with description"
        )

    def test_invitation_has_empty_scope_description_for_customer_without_description(
        self,
    ):
        """Test that invitation for customer without description has empty scope_description."""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.CustomerFactory.get_url(
                self.customer_without_description
            ),
            "role": CustomerRole.OWNER.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Check that scope_description is present but empty
        self.assertIn("scope_description", response.data)
        self.assertEqual(response.data["scope_description"], "")

    def test_invitation_includes_scope_description_for_project_with_description(self):
        """Test that invitation for project with description includes scope_description field."""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.ProjectFactory.get_url(
                self.project_with_description
            ),
            "role": ProjectRole.ADMIN.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Check that scope_description is present and correct for project
        self.assertIn("scope_description", response.data)
        self.assertEqual(
            response.data["scope_description"], "This is a project with description"
        )

    def test_invitation_has_empty_scope_description_for_project_without_description(
        self,
    ):
        """Test that invitation for project without description has empty scope_description."""
        self.client.force_authenticate(user=self.staff)

        payload = {
            "email": "test@example.com",
            "scope": structure_factories.ProjectFactory.get_url(
                self.project_without_description
            ),
            "role": ProjectRole.ADMIN.uuid.hex,
        }

        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)

        # Check that scope_description is present but empty
        self.assertIn("scope_description", response.data)
        self.assertEqual(response.data["scope_description"], "")

    def test_invitation_list_includes_scope_description(self):
        """Test that invitation list endpoint includes scope_description field."""
        # Create invitations for different scopes
        customer_invitation = factories.CustomerInvitationFactory(
            scope=self.customer_with_description,
            role=CustomerRole.OWNER,
            created_by=self.staff,
        )
        project_invitation = factories.ProjectInvitationFactory(
            scope=self.project_with_description,
            role=ProjectRole.ADMIN,
            created_by=self.staff,
        )

        self.client.force_authenticate(user=self.staff)
        response = self.client.get(factories.InvitationBaseFactory.get_list_url())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data), 2)

        # Check that all invitations have scope_description field
        for invitation_data in response.data:
            self.assertIn("scope_description", invitation_data)

        # Find our specific invitations and verify descriptions
        customer_inv_data = next(
            (
                inv
                for inv in response.data
                if inv["uuid"] == str(customer_invitation.uuid)
            ),
            None,
        )
        project_inv_data = next(
            (
                inv
                for inv in response.data
                if inv["uuid"] == str(project_invitation.uuid)
            ),
            None,
        )

        if customer_inv_data:
            self.assertEqual(
                customer_inv_data["scope_description"],
                "This is a customer with description",
            )
        if project_inv_data:
            self.assertEqual(
                project_inv_data["scope_description"],
                "This is a project with description",
            )

    def test_invitation_detail_includes_scope_description(self):
        """Test that invitation detail endpoint includes scope_description field."""
        invitation = factories.CustomerInvitationFactory(
            scope=self.customer_with_description,
            role=CustomerRole.OWNER,
            created_by=self.staff,
        )

        self.client.force_authenticate(user=self.staff)
        url = factories.InvitationBaseFactory.get_url(invitation)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("scope_description", response.data)
        self.assertEqual(
            response.data["scope_description"], "This is a customer with description"
        )

    def test_scope_description_updates_when_customer_description_changes(self):
        """Test that scope_description reflects current customer description."""
        invitation = factories.CustomerInvitationFactory(
            scope=self.customer_with_description,
            role=CustomerRole.OWNER,
            created_by=self.staff,
        )

        # Get initial invitation data
        self.client.force_authenticate(user=self.staff)
        url = factories.InvitationBaseFactory.get_url(invitation)
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["scope_description"], "This is a customer with description"
        )

        # Update customer description
        self.customer_with_description.description = "Updated customer description"
        self.customer_with_description.save()

        # Get invitation data again
        response = self.client.get(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["scope_description"], "Updated customer description"
        )


class InvitationScopeFilterTest(test.APITestCase):
    """Test cases for scope name and scope description filters in invitation list."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)

        # Create customers with different names and descriptions
        self.customer_alpha = structure_factories.CustomerFactory(
            name="Alpha Customer", description="Alpha description content"
        )
        self.customer_beta = structure_factories.CustomerFactory(
            name="Beta Company", description="Beta description text"
        )
        self.customer_gamma = structure_factories.CustomerFactory(
            name="Gamma Corp", description="Gamma content here"
        )

        # Create projects with different names and descriptions
        self.project_alpha = structure_factories.ProjectFactory(
            name="Alpha Project",
            description="Alpha project description",
            customer=self.customer_alpha,
        )
        self.project_beta = structure_factories.ProjectFactory(
            name="Beta Development",
            description="Beta project content",
            customer=self.customer_beta,
        )

        # Create invitations for different scopes
        self.customer_invitation_alpha = factories.CustomerInvitationFactory(
            scope=self.customer_alpha, created_by=self.staff
        )
        self.customer_invitation_beta = factories.CustomerInvitationFactory(
            scope=self.customer_beta, created_by=self.staff
        )
        self.customer_invitation_gamma = factories.CustomerInvitationFactory(
            scope=self.customer_gamma, created_by=self.staff
        )

        self.project_invitation_alpha = factories.ProjectInvitationFactory(
            scope=self.project_alpha, created_by=self.staff
        )
        self.project_invitation_beta = factories.ProjectInvitationFactory(
            scope=self.project_beta, created_by=self.staff
        )

        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVITATIONS)

    def test_filter_by_scope_name_customers(self):
        """Test filtering invitations by customer scope name."""
        self.client.force_authenticate(user=self.staff)

        # Filter by customer name containing "Alpha"
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_name=Alpha"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitations for Alpha Customer and Alpha Project
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {
            str(self.customer_invitation_alpha.uuid),
            str(self.project_invitation_alpha.uuid),
        }

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_by_scope_name_projects(self):
        """Test filtering invitations by project scope name."""
        self.client.force_authenticate(user=self.staff)

        # Filter by project name containing "Development"
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_name=Development"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitation for Beta Development project
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {str(self.project_invitation_beta.uuid)}

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_by_scope_description_customers(self):
        """Test filtering invitations by customer scope description."""
        self.client.force_authenticate(user=self.staff)

        # Filter by description containing "content"
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url()
            + "?scope_description=content"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitations for Alpha Customer, Gamma Corp, and Beta Project
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {
            str(self.customer_invitation_alpha.uuid),  # "Alpha description content"
            str(self.customer_invitation_gamma.uuid),  # "Gamma content here"
            str(self.project_invitation_beta.uuid),  # "Beta project content"
        }

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_by_scope_description_projects(self):
        """Test filtering invitations by project scope description."""
        self.client.force_authenticate(user=self.staff)

        # Filter by description containing "project"
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url()
            + "?scope_description=project"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitations for both projects
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {
            str(self.project_invitation_alpha.uuid),  # "Alpha project description"
            str(self.project_invitation_beta.uuid),  # "Beta project content"
        }

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_by_scope_name_case_insensitive(self):
        """Test that scope name filtering is case-insensitive."""
        self.client.force_authenticate(user=self.staff)

        # Filter using lowercase
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_name=beta"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitations for Beta Company and Beta Development
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {
            str(self.customer_invitation_beta.uuid),
            str(self.project_invitation_beta.uuid),
        }

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_by_scope_description_case_insensitive(self):
        """Test that scope description filtering is case-insensitive."""
        self.client.force_authenticate(user=self.staff)

        # Filter using mixed case
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_description=TEXT"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return invitation for Beta Company ("Beta description text")
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {str(self.customer_invitation_beta.uuid)}

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_combined_scope_filters(self):
        """Test using both scope name and description filters together."""
        self.client.force_authenticate(user=self.staff)

        # Filter by name containing "Beta" AND description containing "text"
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url()
            + "?scope_name=Beta&scope_description=text"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return only invitation for Beta Company (has both "Beta" in name and "text" in description)
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {str(self.customer_invitation_beta.uuid)}

        self.assertEqual(invitation_uuids, expected_uuids)

    def test_filter_no_matches(self):
        """Test filtering with values that don't match any scopes."""
        self.client.force_authenticate(user=self.staff)

        # Filter by non-existent name
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_name=NonExistent"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_filter_empty_value(self):
        """Test that empty filter values don't filter anything."""
        self.client.force_authenticate(user=self.staff)

        # Filter with empty value
        response = self.client.get(
            factories.InvitationBaseFactory.get_list_url() + "?scope_name="
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Should return all invitations
        invitation_uuids = {inv["uuid"] for inv in response.data}
        expected_uuids = {
            str(self.customer_invitation_alpha.uuid),
            str(self.customer_invitation_beta.uuid),
            str(self.customer_invitation_gamma.uuid),
            str(self.project_invitation_alpha.uuid),
            str(self.project_invitation_beta.uuid),
        }

        self.assertEqual(invitation_uuids, expected_uuids)


class GroupInvitationSubmitRequestTest(test.APITestCase):
    """Test cases for the submit_request method response format."""

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.customer = structure_factories.CustomerFactory(name="Test Organization")
        self.project = structure_factories.ProjectFactory(
            customer=self.customer, name="Test Project"
        )

        # Create group invitations for different scopes
        self.customer_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer, is_active=True, is_public=False
        )
        self.project_invitation = factories.ProjectGroupInvitationFactory(
            scope=self.project, is_active=True, is_public=False
        )

    def test_submit_request_returns_uuid_and_scope_name_for_customer(self):
        """Test that submit_request returns UUID, scope name, and scope UUID for customer invitation."""
        self.client.force_authenticate(user=self.user)

        url = factories.GroupInvitationBaseFactory.get_url(
            self.customer_invitation, action="submit_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check response format
        self.assertIn("uuid", response.data)
        self.assertIn("scope_name", response.data)
        self.assertIn("scope_uuid", response.data)

        # Check that scope_name is the customer name
        self.assertEqual(response.data["scope_name"], "Test Organization")

        # Check that scope_uuid is the customer UUID
        self.assertEqual(response.data["scope_uuid"], str(self.customer.uuid))

        # Check that UUID is a valid hex string
        uuid_str = response.data["uuid"]
        self.assertEqual(len(uuid_str), 32)  # UUID hex string length

        # Verify permission request was created
        permission_request = models.PermissionRequest.objects.get(uuid=uuid_str)
        self.assertEqual(permission_request.invitation, self.customer_invitation)
        self.assertEqual(permission_request.created_by, self.user)

    def test_submit_request_returns_uuid_and_scope_name_for_project(self):
        """Test that submit_request returns UUID, scope name, and scope UUID for project invitation."""
        self.client.force_authenticate(user=self.user)

        url = factories.GroupInvitationBaseFactory.get_url(
            self.project_invitation, action="submit_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check response format
        self.assertIn("uuid", response.data)
        self.assertIn("scope_name", response.data)
        self.assertIn("scope_uuid", response.data)

        # Check that scope_name is the project name
        self.assertEqual(response.data["scope_name"], "Test Project")

        # Check that scope_uuid is the project UUID
        self.assertEqual(response.data["scope_uuid"], str(self.project.uuid))

        # Check that UUID is a valid hex string
        uuid_str = response.data["uuid"]
        self.assertEqual(len(uuid_str), 32)  # UUID hex string length

        # Verify permission request was created
        permission_request = models.PermissionRequest.objects.get(uuid=uuid_str)
        self.assertEqual(permission_request.invitation, self.project_invitation)
        self.assertEqual(permission_request.created_by, self.user)

    def test_submit_request_response_schema_compliance(self):
        """Test that the response matches the schema definition."""
        self.client.force_authenticate(user=self.user)

        url = factories.GroupInvitationBaseFactory.get_url(
            self.customer_invitation, action="submit_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify response has exactly the expected fields from SubmitRequestResponseSerializer
        expected_fields = {
            "uuid",
            "scope_name",
            "scope_uuid",
            "scope_type",
            "auto_approved",
            "project_uuid",
            "project_created",
        }
        actual_fields = set(response.data.keys())
        self.assertEqual(actual_fields, expected_fields)

        # Verify field types
        self.assertIsInstance(response.data["uuid"], str)
        self.assertIsInstance(response.data["scope_name"], str)
        self.assertIsInstance(response.data["scope_uuid"], str)
        self.assertIsInstance(response.data["auto_approved"], bool)
        # project_uuid and project_created are null when no project workflow runs
        self.assertIsNone(response.data["project_uuid"])
        self.assertIsNone(response.data["project_created"])


class PermissionRequestCancelTest(test.APITestCase):
    """Test cases for the cancel_request action."""

    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.other_user = structure_factories.UserFactory()
        self.staff = structure_factories.UserFactory(is_staff=True)

        self.customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.customer)

        # Create group invitations
        self.customer_invitation = factories.CustomerGroupInvitationFactory(
            scope=self.customer, is_active=True
        )
        self.project_invitation = factories.ProjectGroupInvitationFactory(
            scope=self.project, is_active=True
        )

        # Create permission requests
        self.pending_request = models.PermissionRequest.objects.create(
            invitation=self.customer_invitation, created_by=self.user
        )
        self.pending_request.submit()  # Move to PENDING state

        self.draft_request = models.PermissionRequest.objects.create(
            invitation=self.project_invitation, created_by=self.user
        )
        # Keep in DRAFT state

        self.approved_request = models.PermissionRequest.objects.create(
            invitation=self.customer_invitation, created_by=self.user
        )
        self.approved_request.submit()
        self.approved_request.approve(self.staff)  # Move to APPROVED state

    def test_user_can_cancel_own_pending_request(self):
        """Test that a user can cancel their own pending permission request."""
        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check response format (similar to submit_request)
        self.assertIn("uuid", response.data)
        self.assertIn("scope_name", response.data)
        self.assertIn("scope_uuid", response.data)

        # Check response content
        self.assertEqual(response.data["uuid"], self.pending_request.uuid.hex)
        self.assertEqual(response.data["scope_name"], self.customer.name)
        self.assertEqual(response.data["scope_uuid"], str(self.customer.uuid))

    def test_staff_user_can_cancel_other_users_request(self):
        """Test that staff users can cancel any user's permission request."""
        staff_user = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(user=staff_user)

        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check that request was actually canceled
        self.pending_request.refresh_from_db()
        self.assertEqual(self.pending_request.state, ReviewStates.CANCELED)

        # Check response format
        self.assertIn("uuid", response.data)
        self.assertIn("scope_name", response.data)
        self.assertIn("scope_uuid", response.data)

    def test_user_can_cancel_own_draft_request(self):
        """Test that a user can cancel their own draft permission request."""
        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            self.draft_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Check response format
        self.assertIn("uuid", response.data)
        self.assertIn("scope_name", response.data)
        self.assertIn("scope_uuid", response.data)

        # Check response content for project scope
        self.assertEqual(response.data["uuid"], self.draft_request.uuid.hex)
        self.assertEqual(response.data["scope_name"], self.project.name)
        self.assertEqual(response.data["scope_uuid"], str(self.project.uuid))

        # Verify the request state was changed
        self.draft_request.refresh_from_db()
        self.assertEqual(self.draft_request.state, ReviewStates.CANCELED)

    def test_user_cannot_cancel_other_users_request(self):
        """Test that a user cannot cancel another user's permission request."""
        self.client.force_authenticate(user=self.other_user)

        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )
        response = self.client.post(url)

        # Permission request filtering prevents other users from seeing the request at all
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        # Verify the request state was not changed
        self.pending_request.refresh_from_db()
        self.assertEqual(self.pending_request.state, ReviewStates.PENDING)

    def test_cannot_cancel_approved_request(self):
        """Test that approved requests cannot be canceled."""
        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            self.approved_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Only pending or draft", str(response.data))

        # Verify the request state was not changed
        self.approved_request.refresh_from_db()
        self.assertEqual(self.approved_request.state, ReviewStates.APPROVED)

    def test_cannot_cancel_rejected_request(self):
        """Test that rejected requests cannot be canceled."""
        # Create a rejected request
        rejected_request = models.PermissionRequest.objects.create(
            invitation=self.customer_invitation, created_by=self.user
        )
        rejected_request.submit()
        rejected_request.reject(self.staff)  # Move to REJECTED state

        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            rejected_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Verify the request state was not changed
        rejected_request.refresh_from_db()
        self.assertEqual(rejected_request.state, ReviewStates.REJECTED)

    def test_unauthenticated_user_cannot_cancel_request(self):
        """Test that unauthenticated users cannot cancel requests."""
        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_cancel_request_twice_fails(self):
        """Test that canceling an already canceled request fails."""
        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )

        # First cancellation should succeed
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Second cancellation should fail
        response = self.client.post(url)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        # Verify the request is still canceled
        self.pending_request.refresh_from_db()
        self.assertEqual(self.pending_request.state, ReviewStates.CANCELED)

    def test_cancel_request_response_schema_compliance(self):
        """Test that the cancel_request response matches the schema definition."""
        self.client.force_authenticate(user=self.user)

        url = factories.PermissionRequestFactory.get_url(
            self.pending_request, action="cancel_request"
        )
        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)

        # Verify response has exactly the expected fields from CancelRequestResponseSerializer
        expected_fields = {"uuid", "scope_name", "scope_uuid"}
        actual_fields = set(response.data.keys())
        self.assertEqual(actual_fields, expected_fields)

        # Verify field types
        self.assertIsInstance(response.data["uuid"], str)
        self.assertIsInstance(response.data["scope_name"], str)
        self.assertIsInstance(response.data["scope_uuid"], str)


class InvitationUpdateTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        self.invitation = factories.CustomerInvitationFactory(
            scope=self.customer,
            role=CustomerRole.OWNER,
            created_by=self.project_admin,
            email="original@example.com",
        )
        self.project_invitation = factories.ProjectInvitationFactory(
            scope=self.project,
            role=ProjectRole.ADMIN,
            created_by=self.project_admin,
            email="project@example.com",
        )

    def test_customer_owner_can_update_invitation_email(self):
        """Test that customer owner can update invitation email"""
        self.client.force_authenticate(user=self.customer_owner)
        new_email = "updated@example.com"

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"email": new_email}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.email, new_email)

    def test_customer_owner_can_update_invitation_role_within_same_scope(self):
        """Test that customer owner can update role within the same scope type"""
        self.client.force_authenticate(user=self.customer_owner)

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"role": CustomerRole.SUPPORT.uuid.hex}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.role, CustomerRole.SUPPORT)

    def test_cannot_update_role_to_different_scope_type(self):
        """Test that role cannot be changed to incompatible scope type"""
        self.client.force_authenticate(user=self.customer_owner)

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {
            "role": ProjectRole.ADMIN.uuid.hex
        }  # Project role for customer invitation

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(
            "Role and scope should belong to the same content type", str(response.data)
        )

    @override_config(ONLY_ONE_PROJECT_MANAGER=True)
    def test_cannot_update_invitation_role_to_manager_when_limit_reached(self):
        self.client.force_authenticate(user=self.customer_owner)

        url = factories.ProjectInvitationFactory.get_url(self.project_invitation)
        response = self.client.patch(url, {"role": ProjectRole.MANAGER.uuid.hex})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["non_field_errors"][0],
            "Project already has an active project manager.",
        )

    def test_cannot_update_accepted_invitation(self):
        """Test that accepted invitations cannot be updated"""
        self.invitation.state = InvitationState.ACCEPTED
        self.invitation.save()

        self.client.force_authenticate(user=self.customer_owner)

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"email": "new@example.com"}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Only pending invitations can be edited", str(response.data))

    def test_cannot_update_canceled_invitation(self):
        """Test that canceled invitations cannot be updated"""
        self.invitation.state = InvitationState.CANCELED
        self.invitation.save()

        self.client.force_authenticate(user=self.customer_owner)

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"email": "new@example.com"}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Only pending invitations can be edited", str(response.data))

    def test_user_without_permission_cannot_update_invitation(self):
        """Test that user without management permission cannot update invitation"""
        self.client.force_authenticate(user=self.user)

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"email": "new@example.com"}

        response = self.client.patch(url, payload)

        # Users without permission get 404 because invitation filtering prevents them from seeing it
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_event_names_the_invitation_by_its_former_email(self):
        self.client.force_authenticate(user=self.customer_owner)
        url = factories.CustomerInvitationFactory.get_url(self.invitation)

        response = self.client.patch(url, {"email": "updated@example.com"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = logging_models.Event.objects.get(event_type="user_invitation_updated")
        self.assertIn("Invitation to original@example.com", event.message)
        self.assertIn("original@example.com → updated@example.com", event.message)

    def test_invitee_cannot_update_invitation_even_with_invalid_data(self):
        # The invitee sees the invitation but may not manage it, so the
        # request is refused before its data is validated.
        self.user.email = self.project_invitation.email
        self.user.save()
        self.client.force_authenticate(user=self.user)
        url = factories.ProjectInvitationFactory.get_url(self.project_invitation)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

        response = self.client.patch(url, {"email": "not-an-email"})

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_staff_can_update_any_invitation(self):
        """Test that staff users can update any invitation"""
        self.client.force_authenticate(user=self.staff)
        new_email = "staff-updated@example.com"

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {"email": new_email}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.email, new_email)

    def test_project_manager_can_update_project_invitation(self):
        """Test that project manager can update project invitations"""
        self.client.force_authenticate(user=self.project_manager)
        new_email = "project-updated@example.com"

        url = factories.ProjectInvitationFactory.get_url(self.project_invitation)
        payload = {"email": new_email}

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.project_invitation.refresh_from_db()
        self.assertEqual(self.project_invitation.email, new_email)

    def test_project_admin_cannot_update_project_invitation(self):
        """Test that project admin cannot update project invitations"""
        self.client.force_authenticate(user=self.project_admin)
        new_email = "project-updated@example.com"

        url = factories.ProjectInvitationFactory.get_url(self.project_invitation)
        payload = {"email": new_email}

        response = self.client.patch(url, payload)

        # Users without permission get 404 because invitation existence is hidden
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_update_multiple_fields_at_once(self):
        """Test that multiple fields can be updated in a single request"""
        self.client.force_authenticate(user=self.customer_owner)
        new_email = "multi-updated@example.com"

        url = factories.CustomerInvitationFactory.get_url(self.invitation)
        payload = {
            "email": new_email,
            "role": CustomerRole.SUPPORT.uuid.hex,
        }

        response = self.client.patch(url, payload)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.invitation.refresh_from_db()
        self.assertEqual(self.invitation.email, new_email)
        self.assertEqual(self.invitation.role, CustomerRole.SUPPORT)


class IsPermanentWebhookErrorTest(test.APITestCase):
    def test_returns_true_for_4xx_errors(self):
        """4xx HTTP errors are permanent and should not be retried."""
        test_cases = [
            'Invitation sending has failed: 400, {"error": "Bad request"}',
            "Invitation sending has failed: 401, Unauthorized",
            "Invitation sending has failed: 403, Forbidden",
            "Invitation sending has failed: 404, Not Found",
            'Invitation sending has failed: 409, {"errorType":"error","message":"User is disabled"}',
            "Invitation sending has failed: 410, Gone",
            "Invitation sending has failed: 422, Unprocessable Entity",
        ]
        for error_message in test_cases:
            with self.subTest(error_message=error_message):
                self.assertTrue(tasks.is_permanent_webhook_error(error_message))

    def test_returns_false_for_5xx_errors(self):
        """5xx HTTP errors are temporary and should be retried."""
        test_cases = [
            "Invitation sending has failed: 500, Internal Server Error",
            "Invitation sending has failed: 502, Bad Gateway",
            "Invitation sending has failed: 503, Service Unavailable",
            "Invitation sending has failed: 504, Gateway Timeout",
        ]
        for error_message in test_cases:
            with self.subTest(error_message=error_message):
                self.assertFalse(tasks.is_permanent_webhook_error(error_message))

    def test_returns_false_for_empty_or_none(self):
        """Empty or None error messages should not be treated as permanent errors."""
        self.assertFalse(tasks.is_permanent_webhook_error(""))
        self.assertFalse(tasks.is_permanent_webhook_error(None))

    def test_returns_false_for_non_http_errors(self):
        """Non-HTTP error messages should not be treated as permanent errors."""
        test_cases = [
            "Connection refused",
            "Unable to fetch access token",
            "Network timeout",
            "SMTP error",
        ]
        for error_message in test_cases:
            with self.subTest(error_message=error_message):
                self.assertFalse(tasks.is_permanent_webhook_error(error_message))


class InvitationResendStuckTaskTest(test.APITestCase):
    def setUp(self):
        self.sender = structure_factories.UserFactory()

    def test_reconciles_pending_scheduled_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.SCHEDULED,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()

            process.delay.assert_called_once_with(
                invitation.uuid.hex,
                self.sender.full_name or self.sender.username,
            )

    def test_reconciles_pending_erred_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.ERRED,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_called_once_with(
                invitation.uuid.hex,
                self.sender.full_name or self.sender.username,
            )

    def test_does_not_resend_invitation_in_ok_state(self):
        factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.OK,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_not_called()

    def test_skips_expired_invitations(self):
        factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.SCHEDULED,
            created_by=self.sender,
            created=timezone.now()
            - settings.WALDUR_CORE["INVITATION_LIFETIME"]
            - timedelta(days=1),
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_not_called()

    def test_skips_invitations_with_permanent_webhook_errors(self):
        """Invitations with 4xx HTTP errors from webhooks should not be retried."""
        factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.ERRED,
            created_by=self.sender,
            error_message='Invitation sending has failed: 409, {"errorType":"error","message":"User with email test@example.com is disabled","data":null}',
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_not_called()

    def test_retries_invitations_with_temporary_webhook_errors(self):
        """Invitations with 5xx HTTP errors from webhooks should be retried."""
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.ERRED,
            created_by=self.sender,
            error_message="Invitation sending has failed: 500, Internal Server Error",
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_called_once_with(
                invitation.uuid.hex,
                self.sender.full_name or self.sender.username,
            )

    def test_skips_soft_deleted_project_invitation(self):
        """Stuck invites for terminated projects must not be reprocessed."""
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            execution_state=models.Invitation.ExecutionState.SCHEDULED,
            created_by=self.sender,
        )
        present(invitation.scope).delete()
        self.assertTrue(present(invitation.scope).is_removed)

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            tasks.resend_stuck_invitations()
            process.delay.assert_not_called()


class ProcessInvitationTaskTest(test.APITestCase):
    def setUp(self):
        self.sender = structure_factories.UserFactory()

    def test_sends_a_pending_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with (
            mock.patch("waldur_core.users.tasks.send_invitation_created") as send,
            mock.patch("waldur_core.users.tasks.get_or_create_user") as create_user,
        ):
            tasks.process_invitation(invitation.uuid.hex, self.sender.full_name)

        send.assert_called_once_with(invitation.uuid.hex, self.sender.full_name)
        create_user.assert_not_called()

    @override_waldur_core_settings(INVITATION_CREATE_MISSING_USER=True)
    def test_pending_invitation_creates_the_missing_user(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with (
            mock.patch("waldur_core.users.tasks.send_invitation_created") as send,
            mock.patch("waldur_core.users.tasks.get_or_create_user") as create_user,
        ):
            tasks.process_invitation(invitation.uuid.hex, self.sender.full_name)

        create_user.assert_called_once_with(invitation.uuid.hex, self.sender.full_name)
        send.assert_not_called()

    def test_does_not_send_a_pending_project_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )

        with (
            mock.patch("waldur_core.users.tasks.send_invitation_created") as send,
            mock.patch("waldur_core.users.tasks.get_or_create_user") as create_user,
        ):
            tasks.process_invitation(invitation.uuid.hex, "OpenPortal")

        send.assert_not_called()
        create_user.assert_not_called()
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)
        self.assertEqual(
            invitation.execution_state, models.Invitation.ExecutionState.SCHEDULED
        )

    @override_waldur_core_settings(INVITATION_CREATE_MISSING_USER=True)
    def test_does_not_create_a_user_for_a_pending_project_invitation(self):
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING_PROJECT,
            email="waiting@example.com",
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.broadcast_mail") as mail:
            tasks.process_invitation(invitation.uuid.hex, "OpenPortal")

        mail.assert_not_called()
        self.assertFalse(
            core_models.User.objects.filter(email="waiting@example.com").exists()
        )

    def test_sends_once_the_project_has_started(self):
        project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() - timedelta(days=1)
        )
        invitation = factories.ProjectInvitationFactory(
            scope=project,
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )

        # The callback is registered with on_commit. It has to run while the
        # mock is still in place; exiting the patch first would restore the
        # real task before captureOnCommitCallbacks executes it.
        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                tasks.process_pending_project_invitations()

        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)
        process.delay.assert_called_once_with(
            invitation.uuid.hex,
            self.sender.full_name or self.sender.username,
        )

    def test_future_project_invitation_stays_unsent(self):
        project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        invitation = factories.ProjectInvitationFactory(
            scope=project,
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                tasks.process_pending_project_invitations()

        process.delay.assert_not_called()
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)

    def test_organisation_setting_sends_a_future_invitation(self):
        allowed = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        allowed.customer.allow_project_invitations_before_start = True
        allowed.customer.save(update_fields=["allow_project_invitations_before_start"])
        held = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        released = factories.ProjectInvitationFactory(
            scope=allowed,
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )
        waiting = factories.ProjectInvitationFactory(
            scope=held,
            email="still-waiting@example.com",
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                tasks.process_pending_project_invitations()

        released.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(released.state, InvitationState.PENDING)
        self.assertEqual(waiting.state, InvitationState.PENDING_PROJECT)
        process.delay.assert_called_once_with(
            released.uuid.hex,
            self.sender.full_name or self.sender.username,
        )

    def test_each_due_invitation_is_sent(self):
        project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() - timedelta(days=1)
        )
        ada = structure_factories.UserFactory(first_name="Ada", last_name="Lovelace")
        alan = structure_factories.UserFactory(first_name="Alan", last_name="Turing")
        first = factories.ProjectInvitationFactory(
            scope=project,
            email="ada@example.com",
            state=InvitationState.PENDING_PROJECT,
            created_by=ada,
        )
        second = factories.ProjectInvitationFactory(
            scope=project,
            email="alan@example.com",
            state=InvitationState.PENDING_PROJECT,
            created_by=alan,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                tasks.process_pending_project_invitations()

        process.delay.assert_has_calls(
            [
                mock.call(first.uuid.hex, ada.full_name),
                mock.call(second.uuid.hex, alan.full_name),
            ],
            any_order=True,
        )
        self.assertEqual(process.delay.call_count, 2)

    def test_two_releases_of_the_same_invitation_send_once(self):
        project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() - timedelta(days=1)
        )
        invitation = factories.ProjectInvitationFactory(
            scope=project,
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )
        first = models.Invitation.objects.get(pk=invitation.pk)
        second = models.Invitation.objects.get(pk=invitation.pk)

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                tasks.queue_pending_project_invitations([first])
                tasks.queue_pending_project_invitations([second])

        self.assertEqual(process.delay.call_count, 1)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)

    def test_enabling_early_acceptance_sends_held_invitations_immediately(self):
        allowed_project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        other_project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        released = factories.ProjectInvitationFactory(
            scope=allowed_project,
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )
        waiting = factories.ProjectInvitationFactory(
            scope=other_project,
            email="still-waiting@example.com",
            state=InvitationState.PENDING_PROJECT,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                customer = allowed_project.customer
                customer.allow_project_invitations_before_start = True
                customer.save()

        released.refresh_from_db()
        waiting.refresh_from_db()
        self.assertEqual(released.state, InvitationState.PENDING)
        self.assertEqual(waiting.state, InvitationState.PENDING_PROJECT)
        process.delay.assert_called_once_with(
            released.uuid.hex,
            self.sender.full_name or self.sender.username,
        )

    def test_disabling_early_acceptance_leaves_a_sent_invitation_acceptable(self):
        project = structure_factories.ProjectFactory(
            start_date=timezone.now().date() + timedelta(days=7)
        )
        project.customer.allow_project_invitations_before_start = True
        project.customer.save(update_fields=["allow_project_invitations_before_start"])
        invitation = factories.ProjectInvitationFactory(
            scope=project,
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.tasks.process_invitation") as process:
            with self.captureOnCommitCallbacks(execute=True):
                project.customer.allow_project_invitations_before_start = False
                project.customer.save()

        process.delay.assert_not_called()
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.PENDING)

    def test_project_invitation_mail_names_a_future_start_date(self):
        start = timezone.now().date() + timedelta(days=40)
        project = structure_factories.ProjectFactory(start_date=start)
        invitation = factories.ProjectInvitationFactory(scope=project)
        context = get_invitation_context(invitation, "Ada Lovelace")
        context["link"] = "https://example.test/invite"
        text = render_to_string("users/invitation_created_message.txt", context)
        html = render_to_string("users/invitation_created_message.html", context)
        approved_text = render_to_string(
            "users/invitation_approved_message.txt", context
        )
        approved_html = render_to_string(
            "users/invitation_approved_message.html", context
        )
        formatted = date_format(start, "j F Y")
        self.assertIn(formatted, text)
        self.assertIn(formatted, html)
        self.assertIn(formatted, approved_text)
        self.assertIn(formatted, approved_html)

    def test_project_invitation_mail_omits_a_start_date_that_has_arrived(self):
        for start in (
            timezone.now().date() - timedelta(days=1),
            timezone.now().date(),
        ):
            project = structure_factories.ProjectFactory(start_date=start)
            invitation = factories.ProjectInvitationFactory(scope=project)
            context = get_invitation_context(invitation, "Ada Lovelace")
            context["link"] = "https://example.test/invite"
            text = render_to_string("users/invitation_created_message.txt", context)
            html = render_to_string("users/invitation_created_message.html", context)
            approved_text = render_to_string(
                "users/invitation_approved_message.txt", context
            )
            approved_html = render_to_string(
                "users/invitation_approved_message.html", context
            )
            self.assertNotIn("starts on", text)
            self.assertNotIn("starts on", html)
            self.assertNotIn("starts on", approved_text)
            self.assertNotIn("starts on", approved_html)

    def test_customer_invitation_mail_has_no_project_start_line(self):
        invitation = factories.CustomerInvitationFactory()
        context = get_invitation_context(invitation, "Ada Lovelace")
        context["link"] = "https://example.test/invite"
        text = render_to_string("users/invitation_created_message.txt", context)
        approved_text = render_to_string(
            "users/invitation_approved_message.txt", context
        )
        self.assertNotIn("starts on", text)
        self.assertNotIn("starts on", approved_text)


class InvitationWebhookScopeTest(test.APITestCase):
    """Tests for webhook scope filtering - webhooks only support project invitations."""

    def setUp(self):
        self.sender = structure_factories.UserFactory()

    @override_waldur_core_settings(
        INVITATION_USE_WEBHOOKS=True,
        INVITATION_WEBHOOK_URL="https://example.com/webhook",
    )
    def test_project_invitation_uses_webhook_when_enabled(self):
        """Project invitations should be sent via webhook when webhooks are enabled."""
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with mock.patch("waldur_core.users.utils.post_invitation_to_url") as mock_post:
            tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)
            mock_post.assert_called_once()

    @override_waldur_core_settings(INVITATION_USE_WEBHOOKS=True)
    def test_customer_invitation_falls_back_to_email_when_webhooks_enabled(self):
        """Customer invitations should fall back to email even when webhooks are enabled."""
        invitation = factories.CustomerInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with (
            mock.patch(
                "waldur_core.users.utils.post_invitation_to_url"
            ) as mock_webhook,
            mock.patch("waldur_core.users.tasks.broadcast_mail") as mock_email,
        ):
            tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)
            mock_webhook.assert_not_called()
            mock_email.assert_called_once()

    @override_waldur_core_settings(INVITATION_USE_WEBHOOKS=False)
    def test_project_invitation_uses_email_when_webhooks_disabled(self):
        """Project invitations should use email when webhooks are disabled."""
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

        with (
            mock.patch(
                "waldur_core.users.utils.post_invitation_to_url"
            ) as mock_webhook,
            mock.patch("waldur_core.users.tasks.broadcast_mail") as mock_email,
        ):
            tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)
            mock_webhook.assert_not_called()
            mock_email.assert_called_once()

    @override_waldur_core_settings(INVITATION_USE_WEBHOOKS=False)
    def test_send_invitation_created_skips_soft_deleted_project(self):
        """Do not email invites whose project scope has been soft-deleted."""
        invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )
        present(invitation.scope).delete()
        self.assertTrue(present(invitation.scope).is_removed)

        with mock.patch("waldur_core.users.tasks.broadcast_mail") as mock_email:
            tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)
            mock_email.assert_not_called()

        invitation.refresh_from_db()
        self.assertEqual(
            invitation.execution_state, models.Invitation.ExecutionState.ERRED
        )
        self.assertIn("deleted or terminated", invitation.error_message)


class InvitationOrgScopedRoleTest(test.APITestCase):
    """Invitation creation respects per-organization role availability/concealment.

    Plain APITestCase (not the APITransactionTestCase-based BaseInvitationTest):
    these are ordinary request/response assertions with no transaction-boundary
    semantics, so they don't need table truncation between tests.
    """

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer = structure_factories.CustomerFactory()
        self.second_customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.customer)

    def _project_clone_for(self, customer):
        customer_ct = ContentType.objects.get_for_model(Customer)
        role = Role.objects.create(
            name=f"PROJECT.{customer.uuid.hex}.CLONE",
            content_type=ContentType.objects.get_for_model(Project),
            is_system_role=False,
        )
        RoleAvailability.objects.create(
            role=role, content_type=customer_ct, object_id=customer.id
        )
        return role

    def _post_invitation(self, role):
        self.client.force_authenticate(user=self.staff)
        payload = {
            "email": f"invite-{uuid4().hex}@example.com",
            "scope": structure_factories.ProjectFactory.get_url(self.project),
            "role": role.uuid.hex,
        }
        return self.client.post(
            factories.InvitationBaseFactory.get_list_url(), data=payload
        )

    def test_cannot_invite_with_another_orgs_clone(self):
        clone = self._project_clone_for(self.second_customer)
        response = self._post_invitation(clone)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_can_invite_with_own_orgs_clone(self):
        clone = self._project_clone_for(self.customer)
        response = self._post_invitation(clone)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_cannot_invite_with_concealed_role(self):
        CustomerRoleConcealment.objects.create(
            role=ProjectRole.ADMIN,
            content_type=ContentType.objects.get_for_model(Customer),
            object_id=self.customer.id,
        )
        response = self._post_invitation(ProjectRole.ADMIN)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_system_role_invitation_still_works(self):
        response = self._post_invitation(ProjectRole.MANAGER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


@override_settings(task_always_eager=True)
@override_config(HOMEPORT_URL="https://example.com/")
class CallAndProposalInvitationTemplateTest(test.APITestCase):
    """Calls and proposals render their own invitation emails.

    The shared users.invitation_created template is phrased for organization and
    project roles, which reads wrong for the call for proposals workflow.
    """

    def setUp(self):
        # The call and proposal notifications are seeded by a data migration,
        # so they are enabled in place rather than created from scratch.
        for event_type in (
            "invitation_created",
            "call_invitation_created",
            "proposal_invitation_created",
        ):
            core_models.Notification.objects.update_or_create(
                key=f"users.{event_type}", defaults={"enabled": True}
            )
        self.sender = structure_factories.UserFactory()

    def _create_call_invitation(self):
        call = CallFactory()
        return models.Invitation.objects.create(
            email="manager@example.com",
            scope=call,
            customer=call.manager.customer,
            role=CallRole.MANAGER,
            created_by=self.sender,
        )

    def _create_proposal_invitation(self):
        proposal = ProposalFactory()
        return models.Invitation.objects.create(
            email="member@example.com",
            scope=proposal,
            customer=proposal.round.call.manager.customer,
            role=ProposalRole.MEMBER,
            created_by=self.sender,
        )

    def test_call_invitation_uses_call_template(self):
        invitation = self._create_call_invitation()

        tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            f'Invitation to the call "{invitation.scope.name}"', message.subject
        )
        self.assertIn("call for proposals", message.body)
        self.assertIn(invitation.scope.manager.customer.name, message.body)

    def test_proposal_invitation_uses_proposal_template(self):
        invitation = self._create_proposal_invitation()

        tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            f'Invitation to the proposal "{invitation.scope.name}"', message.subject
        )
        self.assertIn("team of the proposal", message.body)
        self.assertIn(invitation.scope.round.call.name, message.body)

    def test_proposal_invitation_links_to_proposal_page(self):
        invitation = self._create_proposal_invitation()

        tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(
            f"proposals/{invitation.scope.uuid.hex}/",
            mail.outbox[0].body,
        )

    def test_project_invitation_still_uses_shared_template(self):
        invitation = factories.ProjectInvitationFactory(created_by=self.sender)

        tasks.send_invitation_created(invitation.uuid.hex, self.sender.full_name)

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            f"Invitation to {present(invitation.scope).name} project", message.subject
        )
        self.assertIn("has invited you to join", message.body)

    def test_proposal_invitation_reminder_uses_proposal_template(self):
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        invitation = self._create_proposal_invitation()

        with self.settings(WALDUR_CORE=waldur_section):
            models.Invitation.objects.filter(pk=invitation.pk).update(
                created=timezone.now()
                - waldur_section["INVITATION_LIFETIME"]
                + timedelta(days=1)
            )
            tasks.send_reminder_for_pending_invitations()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(
            f'REMINDER: Invitation to the proposal "{invitation.scope.name}"',
            message.subject,
        )
        self.assertIn(invitation.scope.round.call.name, message.body)


INVITATION_WEBHOOK_URL = "https://hooks.example.com/invitations"
INVITATION_WEBHOOK_TOKEN_URL = "https://keycloak.example.com/token"


@override_waldur_core_settings(
    INVITATION_USE_WEBHOOKS=True,
    INVITATION_WEBHOOK_URL=INVITATION_WEBHOOK_URL,
    INVITATION_WEBHOOK_TOKEN_URL=INVITATION_WEBHOOK_TOKEN_URL,
    INVITATION_WEBHOOK_TOKEN_CLIENT_ID="client-id",
    INVITATION_WEBHOOK_TOKEN_SECRET="client-secret",
    # Not the default, so the assertions prove the setting is what is read.
    USER_MANAGEMENT_API_TIMEOUT=17,
)
class InvitationWebhookRequestTest(test.APITestCase):
    """The webhook itself, over HTTP: token request, invitation POST, timeout."""

    def setUp(self):
        self.sender = structure_factories.UserFactory()
        self.invitation = factories.ProjectInvitationFactory(
            state=InvitationState.PENDING,
            created_by=self.sender,
        )

    def send(self):
        tasks.send_invitation_created(self.invitation.uuid.hex, self.sender.full_name)
        self.invitation.refresh_from_db()

    def mock_token(self):
        return respx.post(INVITATION_WEBHOOK_TOKEN_URL).mock(
            return_value=httpx.Response(200, json={"access_token": "token"})
        )

    @respx.mock
    def test_invitation_is_posted_with_token_and_timeout(self):
        token_route = self.mock_token()
        hook_route = respx.post(INVITATION_WEBHOOK_URL).mock(
            return_value=httpx.Response(201, json={})
        )

        self.send()

        self.assertEqual(
            self.invitation.execution_state, models.Invitation.ExecutionState.OK
        )
        request = hook_route.calls.last.request
        self.assertEqual(request.headers["Authorization"], "Bearer token")
        self.assertIn(self.invitation.email, request.content.decode())
        for route in (token_route, hook_route):
            self.assertEqual(
                route.calls.last.request.extensions["timeout"],
                {"connect": 17, "read": 17, "write": 17, "pool": 17},
            )

    @respx.mock
    def test_client_error_is_stored_as_permanent_failure(self):
        self.mock_token()
        respx.post(INVITATION_WEBHOOK_URL).mock(
            return_value=httpx.Response(409, text="User is disabled")
        )

        self.send()

        self.assertEqual(
            self.invitation.execution_state, models.Invitation.ExecutionState.ERRED
        )
        self.assertEqual(
            self.invitation.error_message,
            "Invitation sending has failed: 409, User is disabled",
        )
        self.assertTrue(tasks.is_permanent_webhook_error(self.invitation.error_message))

    @respx.mock
    def test_timeout_marks_invitation_erred_and_retryable(self):
        self.mock_token()
        respx.post(INVITATION_WEBHOOK_URL).mock(
            side_effect=httpx.ReadTimeout("The read operation timed out")
        )

        self.send()

        self.assertEqual(
            self.invitation.execution_state, models.Invitation.ExecutionState.ERRED
        )
        self.assertIn("timed out", self.invitation.error_message)
        self.assertFalse(
            tasks.is_permanent_webhook_error(self.invitation.error_message)
        )

    @respx.mock
    def test_token_failure_does_not_post_invitation(self):
        respx.post(INVITATION_WEBHOOK_TOKEN_URL).mock(
            return_value=httpx.Response(401, text="invalid_client")
        )
        hook_route = respx.post(INVITATION_WEBHOOK_URL)

        self.send()

        self.assertFalse(hook_route.called)
        self.assertEqual(
            self.invitation.execution_state, models.Invitation.ExecutionState.ERRED
        )
        self.assertIn("Unable to fetch access token", self.invitation.error_message)
