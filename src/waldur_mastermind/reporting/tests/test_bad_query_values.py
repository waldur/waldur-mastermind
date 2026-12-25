"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory

HUGE = "99999999999999999999"


class StatsQueryParameterTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))

    def get(self, action, **params):
        return self.client.get(f"/api/marketplace-stats/{action}/", params)

    def test_bad_query_value_is_refused(self):
        for action, name, values in (
            ("top_service_providers_by_resources", "limit", ("-1", HUGE)),
            ("resource_provisioning_stats", "last_minutes", (HUGE, "-" + HUGE)),
            (
                "resources_missing_usage",
                "billing_period",
                ("garbage", "0-01", "99999-01", HUGE + "-01"),
            ),
        ):
            for value in values:
                with self.subTest(action=action, value=value):
                    response = self.get(action, **{name: value})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn(name, str(response.data))

    def test_bad_query_value_of_a_month_range_is_refused(self):
        response = self.get(
            "component_usages_per_month", start="99999-01", end="99999-02"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.data), {"start", "end"})

    def test_values_that_were_accepted_still_are(self):
        for action, params in (
            ("top_service_providers_by_resources", {"limit": "0"}),
            ("top_service_providers_by_resources", {"limit": "abc"}),
            ("resource_provisioning_stats", {"last_minutes": "-1"}),
            ("resources_missing_usage", {"billing_period": "2026-05"}),
        ):
            with self.subTest(action=action, params=params):
                response = self.get(action, **params)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
