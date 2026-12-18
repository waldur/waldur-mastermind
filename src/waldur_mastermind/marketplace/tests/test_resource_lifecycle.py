"""What a save of a resource announces (resources.lifecycle)."""

from unittest import mock

from django.db import transaction
from rest_framework import test

from waldur_core.core import events as domain_events
from waldur_core.core.middleware import skip_side_effects
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import events, handlers, lifecycle
from waldur_mastermind.marketplace.tests import factories

S = ResourceStates


class ResourceLifecycleTest(test.APITestCase):
    def setUp(self):
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.ResourceLifecycleEvent,
            self.seen.append,
            dispatch_uid="test-lifecycle",
        )
        self.addCleanup(domain_events.unsubscribe, "test-lifecycle")
        self.plan = factories.PlanFactory()
        self.resource = factories.ResourceFactory(
            offering=self.plan.offering, plan=self.plan, state=S.CREATING
        )

    def save(self, resource=None, update_fields=None):
        """Save as code that is not yet a command does: post_save publishes."""
        (resource or self.resource).save(update_fields=update_fields)

    def move(self, *states, resource=None):
        resource = resource or self.resource
        for state in states:
            resource.state = state
            self.save(resource)

    def kinds(self):
        return [type(event) for event in self.seen]

    def test_a_new_resource_announces_nothing(self):
        self.assertEqual(self.seen, [])

    def test_reaching_ok_after_creation_activates_it(self):
        self.move(S.OK)

        (event,) = self.seen
        self.assertIsInstance(event, events.ResourceActivated)
        self.assertEqual(event.previous_state, S.CREATING)
        self.assertIs(event.resource, self.resource)

    def test_recovering_before_going_into_service_activates_it(self):
        self.move(S.ERRED, S.OK)

        self.assertEqual(self.kinds(), [events.ResourceActivated])

    def test_recovering_while_in_service_does_not(self):
        self.move(S.OK, S.ERRED, S.OK, S.UPDATING, S.OK)

        self.assertEqual(self.kinds(), [events.ResourceActivated])

    def test_ending_announces_the_time_it_ended(self):
        self.move(S.OK, S.TERMINATED)

        terminated = self.seen[-1]
        self.assertIsInstance(terminated, events.ResourceTerminated)
        self.assertEqual(terminated.previous_state, S.OK)
        self.assertEqual(terminated.at, self.resource.terminated_at)

    def test_a_plan_change_carries_the_plan_it_left(self):
        self.move(S.OK)
        old_plan_id = self.plan.id
        self.resource.plan = factories.PlanFactory(offering=self.plan.offering)
        self.save()

        changed = self.seen[-1]
        self.assertIsInstance(changed, events.ResourcePlanChanged)
        self.assertEqual(changed.old_plan_id, old_plan_id)

    def test_a_limits_change_carries_the_limits_it_replaced(self):
        replaced = dict(self.resource.limits)
        self.resource.limits = {"cpu": 4}
        self.save()

        (changed,) = self.seen
        self.assertIsInstance(changed, events.ResourceLimitsChanged)
        self.assertEqual(changed.old_limits, replaced)

    def test_a_resource_without_a_plan_is_activated_from_creation_only(self):
        resource = factories.ResourceFactory(plan=None, state=S.CREATING)

        self.move(S.ERRED, S.OK, resource=resource)
        self.assertEqual(self.kinds(), [])

        other = factories.ResourceFactory(plan=None, state=S.CREATING)
        self.move(S.OK, resource=other)
        self.assertEqual(self.kinds(), [events.ResourceActivated])

    def test_nothing_is_announced_while_side_effects_are_skipped(self):
        with skip_side_effects():
            self.move(S.OK, S.TERMINATED)

        self.assertEqual(self.seen, [])

    def test_activation_opens_one_plan_period(self):
        # A plan switch while the resource is created opens one already.
        self.resource.plan = factories.PlanFactory(offering=self.plan.offering)
        self.save()

        self.move(S.OK)

        self.assertEqual(
            models.ResourcePlanPeriod.objects.filter(
                resource=self.resource, end=None
            ).count(),
            1,
        )

    def test_a_field_the_save_does_not_write_has_not_changed(self):
        self.resource.limits = {"cpu": 4}
        self.resource.state = S.OK
        self.save(update_fields=["state"])

        self.assertEqual(self.kinds(), [events.ResourceActivated])

    def test_plan_periods_follow_the_events_in_their_transaction(self):
        # Nothing at startup notices a missing subscription: a plan period
        # kept on commit could not undo the save it follows.
        self.assertIn(
            (
                handlers.maintain_resource_plan_periods,
                domain_events.Tier.IN_TRANSACTION,
            ),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(events.ResourceLifecycleEvent)
            ],
        )

    def test_receivers_see_what_the_save_changed(self):
        seen_by_receiver = []

        def read_tracker(event):
            seen_by_receiver.append(event.resource.tracker.has_changed("state"))

        domain_events.subscribe_in_transaction(
            events.ResourceLifecycleEvent, read_tracker, dispatch_uid="test-tracker"
        )
        self.addCleanup(domain_events.unsubscribe, "test-tracker")

        self.move(S.OK)

        self.assertEqual(seen_by_receiver, [True])


