"""Periodic settings are sent only when a site agent listens on the offering.

Both senders, the periodic beat sync and the usage-triggered evaluation, go
through ``_send_settings_to_site_agent``. Consumers other than the agent also
receive ``resource_periodic_limits`` (global ones, anything bound to the
offering), so a send that reached only them would still record production
commands and mark the period synced, which suppresses the agent's RawUsage
reset on its first real sync.
"""

import json
from unittest import mock

from django.core.cache import cache
from django.test import TestCase

from waldur_core.logging.tests import factories as logging_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.models import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_site_agent.tests import (
    factories as site_agent_factories,
)
from waldur_mastermind.policy.models import (
    SlurmCommandHistory,
    SlurmPeriodicUsagePolicy,
)

PUBLISH = "waldur_core.logging.tasks.publish_messages.delay"


class TestSettingsSendRequiresSiteAgent(TestCase):
    def setUp(self):
        cache.clear()
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = marketplace_factories.OfferingFactory(
            type="Marketplace.SiteAgent",
            project=self.fixture.offering_project,
            customer=self.fixture.offering_customer,
        )
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="nodeHours", billing_type="usage"
        )
        plan = marketplace_factories.PlanFactory(offering=self.offering)
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, amount=10
        )
        self.policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=True,
            grace_ratio=0.2,
            carryover_enabled=False,
            tres_billing_enabled=False,
            limit_type="GrpTRESMins",
        )
        self.resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=plan,
            backend_id="send-gate-account",
            limits={"nodeHours": 1},
            state=ResourceStates.OK,
        )

    def tearDown(self):
        cache.clear()

    def _consumer(self, *scopes, user=None, **kwargs):
        params = {
            "user": user or self.fixture.offering_owner,
            "queue_created": True,
            "rmq_username": "a" * 32,
            "object_types": [],
        }
        params.update(kwargs)
        return logging_factories.EventConsumerFactory.with_scopes(*scopes, **params)

    @staticmethod
    def _periodic_limits_messages(publish):
        """Published resource_periodic_limits messages. Setting up consumers,
        agents and subscriptions publishes other types, which do not matter."""
        return [
            message
            for call in publish.call_args_list
            for message in call.args[0]
            if json.loads(message["payload"]).get("object_type")
            == "resource_periodic_limits"
        ]

    def _assert_nothing_recorded(self, publish):
        publish.reset_mock()
        self.assertFalse(self.policy.apply_policy_actions(self.resource))
        self.assertEqual(self._periodic_limits_messages(publish), [])
        self.assertFalse(
            SlurmCommandHistory.objects.filter(resource=self.resource).exists()
        )
        self.assertIsNone(self.policy._get_last_synced_period(self.resource))

    @mock.patch(PUBLISH)
    def test_global_consumer_alone_does_not_count(self, publish):
        # A staff-owned global consumer (an IdM sync, say) receives every
        # marketplace object type, resource_periodic_limits included.
        self._consumer(user=structure_factories.UserFactory(is_staff=True))
        self._assert_nothing_recorded(publish)

    @mock.patch(PUBLISH)
    def test_offering_bound_consumer_that_is_not_an_agent_does_not_count(self, publish):
        self._consumer(self.offering)
        self._assert_nothing_recorded(publish)

    def _global_consumer(self):
        # Receives every marketplace type, so `messages` is never empty and the
        # check after building them is what has to hold.
        return self._consumer(user=structure_factories.UserFactory(is_staff=True))

    @mock.patch(PUBLISH)
    def test_agent_dropped_at_delivery_does_not_count(self, publish):
        """The agent is registered, but its owner holds no role on the offering
        any more, so delivery drops it; only the global consumer gets a message."""
        self._global_consumer()
        agent_consumer = self._consumer(
            self.offering, user=structure_factories.UserFactory()
        )
        site_agent_factories.AgentIdentityFactory(
            offering=self.offering, event_consumer=agent_consumer
        )
        self._assert_nothing_recorded(publish)

    @mock.patch(PUBLISH)
    def test_agent_of_another_offering_does_not_count(self, publish):
        self._global_consumer()
        consumer = self._consumer(self.offering)
        site_agent_factories.AgentIdentityFactory(
            offering=marketplace_factories.OfferingFactory(
                type="Marketplace.SiteAgent"
            ),
            event_consumer=consumer,
        )
        self._assert_nothing_recorded(publish)

    @mock.patch(PUBLISH)
    def test_stale_legacy_queue_does_not_count(self, publish):
        """A legacy queue row whose subscriber has no access to the offering:
        delivery builds no legacy message for it."""
        self._global_consumer()
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=logging_factories.EventSubscriptionFactory(
                user=structure_factories.UserFactory(),
                observable_objects=[{"object_type": "resource_periodic_limits"}],
            ),
            offering_uuid=self.offering.uuid,
            object_type="resource_periodic_limits",
        )
        self._assert_nothing_recorded(publish)

    @mock.patch(PUBLISH)
    def test_legacy_agent_queue_receives_and_records(self, publish):
        self._global_consumer()
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=logging_factories.EventSubscriptionFactory(
                user=self.fixture.offering_owner,
                observable_objects=[{"object_type": "resource_periodic_limits"}],
            ),
            offering_uuid=self.offering.uuid,
            object_type="resource_periodic_limits",
        )

        self.assertTrue(self.policy.apply_policy_actions(self.resource))

        topics = [message.get("topic") for message in publish.call_args[0][0]]
        self.assertTrue(any(t and t.startswith("subscription/") for t in topics))
        self.assertTrue(
            SlurmCommandHistory.objects.filter(resource=self.resource).exists()
        )

    @mock.patch(PUBLISH)
    def test_site_agent_consumer_receives_and_records(self, publish):
        consumer = self._consumer(self.offering)
        site_agent_factories.AgentIdentityFactory(
            offering=self.offering, event_consumer=consumer
        )

        self.assertTrue(self.policy.apply_policy_actions(self.resource))

        publish.assert_called_once()
        topics = [message.get("topic") for message in publish.call_args[0][0]]
        self.assertIn(consumer.queue_name, topics)
        self.assertTrue(
            SlurmCommandHistory.objects.filter(resource=self.resource).exists()
        )
        self.assertEqual(
            self.policy._get_last_synced_period(self.resource),
            self.policy._get_current_period(),
        )
