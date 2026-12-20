"""What proposal and marketplace_support show on an order costs the same for
any page size, in the order list and in the orders nested in a resource list.

``award`` and ``issue`` are contributions (``waldur_core.core.contributions``).
A resource renders its orders one at a time, so it preloads them for the page.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import models as proposal_models
from waldur_mastermind.proposal.tests import factories as proposal_factories
from waldur_mastermind.support.tests import factories as support_factories


class OrderContributionsTest(test.APITransactionTestCase):
    PAGE_SIZES = (2, 6)

    def setUp(self):
        project = structure_factories.ProjectFactory()
        offering = marketplace_factories.OfferingFactory()
        self.issues = {}
        for i in range(max(self.PAGE_SIZES)):
            resource = marketplace_factories.ResourceFactory(
                project=project,
                offering=offering,
                state=ResourceStates.CREATING,
                name=f"resource-{i:02d}",
            )
            order = marketplace_factories.OrderFactory(
                project=project,
                offering=offering,
                resource=resource,
                state=OrderStates.EXECUTING,
            )
            self.issues[order.uuid.hex] = support_factories.IssueFactory(
                resource=order, project=project
            )
            requested = proposal_factories.RequestedOfferingFactory(offering=offering)
            proposal_models.AwardedResource.objects.create(
                proposal=proposal_factories.ProposalFactory(
                    round=proposal_factories.RoundFactory(call=requested.call)
                ),
                requested_offering=requested,
                resource=resource,
                limits={"cpu": 1},
            )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def get(self, url, fields, page_size):
        params = [("page_size", page_size), ("field", "uuid")]
        params += [("field", name) for name in fields]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def assert_page_size_costs_nothing(self, url, fields):
        self.get(url, fields, 1)  # warm the caches a first request fills
        _, small = self.get(url, fields, self.PAGE_SIZES[0])
        _, large = self.get(url, fields, self.PAGE_SIZES[1])
        self.assertEqual(small, large)

    def test_order_list_costs_the_same_for_any_page_size(self):
        for fields in (("award", "issue"), ("award",), ("issue",)):
            with self.subTest(fields=fields):
                self.assert_page_size_costs_nothing("/api/marketplace-orders/", fields)

    def test_orders_nested_in_resources_cost_the_same_for_any_page_size(self):
        self.assert_page_size_costs_nothing(
            "/api/marketplace-resources/", ("creation_order", "order_in_progress")
        )

    def test_values(self):
        rows, _ = self.get("/api/marketplace-orders/", ("award", "issue"), 1)
        row = rows[0]

        self.assertEqual(row["issue"]["key"], self.issues[str(row["uuid"])].key)
        self.assertEqual(row["award"]["awarded_limits"], {"cpu": 1})
        self.assertTrue(row["award"]["can_read"])
