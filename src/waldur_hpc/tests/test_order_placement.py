"""The allocation order HPC places goes through orders.services: it skips
what a person ordering would be asked, and keeps unique values unique."""

from django.test import TestCase

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_hpc import handlers
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import OfferingStates, OrderStates
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

UNIQUE_NAME = {
    "order": ["name"],
    "options": {"name": {"type": "string", "label": "Name", "unique": True}},
}


class AllocationOrderTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = structure_factories.UserFactory(username="taken")
        self.offering = marketplace_factories.OfferingFactory(
            state=OfferingStates.ACTIVE, options=UNIQUE_NAME
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)

    def test_order_executes_at_once(self):
        order, created = handlers.get_or_create_order(
            self.fixture.project, self.user, self.offering, self.plan
        )

        self.assertTrue(created)
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(order.resource.name, "taken")

    def test_an_order_refused_for_a_taken_value_is_left_out(self):
        orders_services.place_order(
            project=structure_factories.ProjectFactory(),
            offering=self.offering,
            plan=self.plan,
            attributes={"name": "taken"},
            actor=orders_services.OrderActor.system(self.user),
            end_date=None,
            skip=orders_services.OrderCheckSkip.DECIDED_ELSEWHERE,
        )

        order, created = handlers.get_or_create_order(
            self.fixture.project, self.user, self.offering, self.plan
        )

        # Logged and left out: the account's sign-in goes on.
        self.assertIsNone(order)
        self.assertFalse(created)
        self.assertFalse(
            marketplace_models.Order.objects.filter(
                project=self.fixture.project
            ).exists()
        )
