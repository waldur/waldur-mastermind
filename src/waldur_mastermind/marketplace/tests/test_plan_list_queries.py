"""Listing plans and a provider's offerings costs the same for any page size."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories


class PlanListQueriesTest(test.APITestCase):
    PAGE_SIZES = (2, 6)

    def setUp(self):
        self.provider = factories.ServiceProviderFactory()
        for _ in range(max(self.PAGE_SIZES)):
            offering = factories.OfferingFactory(
                customer=self.provider.customer,
                shared=True,
                state=OfferingStates.ACTIVE,
            )
            plan = factories.PlanFactory(offering=offering)
            for component_type in ("cpu", "ram", "gpu"):
                factories.PlanComponentFactory(
                    plan=plan,
                    component=factories.OfferingComponentFactory(
                        offering=offering, type=component_type
                    ),
                )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def count_queries(self, url, page_size):
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(url, {"page_size": page_size})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return len(context)

    def assert_constant(self, url):
        self.count_queries(url, 1)  # Warms up what is cached per process.
        small, large = (self.count_queries(url, size) for size in self.PAGE_SIZES)
        self.assertEqual(small, large)

    def test_plans(self):
        self.assert_constant(reverse("marketplace-plan-list"))

    def test_offerings_of_a_provider(self):
        self.assert_constant(
            factories.ServiceProviderFactory.get_url(self.provider, "offerings")
        )
