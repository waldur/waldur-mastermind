"""Each on-commit subscriber of an order event may receive it twice.

A command retried after a failure, or a settlement a backend reports twice,
publishes the event again, so a subscriber's work must leave the same state
the second time (#1493). Each test
publishes the event twice, runs the Celery task the subscriber schedules
synchronously, and compares what the first and the second delivery left.
"""

from unittest import mock

from rest_framework import test

from waldur_core.core import events as domain_events
from waldur_core.logging.enums import ObservableObjectType
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.policy import models as policy_models
from waldur_mastermind.policy import tasks as policy_tasks


def run_now(task):
    """Patch ``task.delay`` to run the task in place."""
    return mock.patch.object(task, "delay", side_effect=task)


class ResourceProvisionedReplayTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        offering = self.fixture.offering
        offering.type = SITE_AGENT_OFFERING
        offering.plugin_options = {
            "service_provider_can_create_offering_user": True,
            "username_generation_policy": "waldur_username",
        }
        offering.save()
        self.resource = factories.ResourceFactory(
            offering=offering, project=self.fixture.project, state=ResourceStates.OK
        )
        for _ in range(2):
            self.fixture.project.add_user(
                structure_factories.UserFactory(), ProjectRole.MEMBER
            )
        self.event = orders_events.ResourceProvisioned(
            resource=self.resource, order=None, order_type=OrderTypes.CREATE
        )

    def offering_users(self):
        return sorted(
            models.OfferingUser.objects.filter(
                offering=self.resource.offering
            ).values_list("user_id", "username", "state")
        )

    def test_offering_users_are_the_same_after_a_second_delivery(self):
        with run_now(accounts_tasks.create_or_restore_offering_users_for_project):
            domain_events.publish(self.event)
            once = self.offering_users()
            domain_events.publish(self.event)
            twice = self.offering_users()

        self.assertTrue(once)
        self.assertEqual(once, twice)


class ResourceLimitsAppliedReplayTest(test.APITestCase):
    def setUp(self):
        offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            plugin_options={"supports_downscaling": True, "supports_pausing": True},
        )
        component = factories.OfferingComponentFactory(
            offering=offering, type="node-hours", billing_type="limit"
        )
        self.resource = factories.ResourceFactory(
            offering=offering,
            state=ResourceStates.OK,
            limits={"node-hours": 2000},
            downscaled=True,
        )
        policy = policy_models.SlurmPeriodicUsagePolicy.objects.create(
            scope=offering,
            actions="request_slurm_resource_downscaling,request_slurm_resource_pausing",
            apply_to_all=True,
            grace_ratio=0.2,
            carryover_enabled=False,
            period=3,
        )
        policy_models.OfferingComponentLimit.objects.create(
            policy=policy, component=component, limit=1000
        )
        # The event keeps the resource as it was published: restricted.
        self.event = orders_events.ResourceLimitsApplied(
            resource=models.Resource.objects.get(pk=self.resource.pk), order=None
        )

    def restriction(self):
        self.resource.refresh_from_db()
        return self.resource.downscaled, self.resource.paused

    def test_restriction_is_the_same_after_a_second_delivery(self):
        with run_now(policy_tasks.evaluate_resource_against_policy) as evaluate:
            domain_events.publish(self.event)
            once = self.restriction()
            domain_events.publish(self.event)
            twice = self.restriction()

        self.assertEqual(evaluate.call_count, 2)
        self.assertEqual(once, twice)


class OrderInfoSetReplayTest(test.APITestCase):
    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    @mock.patch(
        "waldur_mastermind.marketplace.site_agent.handlers."
        "site_agent_utils.prepare_messages",
        return_value=[{"message": "order info"}],
    )
    def test_agents_get_the_same_notice_twice(self, prepare_mock, publish_mock):
        order = factories.OrderFactory(state=OrderStates.PENDING_PROVIDER)
        event = orders_events.OrderInfoSet(order=order, action="provider_info_set")
        # Creating the order and its resource told the agents of them.
        prepare_mock.reset_mock()
        publish_mock.reset_mock()

        domain_events.publish(event)
        domain_events.publish(event)

        # The message carries no data, only which order to read again, so a
        # second one makes the agent read the same order once more.
        expected = mock.call(
            order.offering,
            {"order_uuid": order.uuid.hex, "action": "provider_info_set"},
            ObservableObjectType.ORDER,
        )
        self.assertEqual(prepare_mock.call_args_list, [expected, expected])
        self.assertEqual(
            publish_mock.call_args_list,
            [mock.call([{"message": "order info"}])] * 2,
        )
