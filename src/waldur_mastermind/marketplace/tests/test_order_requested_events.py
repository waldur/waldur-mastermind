"""A new update or terminate order logs that the resource change was requested.

Hooks and other event consumers rely on these events to learn about a request
before anyone approves it; a creation request is logged by the resource handler.
"""

from rest_framework import test

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes
from waldur_mastermind.marketplace.tests import fixtures

REQUESTED_EVENTS = {
    EventType.MARKETPLACE_RESOURCE_UPDATE_REQUESTED,
    EventType.MARKETPLACE_RESOURCE_TERMINATE_REQUESTED,
}


class OrderRequestedEventTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource

    def create_order(self, order_type, state):
        Event.objects.all().delete()
        models.Order.objects.create(
            resource=self.resource,
            offering=self.resource.offering,
            project=self.resource.project,
            type=order_type,
            state=state,
            created_by=self.fixture.staff,
        )
        return set(Event.objects.values_list("event_type", flat=True))

    def assert_requested(self, order_type, expected, verb):
        for state in (OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER):
            with self.subTest(state=state):
                emitted = self.create_order(order_type, state) & REQUESTED_EVENTS
                self.assertEqual(emitted, {expected})
                event = Event.objects.get(event_type=expected)
                self.assertEqual(event.context["resource_uuid"], self.resource.uuid.hex)
                self.assertEqual(
                    event.message,
                    f"Resource {self.resource.name} {verb} has been requested.",
                )

    def test_update_order_logs_update_requested(self):
        self.assert_requested(
            OrderTypes.UPDATE, EventType.MARKETPLACE_RESOURCE_UPDATE_REQUESTED, "update"
        )

    def test_terminate_order_logs_terminate_requested(self):
        self.assert_requested(
            OrderTypes.TERMINATE,
            EventType.MARKETPLACE_RESOURCE_TERMINATE_REQUESTED,
            "deletion",
        )

    def test_create_order_logs_neither(self):
        for state in (OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER):
            with self.subTest(state=state):
                emitted = self.create_order(OrderTypes.CREATE, state)
                self.assertFalse(emitted & REQUESTED_EVENTS)

    def test_order_created_in_a_later_state_logs_neither(self):
        # Imported and backfilled orders are created already executing or done.
        for state in (OrderStates.EXECUTING, OrderStates.DONE):
            with self.subTest(state=state):
                emitted = self.create_order(OrderTypes.TERMINATE, state)
                self.assertFalse(emitted & REQUESTED_EVENTS)
