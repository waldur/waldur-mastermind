from unittest.mock import patch

from django.db.models import signals
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core import events as domain_events
from waldur_mastermind.common.utils import parse_datetime
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.accounts import handlers as accounts_handlers
from waldur_mastermind.marketplace.api_keys.models import ResourceApiKey
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.policy import models as policy_models
from waldur_openstack.tests.factories import InstanceFactory


@freeze_time("2018-11-01")
class CallbacksTest(test.APITestCase):
    def test_when_resource_is_created_new_period_is_opened(self):
        # Arrange
        start = parse_datetime("2018-11-01")
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
        )

        # Act
        orders_services.complete_order(
            order_or_resource=order.resource, order_type=OrderTypes.CREATE
        )

        # Assert
        self.assertTrue(
            models.ResourcePlanPeriod.objects.filter(
                resource=order.resource, plan=order.resource.plan, start=start, end=None
            ).exists()
        )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

    def test_when_plan_is_changed_old_period_is_closed_new_is_opened(self):
        # Arrange
        old_start = parse_datetime("2018-10-01")
        new_start = parse_datetime("2018-11-01")

        old_plan = factories.PlanFactory()
        new_plan = factories.PlanFactory()

        resource = factories.ResourceFactory(plan=old_plan)
        old_period = models.ResourcePlanPeriod.objects.create(
            resource=resource, plan=old_plan, start=old_start, end=None
        )
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.UPDATE,
            resource=resource,
            plan=new_plan,
        )

        # Act
        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.UPDATE
        )

        # Assert
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

        old_period.refresh_from_db()
        self.assertEqual(old_period.end, new_start)

        self.assertTrue(
            models.ResourcePlanPeriod.objects.filter(
                resource=resource, plan=new_plan, start=new_start, end=None
            ).exists()
        )

    def test_when_resource_is_terminated_old_period_is_closed(self):
        # Arrange
        start = parse_datetime("2018-10-01")
        end = parse_datetime("2018-11-01")

        plan = factories.PlanFactory()
        resource = factories.ResourceFactory(plan=plan)

        period = models.ResourcePlanPeriod.objects.create(
            resource=resource, plan=plan, start=start, end=None
        )
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.TERMINATE,
            resource=resource,
            plan=plan,
        )

        # Act
        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.TERMINATE
        )

        # Assert
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

        period.refresh_from_db()
        self.assertEqual(period.end, end)

    def test_terminate_deletes_api_key_rows(self):
        # The Resource row survives termination (state=Terminated), so the
        # ResourceApiKey FK cascade never fires. The callback must delete the key
        # rows so no orphan OK key stays revealable after the gateway secret is gone.
        resource = factories.ResourceFactory()
        factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.TERMINATE,
            resource=resource,
        )
        models.ResourceApiKey.objects.create(
            resource=resource, client_id="cid-1", state=models.ResourceApiKey.States.OK
        )
        models.ResourceApiKey.objects.create(
            resource=resource, client_id="cid-2", state=models.ResourceApiKey.States.OK
        )

        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.TERMINATE
        )

        self.assertEqual(ResourceApiKey.objects.filter(resource=resource).count(), 0)

    def test_when_resource_is_terminated_directly_old_period_is_closed(self):
        # Arrange
        start = parse_datetime("2018-10-01")
        end = parse_datetime("2018-11-01")

        plan = factories.PlanFactory()
        resource = factories.ResourceFactory(plan=plan, state=ResourceStates.ERRED)

        period = models.ResourcePlanPeriod.objects.create(
            resource=resource, plan=plan, start=start, end=None
        )

        # Act
        resource.state = ResourceStates.TERMINATED
        resource.save()

        # Assert
        period.refresh_from_db()
        self.assertEqual(period.end, end)

    def test_error_message_is_propagated(self):
        # Arrange
        error_message = "Provision failed."
        error_traceback = "Invalid credentials."

        resource = factories.ResourceFactory(
            scope=InstanceFactory(
                error_message="Provision failed.",
                error_traceback="Invalid credentials.",
            )
        )

        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.CREATE,
            resource=resource,
        )

        # Act
        orders_services.fail_order(
            order_or_resource=resource, order_type=OrderTypes.CREATE
        )

        # Assert
        order.refresh_from_db()
        self.assertEqual(order.error_message, error_message)
        self.assertEqual(order.error_traceback, error_traceback)


