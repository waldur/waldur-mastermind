import types
from decimal import Decimal
from unittest import mock

from rest_framework import serializers, test

from waldur_mastermind.marketplace import orderability
from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.enums import (
    BillingModes,
    BillingTypes,
    OfferingStates,
)
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.proposal import utils as proposal_utils
from waldur_mastermind.proposal.enums import ProposalStates, RequestedOfferingStates
from waldur_mastermind.proposal.tests import factories as proposal_factories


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


class ProvisionProblemGoldenTest(test.APITestCase):
    """provision_problem gives the messages it gave before it moved here."""

    def setUp(self):
        self.offering = factories.OfferingFactory(
            state=OfferingStates.ACTIVE, name="Cloud"
        )
        self.offering.customer.name = "Provider"
        self.offering.customer.save()
        cores = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cores",
            billing_type=BillingTypes.LIMIT,
            min_value=1,
            max_value=64,
        )
        factories.OfferingComponentFactory(
            offering=self.offering, type="ram", billing_type=BillingTypes.FIXED
        )
        self.plan = factories.PlanFactory(offering=self.offering, name="Basic")
        factories.PlanComponentFactory(
            plan=self.plan, component=cores, price=Decimal(1)
        )

    def problem(self, limits):
        awarded = types.SimpleNamespace(
            requested_offering=types.SimpleNamespace(offering=self.offering),
            effective_plan=self.plan,
            limits=limits,
        )
        return proposal_utils.provision_problem(awarded)

    def test_limits(self):
        refused = "Cloud does not accept the limits: "
        for limits, expected in (
            (None, ""),
            ({}, ""),
            ({"cores": 8}, ""),
            ({"cores": "8"}, refused + "Every limit must be a number."),
            ({"cores": "many"}, refused + "Every limit must be a number."),
            ({"cores": ""}, refused + "Every limit must be a number."),
            ({"cores": None}, refused + "Every limit must be a number."),
            ({"cores": 0}, refused + "The limit 0 value cannot be less than 1.00."),
            ({"cores": 8.5}, refused + "The limit 8.5 value must be a whole number."),
            ({"gpu": 1}, refused + "Invalid types: gpu"),
            ({"ram": 1}, refused + "Invalid types: ram"),
            ({"cores": 8, "gpu": 1, "zzz": 2}, refused + "Invalid types: gpu, zzz"),
        ):
            self.assertEqual(self.problem(limits), expected, limits)

    def test_offering_provider_and_plan(self):
        for change, expected in (
            (
                lambda: setattr(self.offering, "state", OfferingStates.ARCHIVED),
                "The offering Cloud is archived and takes no orders.",
            ),
            (
                lambda: setattr(self.offering, "state", OfferingStates.DRAFT),
                "The offering Cloud is draft and takes no orders.",
            ),
            (
                lambda: setattr(self.offering.customer, "blocked", True),
                "The provider of Cloud, Provider, is blocked.",
            ),
            (
                lambda: setattr(self.offering.customer, "archived", True),
                "The provider of Cloud, Provider, is blocked.",
            ),
            (
                lambda: setattr(self.plan, "archived", True),
                "The plan Basic of Cloud is archived.",
            ),
        ):
            self.offering.refresh_from_db()
            self.offering.customer.refresh_from_db()
            self.plan.refresh_from_db()
            change()
            for limits in (None, {}, {"gpu": 1}):
                self.assertEqual(self.problem(limits), expected, limits)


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
        problem = orderability.order_problem(
            self.offering, self.usage_plan, {"cores": 4}
        )
        self.assertIn("Invalid types: cores", problem)
        # As the order endpoint refuses them.
        with self.assertRaises(serializers.ValidationError):
            marketplace_utils.validate_limits(
                {"cores": 4}, self.offering, is_creation=True, plan=self.usage_plan
            )
        self.assertEqual(
            orderability.order_problem(self.offering, self.usage_plan, {}), ""
        )
        # Without the plan the component takes limits as stored.
        self.assertEqual(
            orderability.order_problem(self.offering, None, {"cores": 4}), ""
        )

    def test_archived_provider(self):
        self.offering.customer.archived = True
        self.assertIn("is blocked", orderability.order_problem(self.offering))

    def test_none_skips_the_limits_and_an_empty_dict_checks_them(self):
        with mock.patch.object(
            orderability,
            "validate_orderable_limits",
            wraps=orderability.validate_orderable_limits,
        ) as validate:
            self.assertEqual(
                orderability.order_problem(self.offering, self.usage_plan, None), ""
            )
            validate.assert_not_called()
            self.assertEqual(
                orderability.order_problem(self.offering, self.usage_plan, {}), ""
            )
            validate.assert_called_once_with({}, self.offering, self.usage_plan)

    def test_the_limit_number_message_is_translated(self):
        with mock.patch.object(
            orderability, "gettext_lazy", side_effect=lambda text: f"[{text}]"
        ):
            problem = orderability.order_problem(self.offering, None, {"cores": "many"})
        self.assertIn("[Every limit must be a number.]", problem)


class ProposalPathsUseTheSharedCheckTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.ACTIVE)
        component = factories.OfferingComponentFactory(
            offering=self.offering, type="cpu", billing_type=BillingTypes.LIMIT
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        factories.PlanComponentFactory(plan=self.plan, component=component, price=1)
        self.requested_offering = proposal_factories.RequestedOfferingFactory(
            offering=self.offering,
            plan=self.plan,
            state=RequestedOfferingStates.ACCEPTED,
        )
        self.proposal = proposal_factories.ProposalFactory(
            round=proposal_factories.RoundFactory(call=self.requested_offering.call),
            state=ProposalStates.ACCEPTED,
            project=None,
        )
        proposal_factories.RequestedResourceFactory(
            proposal=self.proposal,
            requested_offering=self.requested_offering,
            limits={"gpu": 5},
        )

    def patched(self, name):
        return mock.patch.object(
            proposal_utils, name, wraps=getattr(orderability, name)
        )

    def test_the_proposal_module_uses_the_marketplace_functions(self):
        self.assertIs(
            proposal_utils.validate_orderable_limits,
            orderability.validate_orderable_limits,
        )
        self.assertIs(proposal_utils.order_problem, orderability.order_problem)

    def test_unorderable_requests(self):
        with self.patched("validate_orderable_limits") as validate:
            [message] = proposal_utils.unorderable_requests(self.proposal)
        validate.assert_called_once_with({"gpu": 5}, self.offering, self.plan)
        self.assertEqual(message, f"{self.offering.name}: Invalid types: gpu")

    def test_unorderable_award(self):
        with self.patched("validate_orderable_limits") as validate:
            message = proposal_utils.unorderable_award(self.proposal)
        validate.assert_called_once_with({"gpu": 5}, self.offering, self.plan)
        self.assertEqual(
            message,
            f"{self.offering.name} does not accept the limits: Invalid types: gpu",
        )

    def test_provision_problem(self):
        proposal_utils.prefill_awarded_resources(self.proposal)
        (awarded,) = self.proposal.awarded_resources.all()
        with self.patched("order_problem") as order_problem:
            problem = proposal_utils.provision_problem(awarded)
        order_problem.assert_called_once_with(self.offering, self.plan, {"gpu": 5})
        self.assertIn("Invalid types: gpu", problem)
