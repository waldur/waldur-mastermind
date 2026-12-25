"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory


class BillingPeriodYearTest(test.APITestCase):
    urls = (
        "/api/marketplace-component-usages/",
        "/api/marketplace-component-user-usages/",
    )

    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))

    def test_first_and_last_years_are_accepted(self):
        for url in self.urls:
            for value in (1, 9999):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {"billing_period_year": value})

                    self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_bad_query_value_is_refused(self):
        for url in self.urls:
            for value in ("garbage", "-1", "0", "10000", "99999999999999999999"):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {"billing_period_year": value})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("billing_period_year", response.data)
