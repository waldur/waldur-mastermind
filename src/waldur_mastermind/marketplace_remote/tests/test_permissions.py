import uuid
from datetime import UTC, datetime, timedelta
from unittest import mock

import respx
from django.contrib.contenttypes.models import ContentType
from django.test import override_settings
from rest_framework import test

from waldur_auth_social.const import ProviderChoices
from waldur_core.configuration.testing import override_config
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import add_user
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import REMOTE_OFFERING
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_remote import tasks
from waldur_mastermind.marketplace_remote.tests.dns_utils import (
    create_selective_dns_mock,
)
from waldur_mastermind.marketplace_remote.tests.utils import (
    get_query_params,
    get_request_data,
)
from waldur_mastermind.marketplace_remote.utils import get_project_backend_id

REMOTE_USER_UUID = uuid.uuid4().hex
REMOTE_PROJECT_UUID = uuid.uuid4().hex
REMOTE_CUSTOMER_UUID = uuid.uuid4().hex


@override_settings(
    WALDUR_AUTH_SOCIAL={"ENABLE_EDUTEAMS_SYNC": True},
    task_always_eager=True,
    task_eager_propagates=True,
)
class RemoteProjectPermissionsBaseTestCase(test.APITransactionTestCase):
    """
    APITransactionTestCase required: a role change is pushed to the remote
    Waldur from transaction.on_commit in sync_permission_with_remote.
    """

    def setUp(self) -> None:
        self.dns_patcher = create_selective_dns_mock()
        self.dns_patcher.start()
        respx.start()
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.project = self.fixture.project
        self.new_user = UserFactory(registration_method=ProviderChoices.EDUTEAMS)

        resource = self.fixture.resource
        resource.set_state_ok()
        resource.save()
        self.resource = resource

        offering = self.fixture.offering
        self.api_url = "http://offerings.example.com"
        offering.backend_id = "ABC"
        offering.secret_options = {
            "api_url": self.api_url,
            "token": "AAABBBCCC",
            "customer_uuid": REMOTE_CUSTOMER_UUID,
        }
        offering.type = REMOTE_OFFERING
        offering.save()
        self.offering = offering

        self.customer = self.fixture.customer

    def mock_remote_eduteams(self):
        return respx.post(
            f"{self.api_url}/api/remote-eduteams/",
        ).respond(
            200,
            json={"uuid": REMOTE_USER_UUID},
        )

    def mock_list_projects(self):
        return respx.get(
            f"{self.api_url}/api/projects/",
        ).respond(
            200,
            json=[{"uuid": REMOTE_PROJECT_UUID}],
        )

    def mock_list_users(self, json):
        return respx.get(
            f"{self.api_url}/api/projects/{REMOTE_PROJECT_UUID}/list_users/"
        ).respond(200, json=json)

    def mock_add_user(self):
        return respx.post(
            f"{self.api_url}/api/projects/{REMOTE_PROJECT_UUID}/add_user/"
        ).respond(201, json={"expiration_time": None})

    def mock_update_user(self):
        return respx.post(
            f"{self.api_url}/api/projects/{REMOTE_PROJECT_UUID}/update_user/"
        ).respond(200, json={"expiration_time": None})

    def mock_delete_user(self):
        return respx.post(
            f"{self.api_url}/api/projects/{REMOTE_PROJECT_UUID}/delete_user/"
        ).respond(200)

    def tearDown(self):
        respx.stop()
        self.dns_patcher.stop()
        super().tearDown()

    def sync_team(self):
        """Ask for the team sync; run the task it queues at once."""
        self.client.force_login(self.fixture.staff)
        with mock.patch.object(
            tasks.sync_resource_team, "delay", side_effect=tasks.sync_resource_team
        ):
            return self.client.post(
                f"http://testserver/api/remote-waldur-api/sync_resource_project_permissions/{self.resource.uuid.hex}/"
            )


