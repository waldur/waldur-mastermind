"""Direct service-level and architectural tests for #1490:
order lifecycle commands and unified completion coordinator in orders.services."""

import ast
import datetime
import re
import threading
import time
from decimal import Decimal
from pathlib import Path
from unittest import mock

from dateutil.relativedelta import relativedelta
from django.db import connection, transaction
from django.test import SimpleTestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import serializers
from rest_framework import test as rf_test

from waldur_core.core import events as domain_events
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models, plugins
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    SITE_AGENT_OFFERING,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.services import OrderActor
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.tests import factories

ROOT = Path(__file__).resolve().parents[4]
SRC = ROOT / "src"
MP = "waldur_mastermind.marketplace"

ORDER_FSM_METHODS = {
    "complete",
    "cancel",
    "reject",
    "fail",
    "set_state_executing",
    "set_state_erred",
    "review_by_consumer",
    "review_by_provider",
}


SERVICES = "src/waldur_mastermind/marketplace/orders/services/"


class OrderTransitionOwnershipAstTest(SimpleTestCase):
    """Static guard: orders/services/ is the sole owner of Order transitions,
    and orders/views.py has zero transaction.atomic blocks."""

    def test_orders_views_contains_zero_transaction_atomic_blocks(self):
        views_path = SRC / "waldur_mastermind" / "marketplace" / "orders" / "views.py"
        tree = ast.parse(views_path.read_text())
        atomic_sites = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Attribute) and node.attr == "atomic"
        ]
        self.assertEqual(atomic_sites, [])

    def test_order_transitions_live_only_in_orders_services(self):
        # Every Order FSM call and order.state assignment across production code
        # must go through orders/services/.
        allowed = {
            "src/waldur_mastermind/marketplace/orders/models.py",
            "src/waldur_mastermind/marketplace/orders/order_checks.py",
        }
        offenders: list[str] = []
        for path in sorted((SRC / "waldur_mastermind").rglob("*.py")):
            parts = path.relative_to(SRC).parts
            if "tests" in parts or "migrations" in parts:
                continue
            rel = str(path.relative_to(ROOT))
            if rel in allowed or rel.startswith(SERVICES):
                continue
            tree = ast.parse(path.read_text())
            for node in ast.walk(tree):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ORDER_FSM_METHODS
                    and isinstance(node.func.value, ast.Name)
                    and (
                        node.func.value.id == "order"
                        or node.func.value.id.endswith("_order")
                    )
                ):
                    offenders.append(
                        f"{rel}:{node.lineno} {node.func.value.id}.{node.func.attr}()"
                    )
                elif (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ORDER_FSM_METHODS
                    and isinstance(node.func.value, ast.Attribute)
                    and node.func.value.attr == "order"
                ):
                    offenders.append(
                        f"{rel}:{node.lineno} self.order.{node.func.attr}()"
                    )
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if (
                            isinstance(target, ast.Attribute)
                            and target.attr == "state"
                            and isinstance(target.value, ast.Name)
                            and (
                                target.value.id == "order"
                                or target.value.id.endswith("_order")
                            )
                        ):
                            offenders.append(
                                f"{rel}:{node.lineno} {target.value.id}.state = ..."
                            )
        self.assertEqual(offenders, [])