@freeze_time("2018-11-01")
class RestoreCallbacksTest(test.APITestCase):
    def test_restore_succeeded_transitions_order_to_done(self):
        resource = factories.ResourceFactory(state=ResourceStates.CREATING)
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.RESTORE,
            resource=resource,
        )

        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.RESTORE
        )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

    def test_restore_succeeded_sets_resource_ok(self):
        resource = factories.ResourceFactory(state=ResourceStates.CREATING)
        factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.RESTORE,
            resource=resource,
        )

        orders_services.complete_order(
            order_or_resource=resource, order_type=OrderTypes.RESTORE
        )

        resource.refresh_from_db()
        self.assertEqual(resource.state, ResourceStates.OK)

    def test_restore_failed_sets_resource_erred(self):
        resource = factories.ResourceFactory(state=ResourceStates.CREATING)
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.RESTORE,
            resource=resource,
        )

        orders_services.fail_order(
            order_or_resource=resource, order_type=OrderTypes.RESTORE
        )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.ERRED)

        resource.refresh_from_db()
        self.assertEqual(resource.state, ResourceStates.ERRED)

    def test_restore_canceled_sets_resource_terminated(self):
        resource = factories.ResourceFactory(state=ResourceStates.CREATING)
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.RESTORE,
            resource=resource,
        )

        orders_services.cancel_executing_order(
            order_or_resource=resource, order_type=OrderTypes.RESTORE
        )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)

        resource.refresh_from_db()
        self.assertEqual(resource.state, ResourceStates.TERMINATED)

    def test_sync_order_state_dispatches_restore_done(self):
        resource = factories.ResourceFactory(state=ResourceStates.CREATING)
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=OrderTypes.RESTORE,
            resource=resource,
        )

        orders_services.sync_order_state(order, OrderStates.DONE)

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

        resource.refresh_from_db()
        self.assertEqual(resource.state, ResourceStates.OK)