class ResourceRenamedTest(test.APITestCase):
    def setUp(self):
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.ResourceSaveEvent, self.seen.append, dispatch_uid="test-renamed"
        )
        self.addCleanup(domain_events.unsubscribe, "test-renamed")
        self.resource = factories.ResourceFactory(name="old", state=S.OK)

    def test_a_rename_carries_the_name_it_replaced(self):
        self.resource.name = "new"
        self.resource.save()

        (renamed,) = self.seen
        self.assertIsInstance(renamed, events.ResourceRenamed)
        self.assertEqual(renamed.old_name, "old")
        self.assertIs(renamed.resource, self.resource)

    def test_a_rename_is_not_a_lifecycle_event(self):
        lifecycle = []
        domain_events.subscribe_in_transaction(
            events.ResourceLifecycleEvent,
            lifecycle.append,
            dispatch_uid="test-renamed-lifecycle",
        )
        self.addCleanup(domain_events.unsubscribe, "test-renamed-lifecycle")

        self.resource.name = "new"
        self.resource.save()

        self.assertEqual(lifecycle, [])

    def test_a_save_that_does_not_write_the_name_does_not_rename(self):
        self.resource.name = "new"
        self.resource.limits = {"cpu": 4}
        self.resource.save(update_fields=["limits"])

        self.assertEqual(
            [type(event) for event in self.seen], [events.ResourceLimitsChanged]
        )

    def test_a_rename_opens_a_transaction(self):
        self.resource.name = "new"
        self.assertTrue(lifecycle.may_announce(self.resource, None))
        self.assertFalse(lifecycle.may_announce(self.resource, ["description"]))


class SaveAndPublishLifecycleTest(ResourceLifecycleTest):
    """The same moments, published by the command that saves the resource."""

    def save(self, resource=None, update_fields=None):
        lifecycle.save_and_publish(
            resource or self.resource, update_fields=update_fields
        )

    def test_each_moment_is_published_once(self):
        self.move(S.OK, S.TERMINATED)

        self.assertEqual(
            self.kinds(), [events.ResourceActivated, events.ResourceTerminated]
        )

    def test_it_returns_what_it_published(self):
        self.resource.state = S.OK

        found = lifecycle.save_and_publish(self.resource)

        self.assertEqual(found, self.seen)

    def test_ending_through_a_write_of_the_state_alone(self):
        self.move(S.OK)
        self.resource.state = S.TERMINATED

        self.save(update_fields=["state"])

        self.assertIsInstance(self.seen[-1], events.ResourceTerminated)
        self.resource.refresh_from_db()
        self.assertEqual(self.seen[-1].at, self.resource.terminated_at)

    def test_a_plan_written_by_name_is_announced(self):
        old_plan_id = self.plan.id
        self.resource.plan = factories.PlanFactory(offering=self.plan.offering)

        self.save(update_fields=["plan"])

        (changed,) = self.seen
        self.assertIsInstance(changed, events.ResourcePlanChanged)
        self.assertEqual(changed.old_plan_id, old_plan_id)

    def test_a_subscriber_that_raises_undoes_the_save(self):
        def refuse(event):
            raise RuntimeError("cannot bill")

        domain_events.subscribe_in_transaction(
            events.ResourceLifecycleEvent, refuse, dispatch_uid="test-refuse"
        )
        self.addCleanup(domain_events.unsubscribe, "test-refuse")
        self.resource.state = S.OK

        with self.assertRaises(RuntimeError), transaction.atomic():
            self.save(update_fields=["state"])

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, S.CREATING)

    def test_a_field_left_unwritten_stays_changed(self):
        self.resource.limits = {"cpu": 4}
        self.resource.state = S.OK

        self.save(update_fields=["state"])

        self.assertFalse(self.resource.tracker.has_changed("state"))
        self.assertTrue(self.resource.tracker.has_changed("limits"))

    def test_a_rename_is_published_once(self):
        self.move(S.OK)
        renamed = []
        domain_events.subscribe_in_transaction(
            events.ResourceRenamed, renamed.append, dispatch_uid="test-renamed-once"
        )
        self.addCleanup(domain_events.unsubscribe, "test-renamed-once")
        self.resource.name = "renamed"

        found = lifecycle.save_and_publish(self.resource, update_fields=["name"])

        self.assertEqual(renamed, found)
        self.assertEqual(len(renamed), 1)

    def test_a_save_that_announces_nothing_opens_no_transaction(self):
        self.resource.error_message = "boom"

        with mock.patch.object(lifecycle, "transaction") as lifecycle_transaction:
            found = lifecycle.save_and_publish(
                self.resource, update_fields=["error_message"]
            )

        self.assertEqual(found, [])
        lifecycle_transaction.atomic.assert_not_called()
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.error_message, "boom")
