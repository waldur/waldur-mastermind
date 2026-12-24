from decimal import Decimal
from unittest import mock

from rest_framework import serializers, test

from waldur_core.core.tests.helpers import present
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingModes,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.orders import queries as order_queries
from waldur_mastermind.marketplace.resources import limits as resource_limits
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
        return order_queries.order_problem(self.offering, self.plan, limits)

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
        present(self.offering.customer).blocked = True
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
            order_queries.error_text({"limits": ["too big", {"cores": "no"}]}),
            "too big no",
        )


class OrderProblemEdgeCasesTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.ACTIVE)
        self.cores = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            billed_per_plan=True,
        )
        self.usage_plan = factories.PlanFactory(
            offering=self.offering, billing_mode=BillingModes.USAGE
        )
        factories.PlanComponentFactory(
            plan=self.usage_plan, component=self.cores, price=Decimal(1)
        )

    def test_limits_on_a_component_the_plan_bills_as_usage_are_refused(self):
        problem = order_queries.order_problem(
            self.offering, self.usage_plan, {"cores": 4}
        )
        self.assertIn("Invalid types: cores", problem)
        # As the order endpoint refuses them.
        with self.assertRaises(serializers.ValidationError):
            resource_limits.validate_limits(
                {"cores": 4}, self.offering, is_creation=True, plan=self.usage_plan
            )
        self.assertEqual(
            order_queries.order_problem(self.offering, self.usage_plan, {}), ""
        )
        # Without the plan the component takes limits as stored.
        self.assertEqual(
            order_queries.order_problem(self.offering, None, {"cores": 4}), ""
        )

    def test_archived_provider(self):
        present(self.offering.customer).archived = True
        self.assertIn("is archived", order_queries.order_problem(self.offering))

    def test_none_skips_the_limits_and_an_empty_dict_checks_them(self):
        with mock.patch.object(
            order_queries,
            "validate_orderable_limits",
            wraps=order_queries.validate_orderable_limits,
        ) as validate:
            self.assertEqual(
                order_queries.order_problem(self.offering, self.usage_plan, None), ""
            )
            validate.assert_not_called()
            self.assertEqual(
                order_queries.order_problem(self.offering, self.usage_plan, {}), ""
            )
            validate.assert_called_once_with({}, self.offering, self.usage_plan)


class ChangeProblemTest(test.APITestCase):
    """An update order on an existing resource, as the marketplace's
    ``update_limits`` and ``switch_plan`` take it."""

    def setUp(self):
        self.offering = factories.OfferingFactory(
            state=OfferingStates.ACTIVE, type=BASIC_OFFERING, name="Cloud"
        )
        self.cores = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            min_value=1,
            max_value=64,
        )
        self.plan = self.plan_with_cores("Basic")
        self.other_plan = self.plan_with_cores("Large")
        self.resource = factories.ResourceFactory(
            offering=self.offering, plan=self.plan, limits={"cores": 4}
        )

    def plan_with_cores(self, name):
        plan = factories.PlanFactory(offering=self.offering, name=name)
        factories.PlanComponentFactory(
            plan=plan, component=self.cores, price=Decimal(1)
        )
        return plan

    def test_resize(self):
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}), ""
        )

    def test_resize_on_an_archived_plan(self):
        self.plan.archived = True
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}), ""
        )

    def test_resize_with_a_blocked_or_archived_provider(self):
        present(self.offering.customer).blocked = True
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}), ""
        )
        present(self.offering.customer).archived = True
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}), ""
        )

    def test_resize_on_an_offering_that_takes_no_orders(self):
        self.offering.state = OfferingStates.ARCHIVED
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}),
            "The offering Cloud is archived and takes no orders.",
        )

    def test_resize_outside_the_bounds(self):
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 100}),
            "Cloud does not accept the limits: "
            "The limit 100 value cannot be more than 64.00.",
        )

    def test_resize_where_the_offering_type_takes_no_limit_changes(self):
        self.offering.type = "Test.NoLimitUpdates"
        self.assertEqual(
            order_queries.change_problem(self.resource, limits={"cores": 8}),
            "The limits of Cloud resources cannot be changed.",
        )

    def test_switch(self):
        self.assertEqual(
            order_queries.change_problem(self.resource, self.other_plan), ""
        )

    def test_switch_to_an_archived_plan(self):
        self.other_plan.archived = True
        self.assertEqual(
            order_queries.change_problem(self.resource, self.other_plan),
            "The plan Large of Cloud is archived.",
        )

    def test_switch_to_a_plan_of_another_offering(self):
        foreign = factories.PlanFactory(name="Elsewhere")
        self.assertEqual(
            order_queries.change_problem(self.resource, foreign),
            "The plan Elsewhere does not belong to Cloud.",
        )

    def test_switch_with_limits_holds_them_to_the_new_plan(self):
        # The new plan bills the cores as usage, so they take no limit.
        self.cores.billed_per_plan = True
        self.cores.save()
        usage = factories.PlanFactory(
            offering=self.offering, name="Usage", billing_mode=BillingModes.USAGE
        )
        factories.PlanComponentFactory(
            plan=usage, component=self.cores, price=Decimal(1)
        )
        self.assertEqual(
            order_queries.change_problem(self.resource, usage, {"cores": 8}),
            "Cloud does not accept the limits: Invalid types: cores",
        )

    def test_none_skips_the_limits(self):
        self.offering.type = "Test.NoLimitUpdates"
        self.assertEqual(order_queries.change_problem(self.resource), "")
