from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_openstack import models
from waldur_openstack.tests import factories, fixtures


class RbacOnlyNetworkFilterTest(test.APITestCase):
    """A network shared with a tenant under two policy types, shared and
    external, is listed once among the tenant's RBAC networks, and so is its
    subnet, with a state filter and without.

    The rbac_only branch joined the network's RBAC policies, one row per
    policy; the state filter's SELECT DISTINCT used to hide the second."""

    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.tenant = factories.TenantFactory()
        self.network = factories.NetworkFactory(
            tenant=self.fixture.tenant, state=CoreStates.OK
        )
        self.subnet = factories.SubNetFactory(
            network=self.network, tenant=self.fixture.tenant, state=CoreStates.OK
        )
        for policy_type in (
            models.NetworkRBACPolicy.NetworkShareType.SHARED,
            models.NetworkRBACPolicy.NetworkShareType.EXTERNAL,
        ):
            factories.NetworkRBACPolicyFactory(
                network=self.network,
                target_tenant=self.tenant,
                policy_type=policy_type,
            )
        self.client.force_authenticate(self.fixture.staff)

    def assert_listed_once(self, factory, row, **params):
        response = self.client.get(
            factory.get_list_url(),
            {"tenant_uuid": self.tenant.uuid.hex, "rbac_only": "true", **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([r["uuid"] for r in response.data], [row.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_network_listed_once_with_a_state_filter(self):
        self.assert_listed_once(factories.NetworkFactory, self.network, state=["OK"])

    def test_network_listed_once_without_one(self):
        self.assert_listed_once(factories.NetworkFactory, self.network)

    def test_subnet_listed_once_with_a_state_filter(self):
        self.assert_listed_once(factories.SubNetFactory, self.subnet, state=["OK"])

    def test_subnet_listed_once_without_one(self):
        self.assert_listed_once(factories.SubNetFactory, self.subnet)
