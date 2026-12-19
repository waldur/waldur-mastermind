"""What a save of an offering announces (catalog.lifecycle)."""

import typing
from unittest import mock

from django.db import transaction
from rest_framework import test

from waldur_core.checklist.enums import ChecklistTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core import events as domain_events
from waldur_mastermind.marketplace.accounts import handlers as accounts_handlers
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.catalog import events
from waldur_mastermind.marketplace.catalog import handlers as catalog_handlers
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    OfferingStates,
)
from waldur_mastermind.marketplace.resources import handlers as resources_handlers
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.utils import real_on_commit
from waldur_mastermind.marketplace.usage import handlers as usage_handlers
from waldur_mastermind.marketplace_openstack import handlers as openstack_handlers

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


class OfferingPluginOptionsChangedTest(test.APITestCase):
    def setUp(self):
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.OfferingSaveEvent,
            self.seen.append,
            dispatch_uid="test-offering-save",
        )
        self.addCleanup(domain_events.unsubscribe, "test-offering-save")
        self.offering = factories.OfferingFactory(
            state=S.ACTIVE, plugin_options={"grace_period_days": 3}
        )
        self.seen.clear()

    def test_a_new_offering_announces_only_its_creation(self):
        offering = factories.OfferingFactory(plugin_options={"grace_period_days": 3})

        (event,) = self.seen
        self.assertIsInstance(event, events.OfferingCreated)
        self.assertIs(event.offering, offering)

    def test_a_secret_options_change_carries_the_options_it_replaced(self):
        self.offering.secret_options = {"token": "old"}
        self.offering.save()
        self.seen.clear()

        self.offering.secret_options = {"token": "new"}
        self.offering.save()

        (event,) = self.seen
        self.assertIsInstance(event, events.OfferingSecretOptionsChanged)
        self.assertEqual(event.previous_secret_options, {"token": "old"})

    def test_a_change_carries_the_options_it_replaced(self):
        self.offering.plugin_options = {"grace_period_days": 5}
        self.offering.save()

        (event,) = self.seen
        self.assertIsInstance(event, events.OfferingPluginOptionsChanged)
        self.assertEqual(event.previous_plugin_options, {"grace_period_days": 3})

    def test_a_state_change_comes_before_an_options_change(self):
        self.offering.state = S.PAUSED
        self.offering.plugin_options = {}
        self.offering.save()

        self.assertEqual(
            [type(event) for event in self.seen],
            [events.OfferingStateChanged, events.OfferingPluginOptionsChanged],
        )

    def test_the_integration_handlers_subscribe_in_their_tiers(self):
        tiers = {
            s.handler: s.tier
            for s in domain_events.subscriptions(events.OfferingPluginOptionsChanged)
        }
        T = domain_events.Tier
        self.assertEqual(
            tiers[resources_handlers.follow_grace_windows_when_offering_grace_changes],
            T.ON_COMMIT,
        )
        self.assertEqual(
            tiers[
                accounts_handlers.update_offering_user_username_after_offering_settings_change
            ],
            T.IN_TRANSACTION,
        )
        self.assertEqual(
            tiers[accounts_handlers.create_offering_users_when_allowed], T.ON_COMMIT
        )
        self.assertEqual(
            tiers[openstack_handlers.synchronize_limits_when_storage_mode_is_switched],
            T.IN_TRANSACTION,
        )

    @mock.patch.object(resources_tasks.follow_offering_grace_windows, "delay")
    def test_a_grace_change_is_followed_on_commit(self, delay):
        with (
            real_on_commit(),
            self.captureOnCommitCallbacks(execute=False) as callbacks,
        ):
            self.offering.plugin_options = {"grace_period_days": 7}
            self.offering.save()

        delay.assert_not_called()
        for callback in callbacks:
            callback()
        delay.assert_called_once_with(self.offering.pk)


class OfferingFormChangedTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            options={"order": [], "options": {}},
            resource_options={"order": [], "options": {}},
        )
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.OfferingSaveEvent,
            self.seen.append,
            dispatch_uid="test-offering-forms",
        )
        self.addCleanup(domain_events.unsubscribe, "test-offering-forms")

    def test_the_forms_carry_what_they_replaced_after_the_state(self):
        self.offering.state = S.PAUSED
        self.offering.options = {"order": ["size"], "options": {"size": {}}}
        self.offering.resource_options = {"order": ["ip"], "options": {"ip": {}}}
        self.offering.save()

        self.assertEqual(
            [type(event) for event in self.seen],
            [
                events.OfferingStateChanged,
                events.OfferingOrderFormChanged,
                events.OfferingReportFormChanged,
            ],
        )
        self.assertEqual(self.seen[1].previous_options, {"order": [], "options": {}})
        self.assertEqual(
            self.seen[2].previous_resource_options, {"order": [], "options": {}}
        )

    def test_the_log_subscribes_in_the_transaction_to_what_it_logs(self):
        subscriptions = [
            s
            for s in domain_events.subscriptions()
            if s.handler is catalog_handlers.offering_has_been_created_or_updated
        ]
        (subscription,) = subscriptions
        self.assertEqual(subscription.tier, domain_events.Tier.IN_TRANSACTION)
        self.assertEqual(
            set(typing.get_args(subscription.event_type)),
            {
                events.OfferingCreated,
                events.OfferingStateChanged,
                events.OfferingOrderFormChanged,
                events.OfferingReportFormChanged,
            },
        )


class OpenStackFollowersTest(test.APITestCase):
    def test_the_openstack_followers_subscribe_in_the_transaction(self):
        T = domain_events.Tier
        created = {
            s.handler: s.tier
            for s in domain_events.subscriptions()
            if s.handler
            in (
                openstack_handlers.sync_instance_metrics,
                openstack_handlers.update_instances_ip_external_addresses,
            )
        }
        self.assertEqual(
            created,
            {
                openstack_handlers.sync_instance_metrics: T.IN_TRANSACTION,
                openstack_handlers.update_instances_ip_external_addresses: T.IN_TRANSACTION,
            },
        )

    @mock.patch(
        "waldur_mastermind.marketplace_openstack.utils"
        ".update_external_addresses_of_offering_floating_ips"
    )
    def test_a_created_tenant_offering_with_a_mapping_updates_its_ips(self, update):
        offering = factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING,
            secret_options={
                "ipv4_external_ip_mapping": [
                    {"floating_ip": "10.0.0.1", "external_ip": "192.0.2.1"}
                ]
            },
        )

        update.assert_called_once_with(offering)


class OfferingComplianceChecklistChangedTest(test.APITestCase):
    def setUp(self):
        self.seen = []
        domain_events.subscribe_in_transaction(
            events.OfferingComplianceChecklistChanged,
            self.seen.append,
            dispatch_uid="test-offering-checklist",
        )
        self.addCleanup(domain_events.unsubscribe, "test-offering-checklist")
        self.offering = factories.OfferingFactory()
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=ChecklistTypes.OFFERING_COMPLIANCE
        )

    @mock.patch.object(
        accounts_tasks.create_checklist_completions_for_offering_users, "delay"
    )
    def test_setting_a_checklist_carries_none_before(self, delay):
        self.offering.compliance_checklist = self.checklist
        self.offering.save()

        (event,) = self.seen
        self.assertIsNone(event.previous_checklist_id)

    @mock.patch.object(
        accounts_tasks.remove_checklist_completions_for_offering_users, "delay"
    )
    @mock.patch.object(
        accounts_tasks.create_checklist_completions_for_offering_users, "delay"
    )
    def test_clearing_a_checklist_carries_its_id(self, create, remove):
        self.offering.compliance_checklist = self.checklist
        self.offering.save()

        self.offering.compliance_checklist = None
        self.offering.save()

        self.assertEqual(self.seen[-1].previous_checklist_id, self.checklist.id)
        remove.assert_called_once_with(
            offering_id=self.offering.id, checklist_id=self.checklist.id
        )

    def test_the_followers_subscribe_in_the_transaction(self):
        T = domain_events.Tier
        checklist_tiers = {
            s.handler: s.tier
            for s in domain_events.subscriptions(
                events.OfferingComplianceChecklistChanged
            )
        }
        self.assertEqual(
            checklist_tiers[
                accounts_handlers.create_checklist_completions_for_existing_users
            ],
            T.IN_TRANSACTION,
        )
        options_tiers = {
            s.handler: s.tier
            for s in domain_events.subscriptions(events.OfferingPluginOptionsChanged)
        }
        self.assertEqual(
            options_tiers[usage_handlers.evaluate_usage_limit_on_action_change],
            T.IN_TRANSACTION,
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
