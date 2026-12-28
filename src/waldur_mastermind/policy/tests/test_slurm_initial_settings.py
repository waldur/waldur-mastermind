"""Tests for periodic sync of grace-adjusted SLURM limits."""

import json
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from waldur_core.logging.tests import factories as logging_factories
from waldur_mastermind.marketplace.models import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_site_agent.tests import (
    factories as site_agent_factories,
)
from waldur_mastermind.policy.enums import SlurmLimitTypes
from waldur_mastermind.policy.models import SlurmPeriodicUsagePolicy
from waldur_mastermind.policy.tasks import sync_slurm_periodic_settings


class TestSyncSlurmPeriodicSettings(TestCase):
    """Test the periodic beat job that syncs SLURM limits for all resources."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()

        self.offering = marketplace_factories.OfferingFactory(
            project=self.fixture.offering_project,
            customer=self.fixture.offering_customer,
        )
        self.component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="nodeHours", billing_type="usage"
        )

        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        marketplace_factories.PlanComponentFactory(
            plan=self.plan,
            component=self.component,
            amount=10,
        )

        self.policy = SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=True,
            grace_ratio=0.3,
            carryover_enabled=False,
            tres_billing_enabled=False,
            limit_type="GrpTRESMins",
        )

        event_subscription = logging_factories.EventSubscriptionFactory(
            user=self.fixture.offering_owner,
            observable_objects=[{"object_type": "resource_periodic_limits"}],
        )
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=event_subscription,
            offering_uuid=self.offering.uuid,
            object_type="resource_periodic_limits",
        )

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_sends_grace_adjusted_limits(self, mock_publish):
        """Beat job sends apply_periodic_settings with grace-adjusted GrpTRESMins."""
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-grace-account",
            limits={"nodeHours": 1},
            state=ResourceStates.OK,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 1)
        mock_publish.assert_called_once()

        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "apply_periodic_settings")
        self.assertEqual(payload["backend_id"], "sync-grace-account")

        # 1 node-hour = 60 minutes, with 30% grace = 78 minutes
        self.assertEqual(
            payload["settings"]["grp_tres_mins"]["nodeHours"],
            int(60 * 1.3),
        )

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_with_none_limit_type_sends_no_tres_limit(self, mock_publish):
        """limit_type=none: the agent gets the reset flag and no TRES limit."""
        self.policy.limit_type = SlurmLimitTypes.NONE
        self.policy.save()
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-none-account",
            limits={"nodeHours": 1},
            state=ResourceStates.OK,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 1)
        payload = json.loads(mock_publish.call_args[0][0][0]["payload"])
        self.assertEqual(payload["action"], "apply_periodic_settings")
        settings = payload["settings"]
        for key in ("grp_tres_mins", "max_tres_mins", "grp_tres"):
            self.assertNotIn(key, settings)
        self.assertEqual(settings["limit_type"], "none")
        self.assertNotIn("fairshare", settings)
        self.assertIn("reset_raw_usage", settings)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_sends_settings_for_all_ok_resources(self, mock_publish):
        """Beat job sends apply_periodic_settings for every OK resource."""
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-r1",
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-r2",
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 2)
        self.assertEqual(mock_publish.call_count, 2)

        for call in mock_publish.call_args_list:
            message = call[0][0][0]
            payload = json.loads(message["payload"])
            self.assertEqual(payload["action"], "apply_periodic_settings")
            # 10 node-hours = 600 min, with 30% grace = 780 min
            self.assertEqual(
                payload["settings"]["grp_tres_mins"]["nodeHours"],
                int(600 * 1.3),
            )

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_skips_terminated_resources(self, mock_publish):
        """Beat job does not send settings for terminated resources."""
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-terminated",
            limits={"nodeHours": 10},
            state=ResourceStates.TERMINATED,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 0)
        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_skips_creating_resources(self, mock_publish):
        """Beat job does not send settings for resources still being created."""
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-creating",
            limits={"nodeHours": 10},
            state=ResourceStates.CREATING,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 0)
        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_noop_without_policies(self, mock_publish):
        """Beat job is a no-op when no SLURM policies exist."""
        self.policy.delete()

        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-no-policy",
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 0)
        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_skips_unchanged_settings(self, mock_publish):
        """Once the reset_raw_usage flag has settled to False for the
        current period, repeated runs become no-ops.

        Three runs are needed because the first run emits
        reset_raw_usage=True (first sync of the period) and the second
        emits reset_raw_usage=False (period-already-synced transition),
        so the hash changes between run 1 and run 2. From run 2 onward
        the settings are stable.
        """
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-cached",
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )

        # First run: sends settings with reset_raw_usage=True.
        result1 = sync_slurm_periodic_settings()
        self.assertEqual(result1["sent"], 1)
        self.assertEqual(result1["skipped"], 0)
        self.assertTrue(
            json.loads(mock_publish.call_args[0][0][0]["payload"])["settings"][
                "reset_raw_usage"
            ]
        )

        mock_publish.reset_mock()

        # Second run: sends again because reset_raw_usage flips to False.
        result2 = sync_slurm_periodic_settings()
        self.assertEqual(result2["sent"], 1)
        self.assertEqual(result2["skipped"], 0)
        self.assertFalse(
            json.loads(mock_publish.call_args[0][0][0]["payload"])["settings"][
                "reset_raw_usage"
            ]
        )

        mock_publish.reset_mock()

        # Third run: settings stable, hash matches → skipped.
        result3 = sync_slurm_periodic_settings()
        self.assertEqual(result3["sent"], 0)
        self.assertEqual(result3["skipped"], 1)
        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_resends_after_policy_change(self, mock_publish):
        """Settings are re-sent when policy grace_ratio changes."""
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id="sync-policy-change",
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )

        # First run
        sync_slurm_periodic_settings()
        mock_publish.reset_mock()

        # Change policy
        self.policy.grace_ratio = 0.5
        self.policy.save()

        # Second run: should re-send because settings hash changed
        result = sync_slurm_periodic_settings()
        self.assertEqual(result["sent"], 1)
        self.assertEqual(result["skipped"], 0)

        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])
        # 10 node-hours = 600 min, with 50% grace = 900 min
        self.assertEqual(
            payload["settings"]["grp_tres_mins"]["nodeHours"],
            int(600 * 1.5),
        )

    def _sync_and_count_queries(self):
        cache.clear()
        with CaptureQueriesContext(connection) as ctx:
            result = sync_slurm_periodic_settings()
        limit_period_queries = sum(
            1
            for query in ctx.captured_queries
            if '"marketplace_offeringcomponent"."limit_period"' in query["sql"]
        )
        return result, limit_period_queries

    def _add_resource(self, backend_id):
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            backend_id=backend_id,
            limits={"nodeHours": 10},
            state=ResourceStates.OK,
        )

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_sync_reads_limit_period_once_per_policy(self, mock_publish):
        """The offering's limit period is looked up once per run, not per resource."""
        marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            billing_type="limit",
            limit_period="month",
        )
        self._add_resource("sync-period-1")
        one, one_lookups = self._sync_and_count_queries()
        for index in range(2, 5):
            self._add_resource(f"sync-period-{index}")
        four, four_lookups = self._sync_and_count_queries()

        self.assertEqual(one["sent"], 1)
        self.assertEqual(four["sent"], 4)
        self.assertEqual(one_lookups, 1)
        self.assertEqual(four_lookups, 1)


