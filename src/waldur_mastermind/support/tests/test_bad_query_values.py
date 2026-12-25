"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from datetime import UTC, datetime

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.support.tests import factories


class ResolutionYearMonthTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))
        self.url = factories.IssueFactory.get_list_url()

    def test_issues_resolved_in_the_month_are_listed(self):
        issue = factories.IssueFactory(resolution_date=datetime(2026, 5, 9, tzinfo=UTC))
        factories.IssueFactory(resolution_date=datetime(2026, 6, 9, tzinfo=UTC))

        for value in ("2026-05", "2026-5"):
            with self.subTest(value=value):
                response = self.client.get(self.url, {"resolution_year_month": value})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(
                    [item["uuid"] for item in response.data], [issue.uuid.hex]
                )

    def test_bad_query_value_is_refused(self):
        for url in (self.url, self.url + "facets/"):
            for value in (
                "garbage",
                "-1",
                "2026",
                "2026-x",
                "0-01",
                "99999-01",
                "99999999999999999999",
            ):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {"resolution_year_month": value})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn("resolution_year_month", response.data)
