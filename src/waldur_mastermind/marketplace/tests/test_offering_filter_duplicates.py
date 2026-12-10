from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories


class OfferingAllowedCustomerFilterTest(test.APITestCase):
    """An offering in several of an organization's groups is listed once for
    that organization, with a state filter and without.

    The state filter used to wrap the list in SELECT DISTINCT, which hid the
    row the join through the offering's groups adds per group."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.customer = self.fixture.customer
        self.offering = factories.OfferingFactory(
            shared=True, state=OfferingStates.ACTIVE
        )
        for _ in range(2):
            group = structure_factories.OrganizationGroupFactory()
            self.offering.organization_groups.add(group)
            self.customer.organization_groups.add(group)
        self.client.force_authenticate(self.fixture.staff)

    def list_offerings(self, url, **params):
        response = self.client.get(
            url, {"allowed_customer_uuid": self.customer.uuid.hex, **params}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([o["uuid"] for o in response.data], [self.offering.uuid.hex])
        self.assertEqual(response["X-Result-Count"], "1")

    def test_listed_once_with_a_state_filter(self):
        self.list_offerings(factories.OfferingFactory.get_list_url(), state=["Active"])

    def test_listed_once_without_one(self):
        self.list_offerings(factories.OfferingFactory.get_list_url())

    def test_listed_once_in_the_public_catalog(self):
        self.list_offerings(
            factories.OfferingFactory.get_public_list_url(), state=["Active"]
        )
