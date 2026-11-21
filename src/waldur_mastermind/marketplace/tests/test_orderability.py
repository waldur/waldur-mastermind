from decimal import Decimal

from rest_framework import test

from waldur_mastermind.marketplace import orderability
from waldur_mastermind.marketplace.enums import BillingTypes, OfferingStates
from waldur_mastermind.marketplace.tests import factories


class OrderProblemTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.ACTIVE)
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            min_value=1,
            max_value=64,
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        factories.PlanComponentFactory(
            plan=self.plan, component=self.component, price=Decimal(1)
        )

    def problem(self, limits=None):
        return orderability.order_problem(self.offering, self.plan, limits)

    def test_orderable(self):
        self.assertEqual(self.problem({"cores": 8}), "")
        self.assertEqual(self.problem(), "")

    def test_paused_offering_still_takes_orders(self):
        self.offering.state = OfferingStates.PAUSED
        self.assertEqual(self.problem(), "")

    def test_archived_offering(self):
        self.offering.state = OfferingStates.ARCHIVED
        self.assertIn("takes no orders", self.problem())

    def test_blocked_provider(self):
        self.offering.customer.blocked = True
        self.assertIn("is blocked", self.problem())

    def test_archived_plan(self):
        self.plan.archived = True
        self.assertIn("is archived", self.problem())

    def test_limits_outside_bounds(self):
        self.assertIn("does not accept the limits", self.problem({"cores": 100}))

    def test_limits_that_are_not_numbers(self):
        self.assertIn("does not accept the limits", self.problem({"cores": "many"}))

    def test_error_text_flattens_nested_messages(self):
        self.assertEqual(
            orderability.error_text({"limits": ["too big", {"cores": "no"}]}),
            "too big no",
        )