class RemoteProjectPermissionsTestCase(RemoteProjectPermissionsBaseTestCase):
    def test_create_remote_permission(self):
        mock_eduteams = self.mock_remote_eduteams()
        mock_list_projects = self.mock_list_projects()
        mock_list_users = self.mock_list_users([])

        add_user_mock = self.mock_add_user()
        self.project.add_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.assertDictEqual(
            get_request_data(mock_eduteams), {"cuid": self.new_user.username}
        )

        self.assertDictEqual(
            get_query_params(mock_list_projects),
            {
                "backend_id": get_project_backend_id(self.project),
            },
        )

        self.assertDictEqual(
            get_query_params(mock_list_users),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
            },
        )

        self.assertDictEqual(
            get_request_data(add_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
                "expiration_time": None,
            },
        )

    def test_create_remote_permission_with_expiration_time(self):
        mock_eduteams = self.mock_remote_eduteams()
        mock_list_projects = self.mock_list_projects()
        mock_list_users = self.mock_list_users([])

        expiration_time = datetime.now(UTC) + timedelta(days=1)
        add_user_mock = self.mock_add_user()
        self.project.add_user(
            user=self.new_user,
            role=ProjectRole.ADMIN,
            expiration_time=expiration_time,
        )
        self.assertEqual(
            get_request_data(mock_eduteams), {"cuid": self.new_user.username}
        )
        self.assertEqual(
            mock_list_projects.calls.last.request.url.params["backend_id"],
            get_project_backend_id(self.project),
        )
        self.assertEqual(
            mock_list_users.calls.last.request.url.params["user"], REMOTE_USER_UUID
        )
        self.assertEqual(
            mock_list_users.calls.last.request.url.params["role"],
            RoleEnum.PROJECT_ADMIN.value,
        )
        self.assertTrue(add_user_mock.called)
        self.assertEqual(
            get_request_data(add_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
                "expiration_time": expiration_time.isoformat(),
            },
        )

    def test_update_remote_permission(self):
        self.mock_remote_eduteams()
        self.mock_list_projects()

        old_expiration_time = datetime.now(UTC) + timedelta(days=1)
        new_expiration_time = datetime.now(UTC) + timedelta(days=2)
        self.mock_list_users([{"expiration_time": old_expiration_time.isoformat()}])
        update_user_mock = self.mock_update_user()

        permission = self.project.add_user(
            user=self.new_user,
            role=ProjectRole.ADMIN,
            expiration_time=old_expiration_time,
        )
        permission.set_expiration_time(new_expiration_time)

        self.assertTrue(update_user_mock.called)
        self.assertEqual(
            get_request_data(update_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
                "expiration_time": new_expiration_time.isoformat(),
            },
        )

    def test_delete_remote_permission(self):
        self.mock_remote_eduteams()
        self.mock_list_projects()
        self.mock_list_users([{"expiration_time": None}])
        delete_user_mock = self.mock_delete_user()

        self.project.add_user(
            user=self.new_user,
            role=ProjectRole.ADMIN,
        )
        self.project.remove_user(
            user=self.new_user,
            role=ProjectRole.ADMIN,
        )
        self.assertTrue(delete_user_mock.called)
        self.assertEqual(
            get_request_data(delete_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
            },
        )

    def test_organization_owner_is_not_synced(self):
        # Only project-level permissions are propagated to remote Waldur;
        # granting an organization owner must not trigger any remote calls.
        mock_eduteams = self.mock_remote_eduteams()
        mock_list_projects = self.mock_list_projects()
        add_user_mock = self.mock_add_user()

        self.customer.add_user(user=self.new_user, role=CustomerRole.OWNER)

        self.assertFalse(mock_eduteams.called)
        self.assertFalse(mock_list_projects.called)
        self.assertFalse(add_user_mock.called)

    def test_sync_of_a_large_team_is_not_cut_short(self):
        # Three requests a member: far past the 20 a web request is allowed.
        members = [UserFactory() for _ in range(30)]
        for member in members:
            self.project.add_user(user=member, role=ProjectRole.MANAGER)
        self.resource.backend_id = uuid.uuid4().hex
        self.resource.save()
        self.mock_list_projects()
        self.mock_remote_eduteams()
        respx.get(
            f"{self.api_url}/api/marketplace-resources/{self.resource.backend_id}/team/"
        ).respond(200, json=[])
        self.mock_list_users([])
        add_user_mock = self.mock_add_user()

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        local_members = UserRole.objects.filter(scope=self.project, is_active=True)
        self.assertGreaterEqual(local_members.count(), 30)
        self.assertEqual(add_user_mock.call_count, local_members.count())

    def test_sync_resource_team(self):
        # Local team: one project manager. Remote team: one stale project admin.
        self.fixture.manager
        # Only rows with a project role are synced; the role exists on any
        # deployment, but this test database starts without it.
        ProjectRole.ADMIN
        remote_resource_uuid = uuid.uuid4().hex
        self.resource.backend_id = remote_resource_uuid
        self.resource.save()
        stale_user_uuid = uuid.uuid4().hex

        self.mock_list_projects()
        self.mock_remote_eduteams()
        team_mock = respx.get(
            f"{self.api_url}/api/marketplace-resources/{remote_resource_uuid}/team/"
        ).respond(
            200,
            json=[
                {
                    "url": f"{self.api_url}/api/users/{stale_user_uuid}/",
                    "uuid": stale_user_uuid,
                    "username": "stale_username_00",
                    "full_name": "Stale User",
                    "role": RoleEnum.PROJECT_ADMIN.value,
                    "expiration_time": None,
                    "offering_user_username": None,
                    "offering_user_state": None,
                }
            ],
        )
        list_users_url = (
            f"{self.api_url}/api/projects/{REMOTE_PROJECT_UUID}/list_users/"
        )
        respx.get(list_users_url, params={"user": stale_user_uuid}).respond(
            200, json=[{"expiration_time": None}]
        )
        respx.get(list_users_url, params={"user": REMOTE_USER_UUID}).respond(
            200, json=[]
        )
        delete_user_mock = self.mock_delete_user()
        add_user_mock = self.mock_add_user()

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        self.assertTrue(team_mock.called)

        self.assertTrue(delete_user_mock.called)
        self.assertEqual(
            get_request_data(delete_user_mock),
            {
                "user": stale_user_uuid,
                "role": RoleEnum.PROJECT_ADMIN.value,
            },
        )

        self.assertTrue(add_user_mock.called)
        self.assertEqual(
            get_request_data(add_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_MANAGER.value,
                "expiration_time": None,
            },
        )

    def test_sync_resource_team_pushes_only_project_roles(self):
        # Roles on the resource and its resource projects stay local: granting
        # them calls nothing remote, and a team sync pushes the project team
        # alone.
        self.fixture.manager
        self.resource.backend_id = uuid.uuid4().hex
        self.resource.save()
        resource_role = Role.objects.create(
            name="Cluster Admin",
            content_type=ContentType.objects.get_for_model(marketplace_models.Resource),
        )
        rp = marketplace_models.ResourceProject.objects.create(
            resource=self.resource, name="Project A"
        )
        rp_role = Role.objects.create(
            name="Project Member",
            content_type=ContentType.objects.get_for_model(
                marketplace_models.ResourceProject
            ),
        )
        eduteams_mock = self.mock_remote_eduteams()
        list_projects_mock = self.mock_list_projects()
        add_user_mock = self.mock_add_user()

        add_user(self.resource, UserFactory(), resource_role)
        add_user(rp, UserFactory(), rp_role)

        self.assertFalse(eduteams_mock.called)
        self.assertFalse(list_projects_mock.called)
        self.assertFalse(add_user_mock.called)

        respx.get(
            f"{self.api_url}/api/marketplace-resources/{self.resource.backend_id}/team/"
        ).respond(200, json=[])
        self.mock_list_users([])

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        self.assertEqual(add_user_mock.call_count, 1)
        self.assertEqual(
            get_request_data(add_user_mock)["role"], RoleEnum.PROJECT_MANAGER.value
        )

    def test_sync_resource_team_ignores_remote_resource_level_rows(self):
        # The remote Waldur's team also lists users holding only a resource
        # or resource-project role there. They are not part of the project
        # team the sync runs, so they are neither removed nor re-added.
        self.fixture.manager
        self.resource.backend_id = uuid.uuid4().hex
        self.resource.save()
        Role.objects.create(
            name="Cluster Admin",
            content_type=ContentType.objects.get_for_model(marketplace_models.Resource),
        )
        remote_user_uuid = uuid.uuid4().hex
        self.mock_list_projects()
        self.mock_remote_eduteams()
        respx.get(
            f"{self.api_url}/api/marketplace-resources/{self.resource.backend_id}/team/"
        ).respond(
            200,
            json=[
                {
                    "url": f"{self.api_url}/api/users/{remote_user_uuid}/",
                    "uuid": remote_user_uuid,
                    "username": "cluster_admin_00",
                    "full_name": "Cluster Admin",
                    "role": "Cluster Admin",
                    "expiration_time": None,
                    "offering_user_username": None,
                    "offering_user_state": None,
                }
            ],
        )
        list_users_mock = self.mock_list_users([])
        delete_user_mock = self.mock_delete_user()
        add_user_mock = self.mock_add_user()

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        self.assertFalse(delete_user_mock.called)
        for call in list_users_mock.calls:
            self.assertNotEqual(call.request.url.params.get("user"), remote_user_uuid)
        self.assertEqual(add_user_mock.call_count, 1)
        self.assertEqual(
            get_request_data(add_user_mock)["role"], RoleEnum.PROJECT_MANAGER.value
        )


