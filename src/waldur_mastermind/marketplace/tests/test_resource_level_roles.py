"""Users whose only role is on a marketplace Resource or ResourceProject.

Such a user sees the resource and its parents. With a role on the resource
(or above) they see all of its resource projects; with roles only on resource
projects they see just those. They belong to the resource's team and may be
linked to its robot accounts, but they get no offering account.
"""

import datetime
from unittest import mock

from ddt import data, ddt
from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import status, test
from rest_framework.exceptions import ValidationError
from rest_framework.reverse import reverse
from rest_framework.test import APIRequestFactory

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import (
    RoleChange,
    add_user,
    has_user,
    validate_role_change,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.models import Invitation
from waldur_core.users.utils import can_manage_invitation_with
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.accounts import utils as accounts_utils
from waldur_mastermind.marketplace.enums import SITE_AGENT_OFFERING, ResourceStates
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures


def _rp_url(rp, action=None):
    url = "http://testserver" + reverse(
        "marketplace-resource-project-detail", kwargs={"uuid": rp.uuid.hex}
    )
    return url if action is None else url + action + "/"


class ResourceLevelRolesTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.project = self.resource.project
        self.rp_a = models.ResourceProject.objects.create(
            resource=self.resource, name="Project A"
        )
        self.rp_b = models.ResourceProject.objects.create(
            resource=self.resource, name="Project B"
        )

        rp_ct = ContentType.objects.get_for_model(models.ResourceProject)
        resource_ct = ContentType.objects.get_for_model(models.Resource)
        self.rp_role = Role.objects.create(
            name="Project Member", content_type=rp_ct, is_system_role=False
        )
        self.resource_role = Role.objects.create(
            name="Cluster Admin", content_type=resource_ct, is_system_role=False
        )

        # Only a role on resource project A.
        self.rp_user = structure_factories.UserFactory(username="rp-user")
        add_user(self.rp_a, self.rp_user, self.rp_role)

        # Only a role on the resource itself.
        self.resource_user = structure_factories.UserFactory(username="r-user")
        add_user(self.resource, self.resource_user, self.resource_role)


class ResourceProjectSiblingVisibilityTest(ResourceLevelRolesTest):
    def _listed(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            "/api/marketplace-resource-projects/",
            {"resource_uuid": self.resource.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["uuid"] for row in response.data}

    def test_resource_project_only_user_lists_only_own_resource_project(self):
        self.assertEqual(self._listed(self.rp_user), {self.rp_a.uuid.hex})

    def test_resource_project_only_user_cannot_get_sibling(self):
        self.client.force_authenticate(self.rp_user)
        response = self.client.get(_rp_url(self.rp_a))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        response = self.client.get(_rp_url(self.rp_b))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_resource_project_only_user_lists_users_of_own_resource_project(self):
        self.client.force_authenticate(self.rp_user)
        response = self.client.get(_rp_url(self.rp_a, "list_users"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [row["user_uuid"] for row in response.data], [self.rp_user.uuid.hex]
        )
        response = self.client.get(_rp_url(self.rp_b, "list_users"))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_resource_project_only_user_still_sees_resource(self):
        self.client.force_authenticate(self.rp_user)
        response = self.client.get(factories.ResourceFactory.get_url(self.resource))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_users_with_role_on_resource_or_above_list_all(self):
        expected = {self.rp_a.uuid.hex, self.rp_b.uuid.hex}
        for user in (
            self.resource_user,
            self.fixture.admin,
            self.fixture.manager,
            self.fixture.owner,
        ):
            self.assertEqual(self._listed(user), expected, user)

    def test_resource_role_and_resource_project_role_lists_all(self):
        add_user(self.resource, self.rp_user, self.resource_role)
        self.assertEqual(
            self._listed(self.rp_user), {self.rp_a.uuid.hex, self.rp_b.uuid.hex}
        )

    def test_project_role_and_resource_project_role_lists_all(self):
        self.project.add_user(self.rp_user, ProjectRole.MEMBER)
        self.assertEqual(
            self._listed(self.rp_user), {self.rp_a.uuid.hex, self.rp_b.uuid.hex}
        )

    def test_staff_lists_all(self):
        self.assertEqual(
            self._listed(self.fixture.staff), {self.rp_a.uuid.hex, self.rp_b.uuid.hex}
        )


class ResourceTeamTest(ResourceLevelRolesTest):
    def _team(self, user, url):
        self.client.force_authenticate(user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def _assert_team_includes_resource_level_members(self, rows):
        by_username = {row["username"]: row for row in rows}
        self.assertEqual(len(rows), len(by_username), "duplicate team rows")
        self.assertEqual(by_username["r-user"]["role"], "Cluster Admin")
        self.assertEqual(by_username["rp-user"]["role"], "Project Member")
        self.assertEqual(
            by_username[self.fixture.admin.username]["role"],
            ProjectRole.ADMIN.name,
        )

    def test_consumer_team_includes_resource_level_members(self):
        self.fixture.admin
        rows = self._team(
            self.fixture.owner, factories.ResourceFactory.get_url(self.resource, "team")
        )
        self._assert_team_includes_resource_level_members(rows)

    def test_provider_team_lists_the_project_team_only(self):
        # The site agent's Waldur-to-Waldur federation adds everyone the
        # provider team lists to the remote project, and roles held only on a
        # resource or its resource projects are never pushed to a remote
        # Waldur.
        self.fixture.admin
        rows = self._team(
            self.fixture.offering_owner,
            factories.ResourceFactory.get_provider_resource_url(self.resource, "team"),
        )
        usernames = {row["username"] for row in rows}
        self.assertIn(self.fixture.admin.username, usernames)
        self.assertNotIn("r-user", usernames)
        self.assertNotIn("rp-user", usernames)

    def test_deactivated_users_are_not_in_the_team(self):
        self.rp_user.is_active = False
        self.rp_user.save(update_fields=["is_active"])
        self.assertNotIn(
            self.rp_user.id,
            set(accounts_utils.get_resource_role_user_ids(self.resource)),
        )
        rows = self._team(
            self.fixture.owner, factories.ResourceFactory.get_url(self.resource, "team")
        )
        self.assertNotIn("rp-user", {row["username"] for row in rows})
        self.assertNotIn(
            self.rp_user,
            set(accounts_utils.get_robot_account_linkable_users(self.resource)),
        )

    def test_project_role_takes_precedence_and_is_not_duplicated(self):
        add_user(self.rp_a, self.fixture.admin, self.rp_role)
        add_user(self.resource, self.fixture.admin, self.resource_role)
        rows = self._team(
            self.fixture.owner, factories.ResourceFactory.get_url(self.resource, "team")
        )
        admin_rows = [r for r in rows if r["username"] == self.fixture.admin.username]
        self.assertEqual(len(admin_rows), 1)
        self.assertEqual(admin_rows[0]["role"], ProjectRole.ADMIN.name)

    def test_role_on_removed_resource_project_does_not_count(self):
        self.rp_a.delete(soft=True)
        rows = self._team(
            self.fixture.owner, factories.ResourceFactory.get_url(self.resource, "team")
        )
        self.assertNotIn("rp-user", {row["username"] for row in rows})

    def test_role_on_other_resource_does_not_count(self):
        other = factories.ResourceFactory(project=self.project)
        self.assertNotIn(
            self.resource_user, accounts_utils.get_resource_team_users(other).distinct()
        )


class RobotAccountResourceLevelUsersTest(ResourceLevelRolesTest):
    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT)

    def _create(self, **extra):
        self.client.force_authenticate(self.fixture.service_owner)
        return self.client.post(
            factories.RobotAccountFactory.get_list_url(),
            {
                "resource": factories.ResourceFactory.get_url(self.resource),
                "type": "cicd",
                **extra,
            },
        )

    def test_resource_only_user_can_be_linked(self):
        response = self._create(
            users=[structure_factories.UserFactory.get_url(self.resource_user)],
            responsible_user=structure_factories.UserFactory.get_url(
                self.resource_user
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_resource_project_only_user_can_be_linked(self):
        response = self._create(
            users=[structure_factories.UserFactory.get_url(self.rp_user)]
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_unrelated_user_cannot_be_linked(self):
        outsider = structure_factories.UserFactory()
        response = self._create(
            users=[structure_factories.UserFactory.get_url(outsider)]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_linkable_users_include_resource_level_members(self):
        users = set(accounts_utils.get_robot_account_linkable_users(self.resource))
        self.assertIn(self.resource_user, users)
        self.assertIn(self.rp_user, users)


class ResourceLevelRolesCreateNoOfferingUserTest(ResourceLevelRolesTest):
    def setUp(self):
        super().setUp()
        offering = self.resource.offering
        offering.type = SITE_AGENT_OFFERING
        offering.plugin_options = {"service_provider_can_create_offering_user": True}
        offering.save()
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.offering = offering
        self.user = structure_factories.UserFactory()

    def _offering_users(self):
        return models.OfferingUser.objects.filter(
            user=self.user, offering=self.offering
        )

    def _grant(self, scope, role):
        # Run the offering-user task the grant queues at once.
        task = accounts_tasks.create_or_restore_offering_users_for_user
        with (
            mock.patch.object(task, "delay", side_effect=task) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            add_user(scope, self.user, role)
        return delay

    def test_project_role_creates_offering_user(self):
        # Control: the setup does create offering accounts from project roles.
        delay = self._grant(self.project, ProjectRole.MEMBER)
        self.assertTrue(delay.called)
        self.assertTrue(self._offering_users().exists())

    def test_resource_role_creates_no_offering_user(self):
        delay = self._grant(self.resource, self.resource_role)
        self.assertFalse(delay.called)
        self.assertFalse(self._offering_users().exists())

    def test_resource_project_role_creates_no_offering_user(self):
        delay = self._grant(self.rp_a, self.rp_role)
        self.assertFalse(delay.called)
        self.assertFalse(self._offering_users().exists())


@ddt
class ProjectManagerManagesResourceTeamsTest(ResourceLevelRolesTest):
    """Project roles holding the resource / resource-project team permissions
    (manager, admin and principal investigator in permissions.yaml) run the
    teams of the project's resources and resource projects."""

    PERMISSIONS = (
        PermissionEnum.CREATE_RESOURCE_PERMISSION,
        PermissionEnum.UPDATE_RESOURCE_PERMISSION,
        PermissionEnum.DELETE_RESOURCE_PERMISSION,
        PermissionEnum.CREATE_RESOURCE_PROJECT_PERMISSION,
        PermissionEnum.UPDATE_RESOURCE_PROJECT_PERMISSION,
        PermissionEnum.DELETE_RESOURCE_PROJECT_PERMISSION,
    )

    def setUp(self):
        super().setUp()
        # CI runs without permissions.yaml: grant what it gives these roles.
        for role in (
            ProjectRole.MANAGER,
            ProjectRole.ADMIN,
            ProjectRole.PRINCIPAL_INVESTIGATOR,
        ):
            for permission in (*self.PERMISSIONS, PermissionEnum.LIST_RESOURCES):
                role.add_permission(permission)
        self.target = structure_factories.UserFactory()

    def _holder(self, role_name):
        holder = structure_factories.UserFactory()
        self.project.add_user(holder, getattr(ProjectRole, role_name))
        return holder

    def _post(self, caller, url, action, role, **extra):
        self.client.force_authenticate(caller)
        return self.client.post(
            url + action + "/",
            {"role": role.uuid.hex, "user": self.target.uuid.hex, **extra},
        )

    def _manage(self, caller, url, role):
        """Grant, change and revoke ``role``; the status of each step."""
        return [
            self._post(caller, url, "add_user", role).status_code,
            self._post(
                caller, url, "update_user", role, expiration_time="2099-01-01T00:00:00Z"
            ).status_code,
            self._post(caller, url, "delete_user", role).status_code,
        ]

    def _rp(self):
        return _rp_url(self.rp_a)

    def _resource(self):
        return "http://testserver" + factories.ResourceFactory.get_url(self.resource)

    @data("MANAGER", "ADMIN", "PRINCIPAL_INVESTIGATOR")
    def test_project_role_manages_resource_project_team(self, role_name):
        self.assertEqual(
            self._manage(self._holder(role_name), self._rp(), self.rp_role),
            [201, 200, 200],
        )

    @data("MANAGER", "ADMIN", "PRINCIPAL_INVESTIGATOR")
    def test_project_role_manages_resource_team(self, role_name):
        self.assertEqual(
            self._manage(self._holder(role_name), self._resource(), self.resource_role),
            [201, 200, 200],
        )

    def test_project_member_cannot_add(self):
        for url, role in (
            (self._rp(), self.rp_role),
            (self._resource(), self.resource_role),
        ):
            response = self._post(self.fixture.member, url, "add_user", role)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, url)

    def test_project_member_cannot_update_existing_team_member(self):
        add_user(self.rp_a, self.target, self.rp_role)
        response = self._post(
            self.fixture.member,
            self._rp(),
            "update_user",
            self.rp_role,
            expiration_time="2099-01-01T00:00:00Z",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIsNone(
            UserRole.objects.get(user=self.target, is_active=True).expiration_time
        )

    def test_project_member_cannot_delete_existing_team_member(self):
        add_user(self.rp_a, self.target, self.rp_role)
        response = self._post(
            self.fixture.member, self._rp(), "delete_user", self.rp_role
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(has_user(self.rp_a, self.target, self.rp_role))

    def test_manager_of_another_project_gets_not_found(self):
        other_project = structure_factories.ProjectFactory(
            customer=self.project.customer
        )
        other_manager = structure_factories.UserFactory()
        other_project.add_user(other_manager, ProjectRole.MANAGER)
        for url, role in (
            (self._rp(), self.rp_role),
            (self._resource(), self.resource_role),
        ):
            response = self._post(other_manager, url, "add_user", role)
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, url)

    def test_expired_project_role_cannot_manage(self):
        manager = self._holder("MANAGER")
        UserRole.objects.filter(user=manager).update(
            expiration_time=timezone.now() - datetime.timedelta(hours=1)
        )
        response = self._post(manager, self._rp(), "add_user", self.rp_role)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(has_user(self.rp_a, self.target))

    def _expire(self, user):
        UserRole.objects.filter(user=user).update(
            expiration_time=timezone.now() - datetime.timedelta(hours=1)
        )

    def _invite(self, caller, scope_url, role):
        self.client.force_authenticate(caller)
        return self.client.post(
            "/api/user-invitations/",
            {
                "email": "invitee@example.com",
                "scope": scope_url,
                "role": role.uuid.hex,
            },
        )

    def test_expired_project_role_cannot_invite(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_INVITATIONS)
        manager = self._holder("MANAGER")
        response = self._invite(manager, self._resource(), self.resource_role)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        request = APIRequestFactory().get("/")
        request.user = manager
        self.assertTrue(can_manage_invitation_with(request, self.rp_a))
        self._expire(manager)
        for scope in (self.resource, self.rp_a):
            self.assertFalse(can_manage_invitation_with(request, scope), scope)
        for url, role in (
            (self._resource(), self.resource_role),
            (self._rp(), self.rp_role),
        ):
            response = self._invite(manager, url, role)
            self.assertIn(
                response.status_code,
                (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN),
                url,
            )
        self.assertEqual(Invitation.objects.count(), 1)

    def _invitation(self, scope, role, created_by):
        invitee = structure_factories.UserFactory(email="invitee@example.com")
        invitation = Invitation.objects.create(
            email=invitee.email,
            scope=scope,
            customer=self.project.customer,
            role=role,
            created_by=created_by,
        )
        return invitation, invitee

    def _accept(self, invitation, invitee):
        self.client.force_authenticate(invitee)
        return self.client.post(f"/api/user-invitations/{invitation.uuid.hex}/accept/")

    def test_invitation_stays_valid_after_inviter_role_expired(self):
        # The inviter's authority is checked once, when the invitation is
        # created.
        manager = self._holder("MANAGER")
        invitation, invitee = self._invitation(self.rp_a, self.rp_role, manager)
        self._expire(manager)
        response = self._accept(invitation, invitee)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(has_user(self.rp_a, invitee, self.rp_role))

    def test_invitation_stays_valid_after_inviter_was_deactivated(self):
        manager = self._holder("MANAGER")
        invitation, invitee = self._invitation(
            self.resource, self.resource_role, manager
        )
        manager.is_active = False
        manager.save(update_fields=["is_active"])
        response = self._accept(invitation, invitee)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(has_user(self.resource, invitee, self.resource_role))

    def test_acceptance_still_checks_project_restrictions(self):
        invitation, invitee = self._invitation(
            self.rp_a, self.rp_role, self.fixture.manager
        )
        self.project.user_affiliations = ["staff@university.example"]
        self.project.save(update_fields=["user_affiliations"])
        response = self._accept(invitation, invitee)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(has_user(self.rp_a, invitee))

    def test_acceptance_still_refuses_a_terminated_resource(self):
        invitation, invitee = self._invitation(
            self.resource, self.resource_role, self.fixture.manager
        )
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save(update_fields=["state"])
        response = self._accept(invitation, invitee)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("terminated resource", str(response.data))
        self.assertFalse(has_user(self.resource, invitee))

    def test_escalation_guard_tells_expired_roles_from_other_authority(self):
        # No role on the resource project or its project at all: the change
        # was authorised by another path (auto-approval, a permission
        # request), which decides for itself.
        outsider = structure_factories.UserFactory()
        validate_role_change(
            self.rp_a, self.rp_role, outsider, RoleChange.GRANT, self.target
        )
        manager = self._holder("MANAGER")
        validate_role_change(
            self.rp_a, self.rp_role, manager, RoleChange.GRANT, self.target
        )
        # Only expired roles: refused, for a grant and an update.
        self._expire(manager)
        for change in (RoleChange.GRANT, RoleChange.UPDATE):
            with self.assertRaisesMessage(ValidationError, "expired"):
                validate_role_change(
                    self.rp_a, self.rp_role, manager, change, self.target
                )
        validate_role_change(
            self.rp_a, self.rp_role, manager, RoleChange.REVOKE, self.target
        )
        # Accepting their invitation does not look at their authority again.
        validate_role_change(
            self.rp_a, self.rp_role, manager, RoleChange.ACCEPT, self.target
        )

    def test_resource_role_does_not_reach_resource_project_team(self):
        for permission in self.PERMISSIONS:
            self.resource_role.add_permission(permission)
        response = self._post(self.resource_user, self._rp(), "add_user", self.rp_role)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_project_manager_cannot_manage_own_resource_role(self):
        self.target = self.fixture.manager
        response = self._post(
            self.fixture.manager, self._rp(), "add_user", self.rp_role
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    # Guards that hold on the project hold below it too.

    def test_cannot_grant_role_allowing_more_than_own(self):
        self.rp_role.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        for role_name in ("MANAGER", "ADMIN", "PRINCIPAL_INVESTIGATOR"):
            response = self._post(
                self._holder(role_name), self._rp(), "add_user", self.rp_role
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, role_name
            )
            self.assertIn("no more than your own", str(response.data))
        self.assertFalse(has_user(self.rp_a, self.target))

    def test_cannot_invite_with_role_allowing_more_than_own(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.LIST_INVITATIONS)
        self.resource_role.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.client.force_authenticate(self.fixture.manager)
        response = self.client.post(
            "/api/user-invitations/",
            {
                "email": "invitee@example.com",
                "scope": self._resource(),
                "role": self.resource_role.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_owner_is_not_narrowed(self):
        CustomerRole.OWNER.add_permission(
            PermissionEnum.CREATE_RESOURCE_PROJECT_PERMISSION
        )
        self.rp_role.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        response = self._post(self.fixture.owner, self._rp(), "add_user", self.rp_role)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_project_membership_restrictions_apply(self):
        self.project.user_affiliations = ["staff@university.example"]
        self.project.save(update_fields=["user_affiliations"])
        for url, role in (
            (self._rp(), self.rp_role),
            (self._resource(), self.resource_role),
        ):
            response = self._post(self.fixture.manager, url, "add_user", role)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, url)
            self.assertIn("project restrictions", str(response.data))
        self.target.affiliations = ["staff@university.example"]
        self.target.save(update_fields=["affiliations"])
        response = self._post(
            self.fixture.manager, self._rp(), "add_user", self.rp_role
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_terminated_resource_refuses_grants(self):
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save(update_fields=["state"])
        response = self._post(
            self.fixture.manager, self._resource(), "add_user", self.resource_role
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("terminated resource", str(response.data))

    def test_terminated_resource_refuses_resource_project_grants(self):
        # The API no longer finds a resource project of a terminated resource;
        # an invitation accepted later still reaches the guard.
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save(update_fields=["state"])
        for change in (RoleChange.GRANT, RoleChange.UPDATE):
            with self.assertRaisesMessage(ValidationError, "terminated resource"):
                validate_role_change(
                    self.rp_a, self.rp_role, self.fixture.owner, change, self.target
                )
        validate_role_change(
            self.rp_a, self.rp_role, self.fixture.owner, RoleChange.REVOKE, self.target
        )

    def test_terminated_resource_team_can_still_be_cleared(self):
        add_user(self.resource, self.target, self.resource_role)
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save(update_fields=["state"])
        response = self._post(
            self.fixture.manager, self._resource(), "delete_user", self.resource_role
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
