from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import reauthenticated
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, InfosystemRole, ProjectRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.tests import factories as permission_factories
from waldur_core.permissions.tests.pat_utils import use_pat
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_core.users.utils import get_scope_link
from waldur_mastermind.infosystem import enums, handlers, models
from waldur_mastermind.infosystem.pat_templates import DR_SERVICE_TEMPLATE_KEY
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from . import factories
from .test_drim_protocol import OPERATIONS, DrimApiBase, url

MANAGER_PERMISSIONS = (
    PermissionEnum.VIEW_INFOSYSTEM,
    PermissionEnum.UPDATE_INFOSYSTEM,
    PermissionEnum.REQUEST_DR_OPERATION,
    PermissionEnum.CREATE_INFOSYSTEM_PERMISSION,
    PermissionEnum.UPDATE_INFOSYSTEM_PERMISSION,
    PermissionEnum.DELETE_INFOSYSTEM_PERMISSION,
)
TEAM_PERMISSIONS = (
    PermissionEnum.CREATE_INFOSYSTEM_PERMISSION,
    PermissionEnum.UPDATE_INFOSYSTEM_PERMISSION,
    PermissionEnum.DELETE_INFOSYSTEM_PERMISSION,
)


def grant_shipped_permissions():
    """What permissions.yaml gives the roles; tests do not import it."""
    for permission in (
        PermissionEnum.UPDATE_INFOSYSTEM,
        PermissionEnum.DELETE_INFOSYSTEM,
        PermissionEnum.REQUEST_DR_OPERATION,
        *TEAM_PERMISSIONS,
    ):
        CustomerRole.OWNER.add_permission(permission)
    for permission in MANAGER_PERMISSIONS:
        InfosystemRole.MANAGER.add_permission(permission)
    InfosystemRole.VIEWER.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
    InfosystemRole.DR_SERVICE.add_permission(PermissionEnum.VIEW_INFOSYSTEM)
    InfosystemRole.DR_SERVICE.add_permission(PermissionEnum.EXECUTE_DR_OPERATION)