@override_settings(
    WALDUR_AUTH_SOCIAL={"ENABLE_EDUTEAMS_SYNC": True},
    task_always_eager=True,
    task_eager_propagates=True,
)
class RemoteProjectPermissionsConsentTestCase(RemoteProjectPermissionsBaseTestCase):
    """While the Terms of Service gate is on, only users who accepted the
    terms are pushed to the remote Waldur: it trusts this one to vet them."""

    def setUp(self):
        super().setUp()
        marketplace_models.OfferingTermsOfService.objects.create(
            offering=self.offering,
            terms_of_service="Terms",
            version="1.0",
            is_active=True,
        )

    def accept_terms(self, user):
        return marketplace_models.UserOfferingConsent.objects.create(
            user=user, offering=self.offering, version="1.0"
        )

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_role_grant_is_not_pushed_without_consent(self):
        eduteams_mock = self.mock_remote_eduteams()
        self.mock_list_projects()
        self.mock_list_users([])
        add_user_mock = self.mock_add_user()

        self.project.add_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.assertFalse(eduteams_mock.called)
        self.assertFalse(add_user_mock.called)

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_role_grant_is_pushed_with_consent(self):
        self.mock_remote_eduteams()
        self.mock_list_projects()
        self.mock_list_users([])
        add_user_mock = self.mock_add_user()
        self.accept_terms(self.new_user)

        self.project.add_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.assertEqual(
            get_request_data(add_user_mock),
            {
                "user": REMOTE_USER_UUID,
                "role": RoleEnum.PROJECT_ADMIN.value,
                "expiration_time": None,
            },
        )

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=False)
    def test_role_grant_is_pushed_without_consent_while_consent_is_not_enforced(
        self,
    ):
        self.mock_remote_eduteams()
        self.mock_list_projects()
        self.mock_list_users([])
        add_user_mock = self.mock_add_user()

        self.project.add_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.assertTrue(add_user_mock.called)

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_role_revocation_is_pushed_without_consent(self):
        # A user pushed before the gate was turned on is still withdrawn.
        self.mock_remote_eduteams()
        self.mock_list_projects()
        self.mock_list_users([{"expiration_time": None}])
        delete_user_mock = self.mock_delete_user()
        self.project.add_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.project.remove_user(user=self.new_user, role=ProjectRole.ADMIN)

        self.assertEqual(
            get_request_data(delete_user_mock),
            {"user": REMOTE_USER_UUID, "role": RoleEnum.PROJECT_ADMIN.value},
        )

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_sync_resource_team_withdraws_user_without_consent(self):
        manager = self.fixture.manager
        self.resource.backend_id = uuid.uuid4().hex
        self.resource.save()
        remote_manager_uuid = uuid.uuid4().hex
        self.mock_list_projects()
        eduteams_mock = self.mock_remote_eduteams()
        respx.get(
            f"{self.api_url}/api/marketplace-resources/{self.resource.backend_id}/team/"
        ).respond(
            200,
            json=[
                {
                    "url": f"{self.api_url}/api/users/{remote_manager_uuid}/",
                    "uuid": remote_manager_uuid,
                    "username": manager.username,
                    "full_name": manager.full_name,
                    "role": RoleEnum.PROJECT_MANAGER.value,
                    "expiration_time": None,
                    "offering_user_username": None,
                    "offering_user_state": None,
                }
            ],
        )
        self.mock_list_users([{"expiration_time": None}])
        delete_user_mock = self.mock_delete_user()
        add_user_mock = self.mock_add_user()

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        self.assertFalse(eduteams_mock.called)
        self.assertFalse(add_user_mock.called)
        self.assertEqual(
            get_request_data(delete_user_mock),
            {"user": remote_manager_uuid, "role": RoleEnum.PROJECT_MANAGER.value},
        )

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_sync_resource_team_pushes_user_with_consent(self):
        manager = self.fixture.manager
        self.accept_terms(manager)
        self.resource.backend_id = uuid.uuid4().hex
        self.resource.save()
        self.mock_list_projects()
        self.mock_remote_eduteams()
        respx.get(
            f"{self.api_url}/api/marketplace-resources/{self.resource.backend_id}/team/"
        ).respond(200, json=[])
        self.mock_list_users([])
        add_user_mock = self.mock_add_user()

        response = self.sync_team()

        self.assertEqual(202, response.status_code)
        self.assertEqual(
            get_request_data(add_user_mock)["role"], RoleEnum.PROJECT_MANAGER.value
        )
