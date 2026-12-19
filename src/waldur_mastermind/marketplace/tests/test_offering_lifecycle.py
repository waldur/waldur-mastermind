"""What a save of an offering announces (catalog.lifecycle)."""

from unittest import mock

from django.db import transaction
from rest_framework import test

from waldur_core.core import events as domain_events
from waldur_mastermind.marketplace.catalog import events
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.resources import handlers as resources_handlers
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.utils import real_on_commit

S = OfferingStates


class OfferingStateChangedTest(test.APITestCase):
    def setUp(self):
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.OfferingStateChanged,
            self.seen.append,
            dispatch_uid="test-offering-state",
        )
        self.addCleanup(domain_events.unsubscribe, "test-offering-state")
        self.offering = factories.OfferingFactory(state=S.ACTIVE)

    def test_a_new_offering_announces_nothing(self):
        self.assertEqual(self.seen, [])

    def test_a_state_change_carries_the_state_it_left(self):
        self.offering.state = S.PAUSED
        self.offering.save()

        (event,) = self.seen
        self.assertIs(event.offering, self.offering)
        self.assertEqual(event.previous_state, S.ACTIVE)

    def test_a_save_that_keeps_the_state_announces_nothing(self):
        self.offering.name = "renamed"
        self.offering.save()

        self.assertEqual(self.seen, [])

    def test_a_command_announces_the_change(self):
        self.offering.archive()
        self.offering.save(update_fields=["state"])

        self.assertEqual([e.previous_state for e in self.seen], [S.ACTIVE])

    def test_the_state_handlers_subscribe_in_their_tiers(self):
        tiers = {
            s.handler: s.tier
            for s in domain_events.subscriptions(events.OfferingStateChanged)
        }
        T = domain_events.Tier
        self.assertEqual(
            tiers[
                resources_handlers.disable_service_settings_without_existing_resource_when_archived
            ],
            T.IN_TRANSACTION,
        )
        self.assertEqual(
            tiers[resources_handlers.enable_service_settings_when_not_archived],
            T.IN_TRANSACTION,
        )
        self.assertEqual(
            tiers[
                resources_handlers.update_resource_scope_availability_on_offering_state_change
            ],
            T.ON_COMMIT,
        )


class ResourceScopeAvailabilityTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=S.ACTIVE)

    @mock.patch.object(resources_tasks.update_resource_scope_availability, "delay")
    def test_the_task_is_queued_on_commit(self, delay):
        with (
            real_on_commit(),
            self.captureOnCommitCallbacks(execute=False) as callbacks,
        ):
            self.offering.state = S.UNAVAILABLE
            self.offering.save()

        delay.assert_not_called()
        for callback in callbacks:
            callback()
        delay.assert_called_once_with(self.offering.uuid.hex, False)

    @mock.patch.object(resources_tasks.update_resource_scope_availability, "delay")
    def test_leaving_unavailable_makes_scopes_manageable_again(self, delay):
        self.offering.state = S.UNAVAILABLE
        self.offering.save()

        with self.captureOnCommitCallbacks(execute=True):
            self.offering.state = S.ACTIVE
            self.offering.save()

        delay.assert_called_with(self.offering.uuid.hex, True)

    @mock.patch.object(resources_tasks.update_resource_scope_availability, "delay")
    def test_a_rolled_back_change_queues_nothing(self, delay):
        with real_on_commit(), self.captureOnCommitCallbacks(execute=True):
            try:
                with transaction.atomic():
                    self.offering.state = S.UNAVAILABLE
                    self.offering.save()
                    raise RuntimeError("rolled back")
            except RuntimeError:
                pass

        delay.assert_not_called()

    @mock.patch.object(resources_tasks.update_resource_scope_availability, "delay")
    def test_other_state_changes_queue_nothing(self, delay):
        with self.captureOnCommitCallbacks(execute=True):
            self.offering.state = S.PAUSED
            self.offering.save()

        delay.assert_not_called()
