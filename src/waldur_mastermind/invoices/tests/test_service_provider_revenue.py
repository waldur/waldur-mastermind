from rest_framework import status, test

from waldur_mastermind.invoices.tests import factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures


class ServiceProviderRevenueTest(test.APITestCase):
    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.invoice = factories.InvoiceFactory(customer=self.fixture.customer)
        self.url = marketplace_factories.ServiceProviderFactory.get_url(
            self.fixture.service_provider, "revenue"
        )

    def test_revenue_keeps_the_fraction(self):
        for unit_price, quantity in (("4.6", 64), ("2", 128), ("0.08", 2000)):
            factories.InvoiceItemFactory(
                invoice=self.invoice,
                project=self.fixture.project,
                resource=self.fixture.resource,
                unit_price=unit_price,
                quantity=quantity,
            )
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.json()[0]["total"], 710.4)
        self.assertEqual(
            (response.json()[0]["year"], response.json()[0]["month"]),
            (self.invoice.year, self.invoice.month),
        )

    def test_anonymous_is_not_let_in(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_unknown_provider_is_not_found(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.get(
            self.url.replace(self.fixture.service_provider.uuid.hex, "0" * 32)
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
