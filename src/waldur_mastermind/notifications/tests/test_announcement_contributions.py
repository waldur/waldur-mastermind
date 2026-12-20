"""The maintenance fields of admin announcements cost the same for any page
size. notifications contributes them (``waldur_core.core.contributions``)."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.notifications.tests import factories


class AnnouncementMaintenanceContributionTest(test.APITransactionTestCase):
    PAGE_SIZES = (2, 5)

    def setUp(self):
        for _ in range(max(self.PAGE_SIZES)):
            maintenance = marketplace_factories.MaintenanceAnnouncementFactory(
                admin_announcement=factories.AdminAnnouncementFactory()
            )
            for _ in range(2):
                marketplace_factories.MaintenanceAnnouncementOfferingFactory(
                    maintenance=maintenance
                )
        factories.AdminAnnouncementFactory()  # one without a maintenance
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def get(self, page_size):
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                "/api/admin-announcements/", {"page_size": page_size}
            )
        self.assertEqual(response.status_code, 200)
        return response.data, len(queries)

    def test_page_costs_the_same_for_any_size(self):
        self.get(1)  # warm the caches a first request fills
        _, small = self.get(self.PAGE_SIZES[0])
        _, large = self.get(self.PAGE_SIZES[1])
        self.assertEqual(small, large)

    def test_values(self):
        rows, _ = self.get(max(self.PAGE_SIZES) + 1)
        with_maintenance = [row for row in rows if row["maintenance_uuid"]]
        without = [row for row in rows if not row["maintenance_uuid"]]

        self.assertEqual(len(with_maintenance), max(self.PAGE_SIZES))
        self.assertEqual(len(with_maintenance[0]["maintenance_affected_offerings"]), 2)
        self.assertTrue(with_maintenance[0]["maintenance_service_provider"])
        self.assertEqual(len(without), 1)
        self.assertEqual(without[0]["maintenance_affected_offerings"], [])
        self.assertIsNone(without[0]["maintenance_name"])
