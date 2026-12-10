from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_openstack.tests import factories, fixtures


class InstanceExternalIpFilterTest(test.APITestCase):
    """An instance two of whose ports have a floating IP of the address is
    listed once, with a state filter and without.

    The state filter used to wrap the list in SELECT DISTINCT, which hid the
    row the join through ports and floating IPs adds per match. A floating
    IP address is unique only
    within a tenant, so two can share one."""

    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.instance = self.fixture.instance
        self.address = "192.0.2.10"
        for tenant in (self.fixture.tenant, factories.TenantFactory()):
            port = factories.PortFactory(
                instance=self.instance,
                tenant=self.fixture.tenant,
                project=self.fixture.project,
            )
            factories.FloatingIPFactory(
                port=port,
                tenant=tenant,
                address=self.address,
                state=CoreStates.OK,
            )
        self.client.force_authenticate(self.fixture.staff)

    def list_instances(self, **params):
        response = self.client.get(
            factories.InstanceFactory.get_list_url(),
            {"external_ip": self.address, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([i["uuid"] for i in response.data], [self.instance.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_listed_once_with_a_state_filter(self):
        self.list_instances(state=["OK"])

    def test_listed_once_without_one(self):
        self.list_instances()
