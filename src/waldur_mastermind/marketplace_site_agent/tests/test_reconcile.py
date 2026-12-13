import datetime
from unittest import mock

from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.logging import enums as logging_enums
from waldur_core.logging.tests import factories as logging_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_site_agent import tasks
from waldur_mastermind.marketplace_site_agent.tests import factories

RESOURCE = logging_enums.ObservableObjectType.RESOURCE.value
ORDER = logging_enums.ObservableObjectType.ORDER.value
PUSH = "waldur_mastermind.marketplace_site_agent.utils.push_resource_update_message"


class ReconcileTestBase(test.APITestCase):
    """A staff agent user subscribed to resources sees every site agent
    offering, whether or not an agent serves it."""

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.subscription = logging_factories.EventSubscriptionFactory(
            user=self.staff,
            observable_objects=[{"object_type": RESOURCE}, {"object_type": ORDER}],
        )

    def offering(self):
        return marketplace_factories.OfferingFactory(type=SITE_AGENT_OFFERING)

    def serve(self, offering):
        """An agent registered for the offering and seen now."""
        identity = factories.AgentIdentityFactory(offering=offering)
        factories.AgentServiceFactory(identity=identity, mode="event_process")
        return identity

    def stale_resources(self, offering, count, hours_ago):
        resources = [
            marketplace_factories.ResourceFactory(
                offering=offering, state=ResourceStates.OK
            )
            for _ in range(count)
        ]
        marketplace_models.Resource.objects.filter(
            id__in=[r.id for r in resources]
        ).update(last_sync=timezone.now() - datetime.timedelta(hours=hours_ago))
        return resources

    def run_sync(self):
        """The resources one reconcile run pushes, with the force flag of each."""
        with mock.patch(PUSH) as push:
            tasks.sync_resources()
        return {
            call.args[0].id: call.kwargs.get("force") for call in push.call_args_list
        }


class ReconcileStarvationTest(ReconcileTestBase):
    def test_resources_of_an_agentless_offering_do_not_starve_a_served_one(self):
        # More than one batch of resources that nothing will ever refresh, on
        # an offering no agent serves, all older than the served one's.
        self.stale_resources(self.offering(), 60, hours_ago=48)
        served = self.offering()
        self.serve(served)
        (resource,) = self.stale_resources(served, 1, hours_ago=3)

        pushed = set()
        for _ in range(3):
            pushed |= set(self.run_sync())

        self.assertIn(resource.id, pushed)

    def test_every_stale_resource_of_an_offering_is_reached_in_turn(self):
        # Resources whose agent never confirms a sync keep their old
        # last_sync; the reconcile must still move on to the others.
        served = self.offering()
        self.serve(served)
        resources = self.stale_resources(served, 120, hours_ago=5)

        pushed = set()
        for _ in range(3):
            pushed |= set(self.run_sync())

        self.assertEqual(pushed, {r.id for r in resources})

    def test_one_offering_cannot_take_another_offerings_turn(self):
        busy = self.offering()
        self.serve(busy)
        self.stale_resources(busy, 80, hours_ago=48)
        quiet = self.offering()
        self.serve(quiet)
        (resource,) = self.stale_resources(quiet, 1, hours_ago=3)

        self.assertIn(resource.id, self.run_sync())


class ServedOfferingsTest(ReconcileTestBase):
    def test_offering_without_agent_or_queue_is_not_reconciled(self):
        (resource,) = self.stale_resources(self.offering(), 1, hours_ago=3)

        self.assertNotIn(resource.id, self.run_sync())

    def test_offering_with_a_subscription_queue_is_reconciled(self):
        offering = self.offering()
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=self.subscription,
            offering_uuid=offering.uuid,
            object_type=RESOURCE,
        )
        (resource,) = self.stale_resources(offering, 1, hours_ago=3)

        self.assertIn(resource.id, self.run_sync())

    def test_queue_of_an_inactive_user_does_not_count(self):
        offering = self.offering()
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=self.subscription,
            offering_uuid=offering.uuid,
            object_type=RESOURCE,
        )
        self.staff.is_active = False
        self.staff.save()
        (resource,) = self.stale_resources(offering, 1, hours_ago=3)

        self.assertNotIn(resource.id, self.run_sync())

    def test_offering_whose_agent_was_last_seen_long_ago_is_not_reconciled(self):
        offering = self.offering()
        with freeze_time(timezone.now() - datetime.timedelta(days=30)):
            self.serve(offering)
        (resource,) = self.stale_resources(offering, 1, hours_ago=3)

        self.assertNotIn(resource.id, self.run_sync())

    def test_resource_synced_within_the_hour_is_not_reconciled(self):
        offering = self.offering()
        self.serve(offering)
        (resource,) = self.stale_resources(offering, 1, hours_ago=0)

        self.assertNotIn(resource.id, self.run_sync())


class ReconcileResendTest(ReconcileTestBase):
    def setUp(self):
        super().setUp()
        offering = self.offering()
        self.serve(offering)
        (self.resource,) = self.stale_resources(offering, 1, hours_ago=3)

    def test_reconcile_message_is_forced_past_content_deduplication(self):
        self.assertIs(self.run_sync()[self.resource.id], True)

    def test_request_is_recorded(self):
        self.run_sync()

        self.resource.refresh_from_db()
        self.assertIsNotNone(self.resource.last_sync_requested)

    def test_not_requested_again_within_the_back_off(self):
        self.run_sync()

        self.assertNotIn(self.resource.id, self.run_sync())

    def test_requested_again_after_the_back_off_while_still_stale(self):
        self.run_sync()

        with freeze_time(
            timezone.now() + tasks.RECONCILE_BACK_OFF + datetime.timedelta(minutes=1)
        ):
            self.assertIn(self.resource.id, self.run_sync())

    def test_unchanged_state_is_sent_again(self):
        # Without force, the second message would be suppressed as a
        # duplicate of the first for hours.
        with mock.patch("waldur_core.logging.tasks.publish_messages.delay"):
            with mock.patch(
                "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
                return_value=[{"topic": "t", "payload": "{}", "vhost": "v"}],
            ) as prepare:
                tasks.sync_resources()
                with freeze_time(
                    timezone.now()
                    + tasks.RECONCILE_BACK_OFF
                    + datetime.timedelta(minutes=1)
                ):
                    tasks.sync_resources()

        self.assertEqual(prepare.call_count, 2)


class PendingOrderRemindersTest(ReconcileTestBase):
    def pending_order(self, offering):
        project = structure_factories.ProjectFactory()
        return marketplace_factories.OrderFactory(
            project=project,
            offering=offering,
            state=OrderStates.PENDING_PROVIDER,
            created=timezone.now() - datetime.timedelta(hours=2),
        )

    def reminded(self):
        with mock.patch(
            "waldur_mastermind.marketplace.site_agent.utils.prepare_messages",
            return_value=[],
        ) as prepare:
            tasks.send_messages_about_pending_orders()
        return {call.args[0].id for call in prepare.call_args_list}

    def test_no_reminder_for_an_offering_no_agent_serves(self):
        offering = self.offering()
        self.pending_order(offering)

        self.assertNotIn(offering.id, self.reminded())

    def test_reminder_for_a_served_offering(self):
        offering = self.offering()
        self.serve(offering)
        self.pending_order(offering)

        self.assertIn(offering.id, self.reminded())