class TestSyncSlurmPeriodicSettingsUnifiedQueue(TestCase):
    """The beat job serves offerings whose site agent registered the unified
    queue (``register_queue``: an EventConsumer bound to the offering) and has
    no legacy EventSubscriptionQueue."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = marketplace_factories.OfferingFactory(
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
        SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            apply_to_all=True,
            grace_ratio=0.3,
            carryover_enabled=False,
            tres_billing_enabled=False,
            limit_type="GrpTRESMins",
        )
        marketplace_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=plan,
            backend_id="unified-queue-account",
            limits={"nodeHours": 1},
            state=ResourceStates.OK,
        )

    def _consumer(self, *scopes, site_agent=True, **kwargs):
        """A consumer as register_queue leaves it: owned by the agent's
        identity and bound to the offering."""
        params = {
            "user": self.fixture.offering_owner,
            "queue_created": True,
            "rmq_username": "a" * 32,
            "object_types": ["resource_periodic_limits"],
        }
        params.update(kwargs)
        consumer = logging_factories.EventConsumerFactory.with_scopes(
            *(scopes or (self.offering,)), **params
        )
        if site_agent:
            site_agent_factories.AgentIdentityFactory(
                offering=self.offering, event_consumer=consumer
            )
        return consumer

    def _assert_sent_to(self, consumer, mock_publish, result):
        self.assertEqual(result["sent"], 1)
        mock_publish.assert_called_once()
        messages = mock_publish.call_args[0][0]
        [message] = [m for m in messages if m.get("topic") == consumer.queue_name]
        payload = json.loads(message["payload"])
        self.assertEqual(payload["action"], "apply_periodic_settings")
        self.assertEqual(payload["backend_id"], "unified-queue-account")

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_consumer_listing_periodic_limits_is_served(self, mock_publish):
        consumer = self._consumer()
        self._assert_sent_to(consumer, mock_publish, sync_slurm_periodic_settings())

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_consumer_with_all_object_types_is_served(self, mock_publish):
        consumer = self._consumer(object_types=[])
        self._assert_sent_to(consumer, mock_publish, sync_slurm_periodic_settings())

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_consumers_that_cannot_receive_are_skipped(self, mock_publish):
        other_offering = marketplace_factories.OfferingFactory(
            customer=self.fixture.offering_customer
        )
        cases: dict[str, dict[str, Any]] = {
            "queue not created": {"queue_created": False},
            "no rmq user": {"rmq_username": ""},
            "other object types": {"object_types": ["order"]},
            "other offering": {"scopes": (other_offering,)},
            # e.g. an integration or a browser tab registered through
            # /event-consumers/: it receives the event but applies nothing.
            "not a site agent": {"site_agent": False},
        }
        for name, overrides in cases.items():
            with self.subTest(name):
                overrides = dict(overrides)
                consumer = self._consumer(*overrides.pop("scopes", ()), **overrides)
                result = sync_slurm_periodic_settings()
                self.assertEqual(result, {"sent": 0, "skipped": 0, "failed": 0})
                mock_publish.assert_not_called()
                consumer.delete()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_consumer_with_inactive_owner_is_skipped(self, mock_publish):
        consumer = self._consumer()
        consumer.user.is_active = False
        consumer.user.save(update_fields=["is_active"])

        result = sync_slurm_periodic_settings()

        self.assertEqual(result["sent"], 0)
        mock_publish.assert_not_called()
