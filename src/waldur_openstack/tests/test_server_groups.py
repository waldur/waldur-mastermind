from unittest.mock import patch

from ddt import data, ddt
from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_openstack import models
from waldur_openstack.enums import ServerGroupPolicies

from . import factories, fixtures


class BaseServerGroupTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()


@ddt
class ServerGroupCreateTest(BaseServerGroupTest):
    def setUp(self):
        super().setUp()
        self.valid_data = {"name": "Server group name", "policy": "affinity"}
        self.url = factories.TenantFactory.get_url(
            self.fixture.tenant, "create_server_group"
        )

    @data("staff", "owner", "admin", "manager")
    def test_user_with_access_can_create_server_group(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))

        response = self.client.post(self.url, data=self.valid_data)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(models.ServerGroup.objects.count(), 1)

    @data(
        ServerGroupPolicies.AFFINITY,
        ServerGroupPolicies.ANTI_AFFINITY,
        ServerGroupPolicies.SOFT_AFFINITY,
        ServerGroupPolicies.SOFT_ANTI_AFFINITY,
    )
    def test_server_group_can_be_created_with_any_valid_policy(self, policy):
        self.client.force_authenticate(self.fixture.admin)
        payload = {"name": f"sg-{policy}", "policy": policy}

        response = self.client.post(self.url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        server_group = models.ServerGroup.objects.get(name=payload["name"])
        self.assertEqual(server_group.policy, policy)

    def test_server_group_cannot_be_created_with_invalid_policy(self):
        self.client.force_authenticate(self.fixture.admin)
        payload = {"name": "invalid-policy-sg", "policy": "invalid-policy"}

        response = self.client.post(self.url, data=payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_server_group_name_should_be_unique(self):
        self.client.force_authenticate(self.fixture.admin)
        payload = self.valid_data
        payload["name"] = self.fixture.server_group.name
        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_server_group_creation_starts_sync_task(self):
        self.client.force_authenticate(self.fixture.admin)

        with patch(
            "waldur_openstack.executors.ServerGroupCreateExecutor.execute"
        ) as mocked_execute:
            response = self.client.post(self.url, data=self.valid_data)

            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
            server_group = models.ServerGroup.objects.get(name=self.valid_data["name"])

            mocked_execute.assert_called_once_with(server_group)


@ddt
class ServerGroupDeleteTest(BaseServerGroupTest):
    def setUp(self):
        super().setUp()
        self.server_group = factories.ServerGroupFactory(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            state=CoreStates.OK,
        )
        self.url = factories.ServerGroupFactory.get_url(self.server_group)

    @data("admin", "manager", "staff", "owner")
    def test_project_administrator_can_delete_server_group(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))

        with patch(
            "waldur_openstack.executors.ServerGroupDeleteExecutor.execute"
        ) as mocked_execute:
            response = self.client.delete(self.url)
            self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)

            mocked_execute.assert_called_once_with(
                self.server_group, force=False, is_async=True
            )

    def test_server_group_can_be_deleted_from_erred_state(self):
        self.server_group.state = CoreStates.ERRED
        self.server_group.save()

        self.client.force_authenticate(self.fixture.admin)
        response = self.client.delete(self.url)

        self.assertEqual(response.status_code, status.HTTP_202_ACCEPTED)


@ddt
class ServerGroupCollectionCreateTest(BaseServerGroupTest):
    """Server groups are created through the tenant's create_server_group action.

    The collection route has no tenant to create one under, so it is closed
    rather than left to fail.
    """

    @data("staff", "owner", "admin", "member", "user")
    def test_collection_route_does_not_create_a_server_group(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))

        response = self.client.post(
            factories.ServerGroupFactory.get_list_url(),
            {"name": "server group", "policy": ServerGroupPolicies.AFFINITY},
        )

        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)
        self.assertFalse(models.ServerGroup.objects.exists())
