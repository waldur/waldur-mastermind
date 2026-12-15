"""Direct unit tests of ``marketplace.usage.services`` without APIClient."""

from __future__ import annotations

import datetime
import types
from decimal import Decimal
from unittest import mock

from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from freezegun import freeze_time
from rest_framework import exceptions as rf_exceptions

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    OfferingStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.tests import factories, fixtures
from waldur_mastermind.marketplace.usage import models as usage_models
from waldur_mastermind.marketplace.usage import services as usage_services
from waldur_mastermind.marketplace.usage import utils as usage_utils


class UsageServicesPureChecksTest(SimpleTestCase):
    """Pure unit tests that execute without database access."""

    def test_record_usage_requires_resource_or_plan_period(self):
        with self.assertRaises(rf_exceptions.ValidationError):
            usage_services.record_usage(usages=[])

    def test_record_usage_requires_resource_plan(self):
        resource = types.SimpleNamespace(plan=None)
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            usage_services.record_usage(
                resource=resource,  # type: ignore[arg-type]
                usages=[],
            )
        self.assertIn("resource", ctx.exception.detail)

    def test_plan_period_stays_open_through_the_month_it_ended_in(self):
        today = datetime.date(2026, 12, 15)
        self.assertFalse(
            usage_services.is_plan_period_closed(
                types.SimpleNamespace(end=None),  # type: ignore[arg-type]
                today=today,
            )
        )
        self.assertFalse(
            usage_services.is_plan_period_closed(
                types.SimpleNamespace(  # type: ignore[arg-type]
                    end=datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC)
                ),
                today=today,
            )
        )
        self.assertTrue(
            usage_services.is_plan_period_closed(
                types.SimpleNamespace(  # type: ignore[arg-type]
                    end=datetime.datetime(2026, 11, 30, tzinfo=datetime.UTC)
                ),
                today=today,
            )
        )

    @freeze_time("2026-12-15")
    def test_record_usage_accepts_plan_period_ended_this_month(self):
        # After a plan switch on the 10th, the usage of the 1st to the 10th is
        # still reported against the old plan's period. The resource has no
        # plan, so getting past the closed-period check raises on that instead.
        resource = types.SimpleNamespace(pk=1, plan=None)
        ended_this_month = types.SimpleNamespace(
            resource=resource,
            end=datetime.datetime(2026, 12, 10, tzinfo=datetime.UTC),
        )
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            usage_services.record_usage(
                plan_period=ended_this_month,  # type: ignore[arg-type]
                usages=[],
            )
        self.assertIn("resource", ctx.exception.detail)

    def test_record_usage_rejects_closed_or_mismatched_plan_period(self):
        resource_a = types.SimpleNamespace(pk=1, plan=types.SimpleNamespace())
        resource_b = types.SimpleNamespace(pk=2, plan=types.SimpleNamespace())
        closed_period = types.SimpleNamespace(
            resource=resource_a,
            end=datetime.datetime(2026, 9, 30, tzinfo=datetime.UTC),
        )
        with self.assertRaises(rf_exceptions.ValidationError):
            usage_services.record_usage(
                plan_period=closed_period,  # type: ignore[arg-type]
                usages=[],
            )

        open_period = types.SimpleNamespace(resource=resource_a, end=None)
        with self.assertRaises(rf_exceptions.ValidationError):
            usage_services.record_usage(
                resource=resource_b,  # type: ignore[arg-type]
                plan_period=open_period,  # type: ignore[arg-type]
                usages=[],
            )

    def test_check_usage_report_invariants_rejects_terminated_resource_and_future_date(
        self,
    ):
        terminated = types.SimpleNamespace(
            plan=types.SimpleNamespace(),
            state=ResourceStates.TERMINATED,
        )
        with self.assertRaises(rf_exceptions.ValidationError) as ctx:
            usage_services.check_usage_report_invariants(
                resource=terminated,  # type: ignore[arg-type]
                usages=[],
            )
        self.assertIn("resource", ctx.exception.detail)

        ok_resource = types.SimpleNamespace(
            plan=types.SimpleNamespace(offering=object()),
            offering=object(),
            state=ResourceStates.OK,
        )
        with (
            mock.patch.object(
                usage_services,
                "get_reportable_components_map",
                return_value={"cpu": object()},
            ),
            self.assertRaises(rf_exceptions.ValidationError) as ctx,
        ):
            usage_services.check_usage_report_invariants(
                resource=ok_resource,  # type: ignore[arg-type]
                usages=[{"type": "unknown", "amount": Decimal("1")}],
            )
        self.assertIn("unknown", str(ctx.exception.detail))

        future = datetime.datetime(2099, 1, 1, tzinfo=datetime.UTC)
        with (
            mock.patch.object(
                usage_services,
                "get_reportable_components_map",
                return_value={"cpu": object()},
            ),
            self.assertRaises(rf_exceptions.ValidationError) as ctx,
        ):
            usage_services.check_usage_report_invariants(
                resource=ok_resource,  # type: ignore[arg-type]
                usages=[],
                date=future,
            )
        self.assertIn("date", ctx.exception.detail)