class TeamApiTest(test.APITestCase):
    def setUp(self):
        factories.enable_environments()
        grant_shipped_permissions()
        self.fixture = structure_fixtures.ProjectFixture()
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer
        )
        self.manager = structure_factories.UserFactory()
        self.viewer = structure_factories.UserFactory()
        self.target = structure_factories.UserFactory()
        self.environment.add_user(self.manager, InfosystemRole.MANAGER)
        self.environment.add_user(self.viewer, InfosystemRole.VIEWER)

    def team_url(self, action):
        return (
            factories.InfosystemEnvironmentFactory.get_url(self.environment)
            + f"{action}/"
        )

    def grant(self, actor, role, user=None):
        self.client.force_authenticate(actor)
        return self.client.post(
            self.team_url("add_user"),
            {"user": (user or self.target).uuid.hex, "role": role.name},
        )

    def has_role(self, user, role):
        return self.environment.has_user(user, role)

    def test_owner_grants_a_manager(self):
        response = self.grant(self.fixture.owner, InfosystemRole.MANAGER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(self.has_role(self.target, InfosystemRole.MANAGER))

    def test_manager_runs_the_team(self):
        response = self.grant(self.manager, InfosystemRole.VIEWER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.team_url("update_user"),
            {
                "user": self.target.uuid.hex,
                "role": InfosystemRole.VIEWER.name,
                "expiration_time": (timezone.now() + timedelta(days=3)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.post(
            self.team_url("delete_user"),
            {"user": self.target.uuid.hex, "role": InfosystemRole.VIEWER.name},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.has_role(self.target, InfosystemRole.VIEWER))

    def test_manager_may_not_name_a_dr_service(self):
        response = self.grant(self.manager, InfosystemRole.DR_SERVICE)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertFalse(self.has_role(self.target, InfosystemRole.DR_SERVICE))

    def test_manager_may_not_change_or_revoke_a_dr_service(self):
        self.environment.add_user(self.target, InfosystemRole.DR_SERVICE)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.team_url("update_user"),
            {
                "user": self.target.uuid.hex,
                "role": InfosystemRole.DR_SERVICE.name,
                "expiration_time": (timezone.now() + timedelta(days=3)).isoformat(),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(
            self.team_url("delete_user"),
            {"user": self.target.uuid.hex, "role": InfosystemRole.DR_SERVICE.name},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self.has_role(self.target, InfosystemRole.DR_SERVICE))

    def test_owner_and_staff_name_a_dr_service(self):
        response = self.grant(self.fixture.owner, InfosystemRole.DR_SERVICE)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        other = structure_factories.UserFactory()
        response = self.grant(self.fixture.staff, InfosystemRole.DR_SERVICE, other)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def approver_role(self):
        role = permission_factories.RoleFactory(
            name=handlers.DR_APPROVER,
            content_type=ContentType.objects.get_for_model(
                models.InfosystemEnvironment
            ),
        )
        for permission in TEAM_PERMISSIONS:
            role.add_permission(permission)
        return role

    def test_nobody_makes_themselves_a_dr_approver(self):
        role = self.approver_role()
        for actor in (self.fixture.owner, self.fixture.staff):
            response = self.grant(actor, role, actor)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
            self.assertFalse(self.has_role(actor, role))

    def test_owner_names_another_user_a_dr_approver_and_a_manager_may_not(self):
        role = self.approver_role()
        response = self.grant(self.manager, role)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.grant(self.fixture.owner, role)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_viewer_may_not_grant(self):
        response = self.grant(self.viewer, InfosystemRole.VIEWER)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_manager_may_not_change_their_own_role(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.team_url("delete_user"),
            {"user": self.manager.uuid.hex, "role": InfosystemRole.MANAGER.name},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_manager_of_another_environment_may_not_grant(self):
        other = factories.InfosystemEnvironmentFactory(customer=self.fixture.customer)
        stranger = structure_factories.UserFactory()
        other.add_user(stranger, InfosystemRole.MANAGER)
        response = self.grant(stranger, InfosystemRole.VIEWER)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_team_members_list_the_team(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.get(self.team_url("list_users"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {str(row["user_uuid"]).replace("-", "") for row in response.data},
            {self.manager.uuid.hex, self.viewer.uuid.hex},
        )

    def test_a_role_of_another_scope_is_refused(self):
        response = self.grant(self.fixture.owner, CustomerRole.OWNER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_deleting_the_environment_revokes_its_team(self):
        self.environment.delete()
        self.assertFalse(
            UserRole.objects.filter(
                user__in=(self.manager, self.viewer), is_active=True
            ).exists()
        )


class TeamAccessTest(test.APITestCase):
    """What a role on the infosystem alone lets its holder do."""

    def setUp(self):
        factories.enable_environments()
        grant_shipped_permissions()
        self.fixture = structure_fixtures.ProjectFixture()
        self.environment = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer, name="Payroll"
        )
        self.other = factories.InfosystemEnvironmentFactory(
            customer=self.fixture.customer
        )
        self.component = factories.ComponentFactory(environment=self.environment)
        factories.ComponentFactory(environment=self.other)
        self.manager = structure_factories.UserFactory()
        self.viewer = structure_factories.UserFactory()
        self.environment.add_user(self.manager, InfosystemRole.MANAGER)
        self.environment.add_user(self.viewer, InfosystemRole.VIEWER)
        self.url = factories.InfosystemEnvironmentFactory.get_url(self.environment)

    def test_a_viewer_sees_the_environment_and_its_components_only(self):
        self.client.force_authenticate(self.viewer)
        listed = self.client.get(factories.InfosystemEnvironmentFactory.get_url()).data
        self.assertEqual([row["uuid"] for row in listed], [self.environment.uuid.hex])
        components = self.client.get(factories.ComponentFactory.get_url()).data
        self.assertEqual([row["uuid"] for row in components], [self.component.uuid.hex])
        self.assertEqual(
            self.client.get(
                factories.InfosystemEnvironmentFactory.get_url(self.other)
            ).status_code,
            status.HTTP_404_NOT_FOUND,
        )

    def test_a_viewer_may_not_change_it(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.patch(self.url, {"name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {"environment": self.environment.uuid.hex, "name": "cache"},
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_manager_changes_it_and_adds_components(self):
        self.client.force_authenticate(self.manager)
        response = self.client.patch(self.url, {"name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.post(
            factories.ComponentFactory.get_url(),
            {"environment": self.environment.uuid.hex, "name": "cache"},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_manager_may_not_delete_it(self):
        self.client.force_authenticate(self.manager)
        response = self.client.delete(self.url)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_manager_reaches_no_project_through_the_environment_alone(self):
        self.environment.project = self.fixture.project
        self.environment.save()
        other = structure_factories.ProjectFactory(customer=self.fixture.customer)
        self.client.force_authenticate(self.manager)
        for project in (other.uuid.hex, None):
            response = self.client.patch(self.url, {"project": project}, format="json")
            self.assertEqual(
                response.status_code, status.HTTP_403_FORBIDDEN, response.data
            )
        self.environment.refresh_from_db()
        self.assertEqual(self.environment.project, self.fixture.project)

    def test_a_manager_who_may_change_the_projects_resources_moves_it_there(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_RESOURCE)
        self.fixture.project.add_user(self.manager, ProjectRole.MANAGER)
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            self.url, {"project": self.fixture.project.uuid.hex}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(self.url, {"project": None}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_owner_moves_it(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.patch(
            self.url, {"project": self.fixture.project.uuid.hex}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def bind(self, user):
        resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project, state=ResourceStates.OK
        )
        component = factories.ComponentFactory(
            environment=self.environment, selector={"type": "manual"}
        )
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ComponentFactory.get_url(component) + "bind/",
            {"resource": resource.uuid.hex},
        )

    def test_a_manager_may_not_bind_a_resource_of_a_project_they_cannot_change(self):
        response = self.bind(self.manager)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_owner_binds_a_resource(self):
        response = self.bind(self.fixture.owner)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def add_selecting(self, user, name="web", **selector):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ComponentFactory.get_url(),
            {
                "environment": self.environment.uuid.hex,
                "name": name,
                "selector": {"type": "resource", **selector},
            },
            format="json",
        )

    def test_a_manager_may_not_select_resources_through_the_environment_alone(self):
        for selector in ({}, {"project_uuid": self.fixture.project.uuid.hex}):
            response = self.add_selecting(self.manager, **selector)
            self.assertEqual(
                response.status_code, status.HTTP_403_FORBIDDEN, response.data
            )
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            factories.ComponentFactory.get_url(self.component),
            {"selector": {"type": "resource"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_manager_who_may_change_the_projects_resources_selects_them(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_RESOURCE)
        self.fixture.project.add_user(self.manager, ProjectRole.MANAGER)
        response = self.add_selecting(
            self.manager, project_uuid=self.fixture.project.uuid.hex
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        # The whole organization still needs the organization.
        response = self.add_selecting(self.manager, name="api")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_owner_selects_across_the_organization(self):
        response = self.add_selecting(self.fixture.owner)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class DrTeamTest(DrimApiBase):
    def setUp(self):
        super().setUp()
        grant_shipped_permissions()
        self.manager = structure_factories.UserFactory()
        self.viewer = structure_factories.UserFactory()
        self.environment.add_user(self.manager, InfosystemRole.MANAGER)
        self.environment.add_user(self.viewer, InfosystemRole.VIEWER)

    def request_backup(self, user):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=False):
            return self.client.post(
                self.environment_url("dr_operation"), {"operation": "backup"}
            )

    def test_a_manager_backs_up_and_a_viewer_may_not(self):
        response = self.request_backup(self.viewer)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        response = self.request_backup(self.manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_a_manager_updates_the_policy_and_a_viewer_may_not(self):
        self.client.force_authenticate(self.viewer)
        response = self.client.put(
            self.environment_url("dr_policy"), {"rpo": "4h"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.manager)
        response = self.client.put(
            self.environment_url("dr_policy"), {"rpo": "4h"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    SCRIPT_CHECK = {"type": "script", "script": "check.sh", "runOn": "db-1"}

    def put_policy(self, user, body):
        self.client.force_authenticate(user)
        return self.client.put(self.environment_url("dr_policy"), body, format="json")

    def test_a_manager_may_not_turn_on_what_reaches_the_guests(self):
        for body in (
            {"consistency": enums.DRConsistency.QUIESCED},
            {"application_checks": [self.SCRIPT_CHECK]},
        ):
            response = self.put_policy(self.manager, body)
            self.assertEqual(
                response.status_code, status.HTTP_403_FORBIDDEN, (body, response.data)
            )
        self.policy.refresh_from_db()
        self.assertEqual(self.policy.consistency, enums.DRConsistency.CRASH)
        self.assertEqual(self.policy.application_checks, [])

    def test_the_owner_turns_them_on_and_a_manager_keeps_them(self):
        body = {
            "consistency": enums.DRConsistency.QUIESCED,
            "application_checks": [self.SCRIPT_CHECK],
        }
        response = self.put_policy(self.fixture.owner, body)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.put_policy(self.manager, {**body, "rpo": "4h"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_backup_needs_a_dr_service_in_the_team(self):
        self.environment.remove_user(self.agent, InfosystemRole.DR_SERVICE)
        response = self.request_backup(self.fixture.owner)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("dr_services", response.data)
        report = self.client.get(self.environment_url("dr_preflight")).data
        row = next(r for r in report["rows"] if r["area"] == "service")
        self.assertEqual(row["support"], "unsupported")

        self.environment.add_user(self.agent, InfosystemRole.DR_SERVICE)
        report = self.client.get(self.environment_url("dr_preflight")).data
        row = next(r for r in report["rows"] if r["area"] == "service")
        self.assertEqual(row["support"], "faithful")
        response = self.request_backup(self.fixture.owner)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_reading_the_queue_claims_nothing_for_staff_or_the_owner(self):
        operation = self.enqueue()
        for user in (self.fixture.staff, self.fixture.owner, self.manager):
            self.client.force_authenticate(user)
            self.client.get(url(OPERATIONS))
            self.client.get(url(OPERATIONS, operation, "command"))
        operation.refresh_from_db()
        self.assertIsNone(operation.claimed_by)


@override_config(PAT_ENABLED=True)
class DrServiceTokenTest(DrimApiBase):
    """A DR service acting with a token bound to its infosystem."""

    def setUp(self):
        super().setUp()
        grant_shipped_permissions()
        self.operation = self.enqueue()
        self.client.force_authenticate(None)

    def use_token(self, *scopes, bindings=()):
        return use_pat(self.client, self.agent, *scopes, bindings=bindings)

    def post_event(self, seq, event, **fields):
        return self.client.post(
            url(OPERATIONS, self.operation, "events"),
            {"protocolVersion": "1.0", "seq": seq, "event": event, **fields},
            format="json",
        )

    def test_a_token_bound_to_the_environment_claims_and_reports(self):
        self.use_token(
            PermissionEnum.EXECUTE_DR_OPERATION.value, bindings=[self.environment]
        )
        rows = self.client.get(url(OPERATIONS)).data
        self.assertEqual([r["uuid"] for r in rows], [self.operation.uuid.hex])
        self.operation.refresh_from_db()
        self.assertEqual(self.operation.claimed_by, self.agent)
        response = self.post_event(1, "started", stage="snapshot")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_token_bound_elsewhere_is_refused(self):
        elsewhere = factories.InfosystemEnvironmentFactory(customer=self.customer)
        self.use_token(PermissionEnum.EXECUTE_DR_OPERATION.value, bindings=[elsewhere])
        self.assertEqual(self.client.get(url(OPERATIONS)).data, [])
        self.operation.refresh_from_db()
        self.assertIsNone(self.operation.claimed_by)

    def test_a_token_without_the_scope_does_not_claim_or_report(self):
        self.use_token(
            PermissionEnum.VIEW_INFOSYSTEM.value, bindings=[self.environment]
        )
        self.client.get(url(OPERATIONS))
        self.operation.refresh_from_db()
        self.assertIsNone(self.operation.claimed_by)
        # Claimed some other way, the token still may not report on it.
        self.operation.claimed_by = self.agent
        self.operation.save()
        response = self.post_event(1, "started", stage="snapshot")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_revoked_role_ends_reporting(self):
        self.use_token(
            PermissionEnum.EXECUTE_DR_OPERATION.value, bindings=[self.environment]
        )
        self.client.get(url(OPERATIONS))
        self.environment.remove_user(self.agent, InfosystemRole.DR_SERVICE)
        response = self.post_event(1, "started", stage="snapshot")
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )


@override_config(PAT_ENABLED=True)
class DedicatedDrServiceUserTest(DrimApiBase):
    URL = "/api/personal-access-tokens/agent_user/"

    def setUp(self):
        super().setUp()
        grant_shipped_permissions()

    def test_staff_mint_a_dr_service_and_its_token(self):
        staff = self.fixture.staff
        self.client.force_authenticate(staff)
        response = self.client.post(
            self.URL,
            {
                "template": DR_SERVICE_TEMPLATE_KEY,
                "target_type": "infosystem",
                "target_uuid": self.environment.uuid.hex,
                "name": "DR service",
                "expires_at": (timezone.now() + timedelta(days=2)).isoformat(),
            },
            format="json",
            **reauthenticated(
                staff, ReauthenticationAction.CREATE_PERSONAL_ACCESS_TOKEN
            ),
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        service = User.objects.get(uuid=response.data["user_uuid"])
        self.assertTrue(self.environment.has_user(service, InfosystemRole.DR_SERVICE))
        self.assertEqual(
            response.data["scopes"], [PermissionEnum.EXECUTE_DR_OPERATION.value]
        )

        operation = self.enqueue()
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['token']}")
        rows = self.client.get(url(OPERATIONS)).data
        self.assertEqual([r["uuid"] for r in rows], [operation.uuid.hex])
        operation.refresh_from_db()
        self.assertEqual(operation.claimed_by, service)
        self.assertEqual(
            models.DROperation.objects.filter(claimed_by=service).count(), 1
        )


class InfosystemEnvironmentInvitationLinkTest(test.APITestCase):
    def test_an_invitation_links_to_the_environment_page(self):
        verbose_name = models.InfosystemEnvironment._meta.verbose_name
        self.assertIn(
            "infosystem-environments/abc123/",
            get_scope_link(str(verbose_name), "abc123"),
        )
