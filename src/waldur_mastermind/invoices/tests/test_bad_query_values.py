"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from datetime import UTC, datetime

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.invoices.tests import factories


class InvoiceQueryParameterTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))

    def assert_refused(self, url, name, values):
        for value in values:
            with self.subTest(url=url, value=value):
                response = self.client.get(url, {name: value})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn(name, str(response.data))

    def test_start_year_filters_items(self):
        item = factories.InvoiceItemFactory(start=datetime(2025, 5, 1, tzinfo=UTC))
        factories.InvoiceItemFactory(start=datetime(2026, 5, 1, tzinfo=UTC))

        for year, expected in ((2025, [item.uuid.hex]), (1, []), (9999, [])):
            with self.subTest(year=year):
                response = self.client.get("/api/invoice-items/", {"start_year": year})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual([row["uuid"] for row in response.data], expected)

    def test_bad_query_value_of_start_year_is_refused(self):
        for url in ("/api/invoice-items/", "/api/invoice-items/total_price/"):
            self.assert_refused(
                url,
                "start_year",
                ("garbage", "-1", "0", "10000", "99999999999999999999"),
            )

    def test_bad_query_value_of_customers_count_is_refused(self):
        self.assert_refused(
            "/api/invoices/growth/",
            "customers_count",
            ("garbage", "-1", "99999999999999999999"),
        )