@freeze_time("2026-10-21 12:00")
class UsageServicesTest(TestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.component = self.fixture.offering_usage_component
        self.fixture.plan_usage_component
        self.resource = self.fixture.resource
        self.resource.state = ResourceStates.OK
        self.resource.save()
        self.plan_period = factories.ResourcePlanPeriodFactory(
            resource=self.resource,
            plan=self.fixture.plan,
            start=datetime.datetime(2026, 9, 1, tzinfo=datetime.UTC),
        )

    def test_record_usage_creates_and_updates_monthly_usage(self):
        now = datetime.datetime(2026, 10, 15, 12, 0, tzinfo=datetime.UTC)
        created = usage_services.record_usage(
            plan_period=self.plan_period,
            date=now,
            user=self.fixture.staff,
            usages=[
                {
                    "type": self.component.type,
                    "amount": Decimal("42.5"),
                    "description": "initial",
                }
            ],
        )
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].usage, Decimal("42.5"))
        self.assertEqual(created[0].description, "initial")
        self.assertEqual(created[0].modified_by, self.fixture.staff)

        updated = usage_services.record_usage(
            plan_period=self.plan_period,
            date=now,
            user=self.fixture.staff,
            usages=[
                {
                    "type": self.component.type,
                    "amount": Decimal("80"),
                    "description": "updated",
                }
            ],
        )
        self.assertEqual(len(updated), 1)
        self.assertEqual(updated[0].pk, created[0].pk)
        self.assertEqual(updated[0].usage, Decimal("80"))
        self.assertEqual(updated[0].description, "updated")

    def test_record_usage_records_daily_usages_and_derives_month(self):
        usage_services.record_usage(
            resource=self.resource,
            user=self.fixture.staff,
            daily_usages=[
                {
                    "type": self.component.type,
                    "date": datetime.date(2026, 10, 19),
                    "amount": Decimal("10"),
                },
                {
                    "type": self.component.type,
                    "date": datetime.date(2026, 10, 20),
                    "amount": Decimal("15"),
                },
            ],
        )
        monthly = usage_models.ComponentUsage.objects.get(
            resource=self.resource,
            component=self.component,
            billing_period=datetime.date(2026, 10, 1),
        )
        self.assertEqual(monthly.usage, Decimal("25"))

    def test_record_user_usage_and_bulk_sync_zero_total_and_backfill(self):
        cu = usage_models.ComponentUsage.objects.create(
            resource=self.resource,
            component=self.component,
            plan_period=self.plan_period,
            billing_period=datetime.date(2026, 10, 1),
            date=datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC),
            usage=Decimal("0"),
        )
        # Single user usage updates zero total on parent ComponentUsage.
        single = usage_services.record_user_usage(
            component_usage=cu,
            item={"username": "alice", "usage": Decimal("12.5")},
            actor=self.fixture.staff,
        )
        self.assertEqual(single.usage, Decimal("12.5"))
        cu.refresh_from_db()
        self.assertEqual(cu.usage, Decimal("12.5"))

        # Bulk user usages update existing user and backfill another month.
        prev_month_dt = datetime.datetime(2026, 9, 10, 8, 0, tzinfo=datetime.UTC)
        bulk = usage_services.record_user_usages(
            component_usage=cu,
            usages=[
                {"username": "alice", "usage": Decimal("20")},
                {"username": "bob", "usage": Decimal("5"), "date": prev_month_dt},
            ],
            actor=self.fixture.staff,
        )
        self.assertEqual(len(bulk), 2)
        single.refresh_from_db()
        self.assertEqual(single.usage, Decimal("20"))
        backfilled = usage_models.ComponentUsage.objects.get(
            resource=self.resource,
            component=self.component,
            billing_period=datetime.date(2026, 9, 1),
        )
        self.assertEqual(backfilled.usage, Decimal("5"))

    def _locked_tables(self, queries):
        """The tables of the ``FOR UPDATE`` statements, in the order they ran."""
        tables = []
        for query in queries:
            sql = query["sql"]
            if "FOR UPDATE" not in sql:
                continue
            table = sql.split(" FROM ", 1)[1].split()[0].strip('"')
            if table not in tables:
                tables.append(table)
        return tables

    def test_usage_commands_lock_usage_rows_before_the_resource(self):
        # Every other ComponentUsage writer holds the row when its post_save
        # handler locks the resource; locking the resource first would
        # deadlock against them.
        cu = usage_models.ComponentUsage.objects.create(
            resource=self.resource,
            component=self.component,
            plan_period=self.plan_period,
            billing_period=datetime.date(2026, 10, 1),
            date=datetime.datetime(2026, 10, 1, tzinfo=datetime.UTC),
            usage=Decimal("1"),
        )
        expected = ["marketplace_componentusage", "marketplace_resource"]

        with CaptureQueriesContext(connection) as ctx:
            usage_services.record_usage(
                plan_period=self.plan_period,
                date=datetime.datetime(2026, 10, 15, 12, 0, tzinfo=datetime.UTC),
                user=self.fixture.staff,
                usages=[{"type": self.component.type, "amount": Decimal("2")}],
            )
        self.assertEqual(self._locked_tables(ctx.captured_queries)[:2], expected)

        with CaptureQueriesContext(connection) as ctx:
            usage_services.record_user_usages(
                component_usage=cu,
                usages=[{"username": "alice", "usage": Decimal("1")}],
                actor=self.fixture.staff,
            )
        self.assertEqual(self._locked_tables(ctx.captured_queries)[:2], expected)


class SpendingLimitsServiceTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(
            customer=self.fixture.customer,
            state=OfferingStates.ACTIVE,
            plugin_options={"action_on_usage_limit": "pause"},
        )
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.USAGE,
            type="token_cost",
            spending_limit_periods={
                "day": {"default": 20, "maximum": 100},
                "month": {"default": 300, "maximum": 1000},
            },
        )
        self.plan = factories.PlanFactory(offering=self.offering)
        factories.PlanComponentFactory(
            plan=self.plan, component=self.component, price=1
        )
        self.resource = resources_models.Resource.objects.create(
            offering=self.offering,
            plan=self.plan,
            project=self.fixture.project,
            state=ResourceStates.OK,
        )

    def test_set_resource_spending_limits_persists_and_reevaluates(self):
        with mock.patch.object(
            usage_utils, "evaluate_usage_limit_restriction"
        ) as mock_eval:
            limits = usage_services.set_resource_spending_limits(
                resource=self.resource,
                spending_limits_input={"token_cost": {"day": 30, "month": 400}},
            )
        self.assertEqual(limits, {"token_cost": {"day": 30, "month": 400}})
        self.resource.refresh_from_db()
        self.assertEqual(
            self.resource.spending_limits, {"token_cost": {"day": 30, "month": 400}}
        )
        mock_eval.assert_called_once()

    def test_set_resource_spending_limits_refuses_terminated_resource(self):
        self.resource.state = ResourceStates.TERMINATED
        self.resource.save(update_fields=["state"])
        with self.assertRaises(rf_exceptions.ValidationError):
            usage_services.set_resource_spending_limits(
                resource=self.resource,
                spending_limits_input={"token_cost": {"day": 30}},
            )