class OrderLifecycleReviewCommandsTest(rf_test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.customer,
            plugin_options={"enable_provider_consumer_messaging": True},
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        self.resource = factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.CREATING,
        )

    def make_order(self, state=OrderStates.PENDING_CONSUMER, **kwargs):
        return factories.OrderFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            resource=self.resource,
            state=state,
            created_by=self.fixture.admin,
            **kwargs,
        )

    def test_approve_by_consumer_routes_to_pending_provider_and_stamps_reviewer(self):
        order = self.make_order(state=OrderStates.PENDING_CONSUMER)

        outcome = orders_services.approve_by_consumer(
            order=order, reviewer=self.fixture.owner
        )

        order.refresh_from_db()
        self.assertEqual(outcome, "pending_provider")
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
        self.assertEqual(order.consumer_reviewed_by, self.fixture.owner)
        self.assertIsNotNone(order.consumer_reviewed_at)

    def test_approve_by_consumer_refuses_missing_purchase_order(self):
        self.offering.plugin_options["require_purchase_order_upload"] = True
        self.offering.save()
        order = self.make_order(state=OrderStates.PENDING_CONSUMER)

        with self.assertRaises(serializers.ValidationError):
            orders_services.approve_by_consumer(
                order=order, reviewer=self.fixture.owner
            )

    def test_approve_by_project_advances_pending_project_order(self):
        order = self.make_order(state=OrderStates.PENDING_PROJECT)

        outcome = orders_services.approve_by_project(
            order=order, reviewer=self.fixture.staff
        )

        order.refresh_from_db()
        self.assertEqual(outcome, "pending_provider")
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

    def test_approve_by_provider_validates_unique_attributes_and_moves_to_executing(
        self,
    ):
        self.offering.options = {
            "order": ["cluster_key"],
            "options": {
                "cluster_key": {"type": "string", "label": "Key", "unique": True}
            },
        }
        self.offering.resource_options = {
            "order": ["cluster_key"],
            "options": {
                "cluster_key": {"type": "string", "label": "Key", "unique": True}
            },
        }
        self.offering.save()
        order = self.make_order(
            state=OrderStates.PENDING_PROVIDER, attributes={"cluster_key": "initial"}
        )

        with mock.patch(
            "waldur_mastermind.marketplace.orders.tasks.process_order_on_commit"
        ) as mock_process:
            outcome = orders_services.approve_by_provider(
                order=order,
                reviewer=self.fixture.owner,
                provider_attributes={"cluster_key": "assigned-by-provider"},
            )

        order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(outcome, "executing")
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(order.provider_reviewed_by, self.fixture.owner)
        self.assertEqual(order.attributes["cluster_key"], "assigned-by-provider")
        self.assertEqual(self.resource.options["cluster_key"], "assigned-by-provider")
        mock_process.assert_called_once_with(order, self.fixture.owner)

    def test_concurrent_provider_review_and_stale_edit_are_refused_under_lock(self):
        order = self.make_order(state=OrderStates.PENDING_PROVIDER)
        stale_copy = models.Order.objects.get(pk=order.pk)

        orders_services.approve_by_provider(order=order, reviewer=self.fixture.owner)

        # A second provider review racing on the stale instance gets 409 Conflict.
        with self.assertRaises(IncorrectStateException):
            orders_services.reject_by_provider(
                order=stale_copy, reviewer=self.fixture.owner, comment="too late"
            )

        # A concurrent pending-order edit racing on the stale snapshot is refused.
        with self.assertRaises(serializers.ValidationError):
            orders_services.update_pending_order(
                order=stale_copy,
                actor=OrderActor.system(self.fixture.owner),
                edit=orders_services.CheckedOrderEdit(
                    changes={"attributes": {"name": "overwritten"}}, secrets=None
                ),
            )

    def test_reject_cancel_retry_and_info_commands(self):
        # 1. Consumer rejection
        c_order = self.make_order(state=OrderStates.PENDING_CONSUMER)
        orders_services.reject_by_consumer(
            order=c_order,
            reviewer=self.fixture.owner,
            comment="Budget exceeded",
            error_message="Not approved",
        )
        c_order.refresh_from_db()
        self.assertEqual(c_order.state, OrderStates.REJECTED)
        self.assertEqual(c_order.consumer_rejection_comment, "Budget exceeded")
        self.assertEqual(c_order.error_message, "Not approved")
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)

        # 2. Provider info & consumer info
        p_order = self.make_order(state=OrderStates.PENDING_PROVIDER)
        orders_services.set_order_provider_info(
            order=p_order,
            provider_message="Please confirm quota",
            provider_message_url="https://provider.example.com/q",
        )
        orders_services.set_order_consumer_info(
            order=p_order,
            consumer_message="Confirmed",
        )
        p_order.refresh_from_db()
        self.assertEqual(p_order.provider_message, "Please confirm quota")
        self.assertEqual(p_order.consumer_message, "Confirmed")
        self.assertIsNotNone(p_order.provider_message_updated_at)
        self.assertIsNotNone(p_order.consumer_message_updated_at)

        # 3. Cancel
        orders_services.cancel_order(
            order=p_order,
            actor=self.fixture.owner,
            termination_comment="No longer needed",
        )
        p_order.refresh_from_db()
        self.assertEqual(p_order.state, OrderStates.CANCELED)
        self.assertEqual(p_order.termination_comment, "No longer needed")

        # 4. Retry erred order
        self.resource.state = ResourceStates.ERRED
        self.resource.error_message = "boom"
        self.resource.save()
        e_order = self.make_order(
            state=OrderStates.ERRED,
            type=OrderTypes.CREATE,
            error_message="boom",
            completed_at=timezone.now(),
        )
        with mock.patch(
            "waldur_mastermind.marketplace.orders.tasks.process_order_on_commit"
        ) as mock_process:
            orders_services.retry_order(order=e_order, actor=self.fixture.staff)

        e_order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(e_order.state, OrderStates.EXECUTING)
        self.assertEqual(e_order.error_message, "")
        self.assertIsNone(e_order.completed_at)
        self.assertEqual(self.resource.state, ResourceStates.CREATING)
        self.assertEqual(self.resource.error_message, "")
        mock_process.assert_called_once_with(e_order, self.fixture.staff)


