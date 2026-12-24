import types
from decimal import Decimal
from typing import Any

from rest_framework import test

from waldur_core.core.tests.helpers import present
from waldur_mastermind.marketplace.enums import BillingTypes, OfferingStates
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.proposal import utils as proposal_utils
from waldur_mastermind.proposal.enums import ProposalStates, RequestedOfferingStates
from waldur_mastermind.proposal.tests import factories as proposal_factories


class ProvisionProblemGoldenTest(test.APITestCase):
    """provision_problem holds an awarded item to the rules for a new
    resource, with these messages."""

    def setUp(self):
        self.offering = factories.OfferingFactory(
            state=OfferingStates.ACTIVE, name="Cloud"
        )
        present(self.offering.customer).name = "Provider"
        present(self.offering.customer).save()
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
        awarded: Any = types.SimpleNamespace(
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
                "The provider of Cloud, Provider, is archived.",
            ),
            (
                lambda: setattr(self.plan, "archived", True),
                "The plan Basic of Cloud is archived.",
            ),
        ):
            self.offering.refresh_from_db()
            present(self.offering.customer).refresh_from_db()
            self.plan.refresh_from_db()
            change()
            for limits in (None, {}, {"gpu": 1}):
                self.assertEqual(self.problem(limits), expected, limits)


class ProposalOrderabilityMessagesTest(test.APITestCase):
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

    def test_unorderable_requests(self):
        [message] = proposal_utils.unorderable_requests(self.proposal)
        self.assertEqual(message, f"{self.offering.name}: Invalid types: gpu")

    def test_unorderable_award(self):
        message = proposal_utils.unorderable_award(self.proposal)
        self.assertEqual(
            message,
            f"{self.offering.name} does not accept the limits: Invalid types: gpu",
        )

    def test_provision_problem(self):
        proposal_utils.prefill_awarded_resources(self.proposal)
        (awarded,) = self.proposal.awarded_resources.all()
        self.assertEqual(
            proposal_utils.provision_problem(awarded),
            f"{self.offering.name} does not accept the limits: Invalid types: gpu",
        )