class LimitUpdateTriggersPolicyReevaluationTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            type="Marketplace.SiteAgent",
            plugin_options={"supports_downscaling": True, "supports_pausing": True},
        )
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="node-hours",
            name="Node hours",
            billing_type="limit",
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            state=ResourceStates.UPDATING,
            limits={"node-hours": 1000},
            downscaled=True,
        )
        self.policy = policy_models.SlurmPeriodicUsagePolicy.objects.create(
            scope=self.offering,
            actions="request_slurm_resource_downscaling,request_slurm_resource_pausing",
            apply_to_all=True,
            grace_ratio=0.2,
            carryover_enabled=False,
            period=3,
        )
        policy_models.OfferingComponentLimit.objects.create(
            policy=self.policy,
            component=self.component,
            limit=1000,
        )

    def _create_update_order(self, **kwargs):
        defaults = dict(
            state=OrderStates.EXECUTING,
            type=OrderTypes.UPDATE,
            resource=self.resource,
            offering=self.offering,
            project=self.resource.project,
        )
        defaults.update(kwargs)
        return factories.OrderFactory(**defaults)

    @patch("waldur_mastermind.policy.tasks.evaluate_resource_against_policy.delay")
    def test_limit_increase_on_downscaled_resource_triggers_reevaluation(
        self, mock_delay
    ):
        order = self._create_update_order(limits={"node-hours": 2000})

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=order.resource, order_type=OrderTypes.UPDATE
            )

        mock_delay.assert_called_once_with(
            str(self.resource.uuid), str(self.policy.uuid)
        )

    @patch("waldur_mastermind.policy.tasks.evaluate_resource_against_policy.delay")
    def test_limit_increase_on_paused_resource_triggers_reevaluation(self, mock_delay):
        self.resource.downscaled = False
        self.resource.paused = True
        self.resource.save()

        order = self._create_update_order(limits={"node-hours": 2000})

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=order.resource, order_type=OrderTypes.UPDATE
            )

        mock_delay.assert_called_once_with(
            str(self.resource.uuid), str(self.policy.uuid)
        )

    @patch("waldur_mastermind.policy.tasks.evaluate_resource_against_policy.delay")
    def test_limit_increase_on_normal_resource_does_not_trigger_reevaluation(
        self, mock_delay
    ):
        self.resource.downscaled = False
        self.resource.paused = False
        self.resource.save()

        order = self._create_update_order(limits={"node-hours": 2000})

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=order.resource, order_type=OrderTypes.UPDATE
            )

        mock_delay.assert_not_called()

    @patch("waldur_mastermind.policy.tasks.evaluate_resource_against_policy.delay")
    def test_plan_change_without_limit_change_does_not_trigger_reevaluation(
        self, mock_delay
    ):
        new_plan = factories.PlanFactory()
        order = self._create_update_order(plan=new_plan)

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=order.resource, order_type=OrderTypes.UPDATE
            )

        mock_delay.assert_not_called()

    @patch("waldur_mastermind.policy.tasks.evaluate_resource_against_policy.delay")
    def test_limit_change_with_non_limit_component_key_does_not_raise(self, mock_delay):
        # The resource may carry limits for keys that are not limit components
        # (e.g. usage-based components); building the email context must not crash.
        self.resource.limits = {"node-hours": 1000, "max_tokens": 1000000000}
        self.resource.save()

        order = self._create_update_order(
            limits={"node-hours": 2000, "max_tokens": 1000000000}
        )

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=order.resource, order_type=OrderTypes.UPDATE
            )

        order.resource.refresh_from_db()
        self.assertEqual(
            order.resource.limits, {"node-hours": 2000, "max_tokens": 1000000000}
        )


class ResourceProvisionedTest(test.APITestCase):
    def settle(self, order_type, offering=None):
        resource = factories.ResourceFactory(
            state=ResourceStates.CREATING,
            **({"offering": offering} if offering else {}),
        )
        order = factories.OrderFactory(
            state=OrderStates.EXECUTING,
            type=order_type,
            resource=resource,
            offering=resource.offering,
            project=resource.project,
        )
        with domain_events.captured() as published:
            orders_services.complete_order(
                order_or_resource=resource, order_type=order_type
            )
        return (
            resource,
            order,
            [
                event
                for event in published
                if isinstance(event, orders_events.ResourceProvisioned)
            ],
        )

    def test_create_and_restore_orders_publish_it(self):
        for order_type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            with self.subTest(order_type=order_type):
                resource, order, provisioned = self.settle(order_type)
                self.assertEqual(len(provisioned), 1)
                self.assertEqual(provisioned[0].resource.pk, resource.pk)
                self.assertEqual(provisioned[0].order.pk, order.pk)
                self.assertEqual(provisioned[0].order_type, order_type)

    @patch(
        "waldur_mastermind.marketplace.accounts.tasks."
        "create_or_restore_offering_users_for_project.delay"
    )
    def test_provisioned_resource_gets_its_offering_users(self, mock_delay):
        # The order's own post_save handler schedules the same task when the
        # order changes state; leave only the event's subscriber to count.
        dispatch_uid = (
            "waldur_mastermind.marketplace."
            "create_offering_users_when_order_becomes_pending_provider"
        )
        signals.post_save.disconnect(sender=models.Order, dispatch_uid=dispatch_uid)
        self.addCleanup(
            signals.post_save.connect,
            accounts_handlers.create_offering_users_if_order_is_valid,
            sender=models.Order,
            dispatch_uid=dispatch_uid,
        )
        offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            plugin_options={"service_provider_can_create_offering_user": True},
        )

        resource, _, _ = self.settle(OrderTypes.CREATE, offering=offering)

        mock_delay.assert_called_once_with(resource.project.uuid.hex)