@freeze_time("2026-06-01")
class UnifiedOrderSettlementParityTest(rf_test.APITestCase):
    """Sync processor execution and async complete_order settlement must leave
    identical Order, Resource, ResourcePlanPeriod, audit Event and signal state."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.user = self.fixture.staff

    def _make_offering_and_plans(self, offering_type):
        offering = factories.OfferingFactory(
            type=offering_type,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.customer,
            resource_options={
                "order": ["tier", "vip_tag"],
                "options": {
                    "tier": {"type": "string", "label": "Tier"},
                    "vip_tag": {
                        "type": "string",
                        "label": "VIP Tag",
                        "visible_if": {
                            "field": "tier",
                            "values": ["vip"],
                        },
                    },
                },
            },
        )
        comp = factories.OfferingComponentFactory(
            offering=offering,
            type="storage",
            name="Storage",
            billing_type="limit",
            is_prepaid=True,
        )
        plan_a = factories.PlanFactory(offering=offering, name="Standard")
        factories.PlanComponentFactory(plan=plan_a, component=comp, price=Decimal("10"))
        plan_b = factories.PlanFactory(offering=offering, name="Premium")
        factories.PlanComponentFactory(plan=plan_b, component=comp, price=Decimal("20"))
        return offering, plan_a, plan_b

    def _run_update_pair(self, make_order_kwargs):
        results = {}
        for mode, offering_type in (
            ("sync", BASIC_OFFERING),
            ("async", SITE_AGENT_OFFERING),
        ):
            offering, plan_a, plan_b = self._make_offering_and_plans(offering_type)
            initial_end = timezone.now().date() + relativedelta(months=1)
            resource = factories.ResourceFactory(
                project=self.project,
                offering=offering,
                plan=plan_a,
                state=ResourceStates.UPDATING,
                limits={"storage": 10},
                options={"tier": "vip", "vip_tag": "gold"},
                end_date=initial_end,
            )
            models.ResourcePlanPeriod.objects.create(
                resource=resource,
                plan=plan_a,
                start=timezone.now() - datetime.timedelta(days=10),
                end=None,
            )
            order = factories.OrderFactory(
                project=self.project,
                offering=offering,
                resource=resource,
                type=OrderTypes.UPDATE,
                state=OrderStates.EXECUTING,
                created_by=self.user,
                **make_order_kwargs(plan_a, plan_b, initial_end),
            )
            with domain_events.captured() as published:
                if mode == "sync":
                    orders_utils.process_order(order, self.user)
                else:
                    orders_services.complete_order(
                        order_or_resource=order, actor=self.user
                    )
            signals_seen = [
                event
                for event in published
                if isinstance(event, orders_events.ResourceLimitsApplied)
            ]

            order.refresh_from_db()
            resource.refresh_from_db()
            results[mode] = (order, resource, len(signals_seen))
        return results["sync"], results["async"]

    def test_options_update_parity(self):
        (s_ord, s_res, _), (a_ord, a_res, _) = self._run_update_pair(
            lambda plan_a, _plan_b, _end: {
                "plan": plan_a,
                "attributes": {"new_options": {"tier": "basic"}},
            }
        )
        self.assertEqual(s_ord.state, OrderStates.DONE)
        self.assertEqual(a_ord.state, OrderStates.DONE)
        # Hidden vip_tag is stripped identically on both paths.
        self.assertEqual(s_res.options, {"tier": "basic"})
        self.assertEqual(a_res.options, {"tier": "basic"})
        self.assertEqual(s_res.state, ResourceStates.OK)
        self.assertEqual(a_res.state, ResourceStates.OK)

    def test_renewal_end_date_and_limits_parity(self):
        target_end = timezone.now().date() + relativedelta(months=7)
        (s_ord, s_res, s_sig), (a_ord, a_res, a_sig) = self._run_update_pair(
            lambda plan_a, _plan_b, initial_end: {
                "plan": plan_a,
                "limits": {"storage": 25},
                "cost": Decimal("1500"),
                "attributes": {
                    "action": "renew",
                    "old_limits": {"storage": 10},
                    "old_end_date": initial_end.isoformat(),
                    "new_end_date": target_end.isoformat(),
                    "extension_months": 6,
                },
            }
        )
        for order, resource, sig_count in (
            (s_ord, s_res, s_sig),
            (a_ord, a_res, a_sig),
        ):
            self.assertEqual(order.state, OrderStates.DONE)
            self.assertEqual(resource.state, ResourceStates.OK)
            self.assertEqual(resource.limits, {"storage": 25})
            self.assertEqual(resource.end_date, target_end)
            self.assertEqual(sig_count, 1)
            self.assertEqual(len(resource.attributes.get("renewal_history", [])), 1)
            self.assertEqual(
                resource.attributes["renewal_history"][0]["new_end_date"],
                target_end.isoformat(),
            )

    def test_plan_switch_parity(self):
        (s_ord, s_res, _), (a_ord, a_res, _) = self._run_update_pair(
            lambda plan_a, plan_b, _end: {
                "old_plan": plan_a,
                "plan": plan_b,
                "limits": {"storage": 10},
            }
        )
        for order, resource in ((s_ord, s_res), (a_ord, a_res)):
            self.assertEqual(order.state, OrderStates.DONE)
            self.assertEqual(resource.plan.name, "Premium")
            open_periods = models.ResourcePlanPeriod.objects.filter(
                resource=resource, end=None
            )
            self.assertEqual(open_periods.count(), 1)
            self.assertEqual(open_periods.first().plan, resource.plan)

    def test_terminate_settlement_parity_between_sync_processor_and_async_callback(
        self,
    ):
        for mode, offering_type in (
            ("sync", BASIC_OFFERING),
            ("async", SITE_AGENT_OFFERING),
        ):
            offering, plan_a, _ = self._make_offering_and_plans(offering_type)
            resource = factories.ResourceFactory(
                project=self.project,
                offering=offering,
                plan=plan_a,
                state=ResourceStates.TERMINATING,
            )
            models.ResourceApiKey.objects.create(
                resource=resource,
                client_id=f"cid-{mode}",
                state=models.ResourceApiKey.States.OK,
            )
            order = factories.OrderFactory(
                project=self.project,
                offering=offering,
                resource=resource,
                type=OrderTypes.TERMINATE,
                state=OrderStates.EXECUTING,
                created_by=self.user,
            )
            if mode == "sync":
                orders_utils.process_order(order, self.user)
            else:
                orders_services.complete_order(order_or_resource=order)

            order.refresh_from_db()
            resource.refresh_from_db()
            self.assertEqual(order.state, OrderStates.DONE)
            self.assertEqual(resource.state, ResourceStates.TERMINATED)
            self.assertEqual(resource.api_keys.count(), 0)
            self.assertTrue(
                logging_models.Event.objects.filter(
                    event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
                    message__contains=resource.name,
                ).exists()
            )


def _row_lock_tables(queries) -> list[str]:
    """The table of each ``SELECT ... FOR UPDATE`` in ``queries``, in order."""
    tables = []
    for query in queries:
        sql = query["sql"]
        if "FOR UPDATE" in sql:
            tables.append(re.search(r'FROM "(\w+)"', sql).group(1))
    return tables


class OrderCommandLockOrderTest(rf_test.APITestCase):
    """Every order command locks the order's Resource before the Order.

    Settlement locks Resource then Order; saving an order fires receivers that
    write its resource. A command taking the Order first would deadlock
    against a settlement report for the same order.
    """

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.customer,
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def make_order(self, state, resource_state=ResourceStates.CREATING, **kwargs):
        resource = factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            state=resource_state,
        )
        return factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            resource=resource,
            state=state,
            created_by=self.fixture.admin,
            **kwargs,
        )

    def test_order_commands_lock_resource_before_order(self):
        owner = self.fixture.owner
        commands = {
            "approve_by_consumer": (
                OrderStates.PENDING_CONSUMER,
                lambda o: orders_services.approve_by_consumer(order=o, reviewer=owner),
            ),
            "try_apply_auto_approval": (
                OrderStates.PENDING_CONSUMER,
                lambda o: orders_services.try_apply_auto_approval(o.pk),
            ),
            "approve_by_project": (
                OrderStates.PENDING_PROJECT,
                lambda o: orders_services.approve_by_project(order=o),
            ),
            "approve_by_provider": (
                OrderStates.PENDING_PROVIDER,
                lambda o: orders_services.approve_by_provider(order=o, reviewer=owner),
            ),
            "reject_by_consumer": (
                OrderStates.PENDING_CONSUMER,
                lambda o: orders_services.reject_by_consumer(order=o, reviewer=owner),
            ),
            "reject_by_provider": (
                OrderStates.PENDING_PROVIDER,
                lambda o: orders_services.reject_by_provider(order=o, reviewer=owner),
            ),
            "cancel_order": (
                OrderStates.PENDING_PROVIDER,
                lambda o: orders_services.cancel_order(order=o),
            ),
            "update_pending_order": (
                OrderStates.PENDING_CONSUMER,
                lambda o: orders_services.update_pending_order(
                    order=o,
                    actor=OrderActor.system(owner),
                    edit=orders_services.CheckedOrderEdit(
                        changes={"attributes": {"name": "renamed"}}, secrets=None
                    ),
                ),
            ),
            "set_order_provider_info": (
                OrderStates.PENDING_PROVIDER,
                lambda o: orders_services.set_order_provider_info(
                    order=o, provider_message="hello"
                ),
            ),
            "start_order_execution": (
                OrderStates.PENDING_START_DATE,
                lambda o: orders_services.start_order_execution(order=o),
            ),
            "retry_order": (
                OrderStates.ERRED,
                lambda o: orders_services.retry_order(order=o, actor=owner),
            ),
        }
        resource_table = models.Resource._meta.db_table
        order_table = models.Order._meta.db_table
        for name, (state, command) in commands.items():
            with self.subTest(command=name):
                order = self.make_order(
                    state,
                    resource_state=(
                        ResourceStates.ERRED
                        if state == OrderStates.ERRED
                        else ResourceStates.CREATING
                    ),
                )
                with CaptureQueriesContext(connection) as ctx:
                    command(order)
                self.assertEqual(
                    _row_lock_tables(ctx.captured_queries)[:2],
                    [resource_table, order_table],
                )


class OrderCommandDeadlockTest(TransactionTestCase):
    """A review command racing a settlement report for the same order.

    The other side holds the Resource lock and then asks for the Order lock,
    as complete_order and fail_order do. Before every command locked Resource
    first, rejecting or cancelling the order took the Order lock and then
    waited on the Resource in its save receiver: Postgres broke the deadlock
    by failing one of the two.
    """

    def setUp(self):
        fixture = structure_fixtures.ProjectFixture()
        offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=fixture.customer,
        )
        plan = factories.PlanFactory(offering=offering)
        self.resource = factories.ResourceFactory(
            project=fixture.project,
            offering=offering,
            plan=plan,
            state=ResourceStates.CREATING,
        )
        self.order = factories.OrderFactory(
            project=fixture.project,
            offering=offering,
            plan=plan,
            resource=self.resource,
            type=OrderTypes.CREATE,
            state=OrderStates.PENDING_PROVIDER,
            created_by=fixture.admin,
        )
        self.reviewer = fixture.owner

    @staticmethod
    def _wait_until_another_backend_waits_on_us(timeout=10.0):
        deadline = time.monotonic() + timeout
        with connection.cursor() as cursor:
            while time.monotonic() < deadline:
                # pg_stat_activity is snapshotted once per transaction, and
                # this runs inside the settlement's: drop the snapshot each time.
                cursor.execute("SELECT pg_stat_clear_snapshot()")
                cursor.execute(
                    "SELECT count(*) FROM pg_stat_activity "
                    "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if cursor.fetchone()[0]:
                    return
                time.sleep(0.05)
        raise AssertionError("The command never waited on the settlement's lock.")

    def _race(self, command):
        settlement_holds_resource = threading.Event()
        errors: list[BaseException] = []

        def settlement():
            try:
                with transaction.atomic():
                    models.Resource.objects.select_for_update().get(pk=self.resource.pk)
                    settlement_holds_resource.set()
                    self._wait_until_another_backend_waits_on_us()
                    models.Order.objects.select_for_update().get(pk=self.order.pk)
            except BaseException as exc:
                errors.append(exc)
            finally:
                settlement_holds_resource.set()
                connection.close()

        def review():
            try:
                settlement_holds_resource.wait(10)
                command(models.Order.objects.get(pk=self.order.pk))
            except BaseException as exc:
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=settlement), threading.Thread(target=review)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads))
        self.assertEqual(errors, [])

    def test_reject_by_provider_does_not_deadlock_with_settlement(self):
        self._race(
            lambda order: orders_services.reject_by_provider(
                order=order, reviewer=self.reviewer
            )
        )
        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.REJECTED)
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)

    def test_cancel_order_does_not_deadlock_with_settlement(self):
        self._race(lambda order: orders_services.cancel_order(order=order))
        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(self.order.state, OrderStates.CANCELED)
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)


class SettlementRaceWithSweepsTest(rf_test.APITestCase):
    """Sweeps and failure handlers leave alone an order settled meanwhile."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(
            type=SITE_AGENT_OFFERING,
            state=OfferingStates.ACTIVE,
            customer=self.fixture.customer,
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def make_order(self, state, resource_state, **kwargs):
        resource = factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            state=resource_state,
        )
        return factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            plan=self.plan,
            resource=resource,
            type=OrderTypes.CREATE,
            state=state,
            created_by=self.fixture.admin,
            **kwargs,
        )

    def test_fail_order_refuses_finished_order_unless_told_to_skip_it(self):
        order = self.make_order(OrderStates.DONE, ResourceStates.OK)

        with self.assertRaises(IncorrectStateException):
            orders_services.fail_order(order_or_resource=order, error_message="late")

        self.assertIsNone(
            orders_services.fail_order(
                order_or_resource=order, error_message="late", skip_if_finished=True
            )
        )
        order.refresh_from_db()
        order.resource.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.error_message, "")
        self.assertEqual(order.resource.state, ResourceStates.OK)
        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type=EventType.MARKETPLACE_RESOURCE_CREATE_FAILED
            ).exists()
        )

    def test_timeout_sweep_skips_an_order_settled_meanwhile_and_goes_on(self):
        settled = self.make_order(OrderStates.EXECUTING, ResourceStates.CREATING)
        stale = self.make_order(OrderStates.EXECUTING, ResourceStates.CREATING)
        models.Order.objects.filter(pk__in=[settled.pk, stale.pk]).update(
            modified=timezone.now() - datetime.timedelta(hours=3)
        )
        real_fail_order = orders_services.fail_order

        def settle_one_first(**kwargs):
            if kwargs["order_or_resource"].pk == settled.pk:
                orders_services.complete_order(order_or_resource=settled)
            return real_fail_order(**kwargs)

        with (
            mock.patch.object(
                plugins.manager,
                "list_interruptible_offerings",
                return_value=[SITE_AGENT_OFFERING],
            ),
            mock.patch.object(
                orders_services, "fail_order", side_effect=settle_one_first
            ),
        ):
            resources_tasks.mark_resources_as_erred_after_timeout()

        settled.refresh_from_db()
        settled.resource.refresh_from_db()
        stale.refresh_from_db()
        stale.resource.refresh_from_db()
        self.assertEqual(settled.state, OrderStates.DONE)
        self.assertEqual(settled.resource.state, ResourceStates.OK)
        self.assertNotEqual(settled.resource.backend_metadata.get("state"), "Erred")
        self.assertEqual(stale.state, OrderStates.ERRED)
        self.assertEqual(stale.error_message, "Execution has timed out.")
        self.assertEqual(stale.resource.state, ResourceStates.ERRED)

    def test_start_date_sweep_skips_an_order_canceled_meanwhile_and_goes_on(self):
        yesterday = timezone.now().date() - datetime.timedelta(days=1)
        canceled = self.make_order(
            OrderStates.PENDING_START_DATE,
            ResourceStates.CREATING,
            start_date=yesterday,
        )
        due = self.make_order(
            OrderStates.PENDING_START_DATE,
            ResourceStates.CREATING,
            start_date=yesterday,
        )
        real_start = orders_services.start_order_execution

        def cancel_one_first(**kwargs):
            if kwargs["order"].pk == canceled.pk:
                orders_services.cancel_order(order=canceled)
            return real_start(**kwargs)

        with mock.patch.object(
            orders_services, "start_order_execution", side_effect=cancel_one_first
        ):
            orders_tasks.process_pending_start_date_orders()

        canceled.refresh_from_db()
        due.refresh_from_db()
        self.assertEqual(canceled.state, OrderStates.CANCELED)
        self.assertEqual(due.state, OrderStates.EXECUTING)

    def test_process_order_skips_an_order_that_has_finished(self):
        order = self.make_order(OrderStates.CANCELED, ResourceStates.CREATING)
        with mock.patch.object(orders_utils, "get_order_processor") as get_processor:
            orders_utils.process_order(order, self.fixture.admin)
        get_processor.assert_not_called()
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)

    def test_process_order_runs_an_order_that_is_executing(self):
        order = self.make_order(OrderStates.EXECUTING, ResourceStates.CREATING)
        processor = mock.Mock()
        with mock.patch.object(
            orders_utils, "get_order_processor", return_value=processor
        ):
            orders_utils.process_order(order, self.fixture.admin)
        processor.return_value.process_order.assert_called_once_with(self.fixture.admin)
