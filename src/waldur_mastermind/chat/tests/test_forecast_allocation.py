import datetime
import json
from decimal import Decimal
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.test import SimpleTestCase
from django.utils import timezone
from freezegun import freeze_time
from rest_framework.test import APITestCase

from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.models import Role
from waldur_core.permissions.utils import add_user
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.forecast_allocation import (
    ForecastAllocationTool,
    Status,
    limit_period_bounds,
    project_exhaustion,
    rate_window,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import END_USER_TOOLS
from waldur_mastermind.invoices import ledger
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.billing_discount import ALLOCATION_KEY
from waldur_mastermind.invoices.compensations import MonthlyCompensation
from waldur_mastermind.invoices.tests import factories as invoice_factories
from waldur_mastermind.marketplace import models as mp_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as mp_factories

TODAY = datetime.date(2027, 1, 20)
FROZEN = "2027-01-20 12:00:00"


def d(value: str) -> datetime.date:
    return datetime.date.fromisoformat(value)


class RateWindowTest(SimpleTestCase):
    def test_previous_month_and_month_to_date(self):
        self.assertEqual(rate_window(TODAY, 1, None), (d("2026-12-01"), 51))

    def test_month_to_date_only(self):
        self.assertEqual(rate_window(TODAY, 0, None), (d("2027-01-01"), 20))

    def test_starts_no_earlier_than_creation(self):
        self.assertEqual(rate_window(TODAY, 3, d("2027-01-15")), (d("2027-01-15"), 6))

    def test_creation_before_window_is_ignored(self):
        self.assertEqual(rate_window(TODAY, 1, d("2020-01-01")), (d("2026-12-01"), 51))


class LimitPeriodBoundsTest(SimpleTestCase):
    created = d("2026-06-10")

    def test_month(self):
        self.assertEqual(
            limit_period_bounds(LimitPeriods.MONTH, TODAY, None, self.created, None),
            (d("2027-01-01"), d("2027-01-31")),
        )

    def test_unset_period_is_a_month(self):
        self.assertEqual(
            limit_period_bounds(None, TODAY, None, self.created, None),
            (d("2027-01-01"), d("2027-01-31")),
        )

    def test_quarter(self):
        self.assertEqual(
            limit_period_bounds(
                LimitPeriods.QUARTERLY, d("2027-05-20"), None, self.created, None
            ),
            (d("2027-04-01"), d("2027-06-30")),
        )

    def test_year_cut_by_end_date(self):
        self.assertEqual(
            limit_period_bounds(
                LimitPeriods.ANNUAL, TODAY, None, self.created, d("2027-03-15")
            ),
            (d("2027-01-01"), d("2027-03-15")),
        )

    def test_total_spans_the_allocation(self):
        self.assertEqual(
            limit_period_bounds(
                LimitPeriods.TOTAL,
                TODAY,
                d("2026-06-01"),
                self.created,
                d("2027-04-30"),
            ),
            (d("2026-06-01"), d("2027-04-30")),
        )


class ProjectExhaustionTest(SimpleTestCase):
    def run_projection(self, **kwargs):
        arguments: dict[str, Any] = {
            "remaining": Decimal(3900),
            "daily_rate": Decimal(100),
            "observed_days": 51,
            "end": d("2027-04-30"),
            "today": TODAY,
        }
        arguments.update(kwargs)
        return project_exhaustion(**arguments)

    def test_runs_out_before_end(self):
        result = self.run_projection()
        self.assertEqual(result["status"], Status.RUNS_OUT_BEFORE_END)
        self.assertEqual(result["projected_exhaustion_date"], d("2027-02-28"))
        self.assertEqual(result["days_until_exhaustion"], 39)
        # 1 May is the first day without it: 62 days after 28 February.
        self.assertEqual(result["margin_days"], 62)
        self.assertIsNone(result["projected_unused_at_end"])

    def test_partial_day_rounds_up(self):
        result = self.run_projection(remaining=Decimal("3901"))
        self.assertEqual(result["days_until_exhaustion"], 40)

    def test_lasts_to_end_reports_what_goes_unused(self):
        result = self.run_projection(remaining=Decimal(20000))
        self.assertEqual(result["status"], Status.LASTS_TO_END)
        # 101 days of use left, 30 April included, at 100 a day.
        self.assertEqual(result["projected_unused_at_end"], Decimal(9900))
        self.assertIsNone(result["margin_days"])

    def test_exhausted(self):
        result = self.run_projection(remaining=Decimal(-5))
        self.assertEqual(result["status"], Status.EXHAUSTED)
        self.assertEqual(result["days_until_exhaustion"], 0)

    def test_ended(self):
        result = self.run_projection(end=d("2027-01-19"))
        self.assertEqual(result["status"], Status.ENDED)
        self.assertIsNone(result["projected_exhaustion_date"])

    def test_insufficient_history_gives_no_date(self):
        result = self.run_projection(observed_days=13)
        self.assertEqual(result["status"], Status.INSUFFICIENT_HISTORY)
        self.assertIsNone(result["projected_exhaustion_date"])

    def test_idle(self):
        result = self.run_projection(daily_rate=Decimal(0))
        self.assertEqual(result["status"], Status.IDLE)

    def test_open_ended(self):
        result = self.run_projection(end=None)
        self.assertEqual(result["status"], Status.OPEN_ENDED)
        self.assertEqual(result["projected_exhaustion_date"], d("2027-02-28"))

    def test_open_ended_beyond_horizon_has_no_date(self):
        result = self.run_projection(end=None, daily_rate=Decimal("0.001"))
        self.assertEqual(result["status"], Status.OPEN_ENDED)
        self.assertIsNone(result["projected_exhaustion_date"])


@freeze_time(FROZEN)
class ForecastAllocationToolTest(APITestCase):
    def setUp(self):
        self.tool = ForecastAllocationTool()
        self.fixture = ProjectFixture()
        self.offering = mp_factories.OfferingFactory(
            customer=self.fixture.customer, name="GPU cluster"
        )
        self.gpu = mp_models.OfferingComponent.objects.create(
            offering=self.offering,
            type="gpu_hours",
            name="GPU hours",
            measured_unit="hours",
            billing_type=BillingTypes.LIMIT,
            limit_period=LimitPeriods.TOTAL,
        )
        self.resource = self.make_resource("allocation-1", {"gpu_hours": 10000})
        self.report("2026-11-01", 1000)
        self.report("2026-12-01", 3100)
        self.report("2027-01-01", 2000)

    def make_resource(self, name, limits, created="2026-11-01", end="2027-04-30"):
        resource = mp_factories.ResourceFactory(
            project=self.fixture.project,
            offering=self.offering,
            name=name,
            state=ResourceStates.OK,
            limits=limits,
            end_date=d(end) if end else None,
        )
        mp_models.Resource.objects.filter(pk=resource.pk).update(
            created=datetime.datetime.fromisoformat(f"{created}T00:00:00+00:00")
        )
        resource.refresh_from_db()
        return resource

    def report(self, period, usage, resource=None, component=None):
        mp_models.ComponentUsage.objects.create(
            resource=resource or self.resource,
            component=component or self.gpu,
            usage=usage,
            date=datetime.datetime.fromisoformat(f"{period}T00:00:00+00:00"),
            billing_period=d(period),
        )

    def run_tool(self, user, arguments):
        result = self.tool.execute(AccessContext(user), arguments)
        if result["type"] == "success":
            assert_matches_output_schema(self.tool, result)
            json.dumps(result)
        return result

    def only_component(self, result):
        self.assertEqual(result["type"], "success", result)
        self.assertEqual(len(result["data"]["components"]), 1)
        return result["data"]["components"][0]

    # Registration and validation

    def test_registered_read_only_and_exposed(self):
        self.assertIn(ToolName.FORECAST_ALLOCATION, tool_registry)
        definition = present(tool_registry.get(ToolName.FORECAST_ALLOCATION)).definition
        self.assertEqual(definition.category, ToolCategory.ACCOUNT)
        self.assertTrue(definition.read_only)
        self.assertTrue(definition.mcp_exposed)
        self.assertIn(ToolName.FORECAST_ALLOCATION, END_USER_TOOLS)

    def test_requires_a_scope(self):
        result = self.run_tool(self.fixture.member, {})
        self.assertEqual(result["type"], "validation_error")

    def test_refuses_two_scopes(self):
        result = self.run_tool(
            self.fixture.member,
            {"resource_name": "allocation", "project_name": "x"},
        )
        self.assertEqual(result["type"], "validation_error")

    def test_refuses_malformed_uuid(self):
        result = self.run_tool(self.fixture.member, {"project_uuid": "not-a-uuid"})
        self.assertEqual(result["type"], "validation_error")

    def test_refuses_lookback_out_of_range(self):
        for value in (-1, 7, "2", True):
            with self.subTest(value=value):
                result = self.run_tool(
                    self.fixture.member,
                    {"resource_name": "allocation", "lookback_months": value},
                )
                self.assertEqual(result["type"], "validation_error")

    # Components

    def test_resource_runs_out_before_allocation_ends(self):
        component = self.only_component(
            self.run_tool(
                self.fixture.member, {"resource_uuid": self.resource.uuid.hex}
            )
        )
        self.assertEqual(component["limit"], "10000.00")
        self.assertEqual(component["limit_period"], LimitPeriods.TOTAL)
        self.assertEqual(component["period_start"], "2026-11-01")
        self.assertEqual(component["period_end"], "2027-04-30")
        self.assertEqual(component["used"], "6100.00")
        self.assertEqual(component["remaining"], "3900.00")
        # 3100 in December and 2000 in January to date, over 31 + 20 days.
        self.assertEqual(component["daily_rate"], "100.0000")
        self.assertEqual(
            component["rate_window"],
            {"start": "2026-12-01", "end": "2027-01-20", "days": 51},
        )
        self.assertEqual(component["status"], Status.RUNS_OUT_BEFORE_END)
        self.assertEqual(component["projected_exhaustion_date"], "2027-02-28")
        self.assertEqual(component["margin_days"], 62)
        self.assertEqual(component["last_reported"], "2027-01-01")

    def test_lookback_widens_the_window(self):
        component = self.only_component(
            self.run_tool(
                self.fixture.member,
                {"resource_uuid": self.resource.uuid.hex, "lookback_months": 2},
            )
        )
        # The resource was created on 1 November, so the window starts there.
        self.assertEqual(component["rate_window"]["start"], "2026-11-01")
        self.assertEqual(component["rate_window"]["days"], 81)

    def test_new_resource_has_insufficient_history(self):
        resource = self.make_resource("fresh", {"gpu_hours": 100}, created="2027-01-15")
        self.report("2027-01-01", 10, resource=resource)
        component = self.only_component(
            self.run_tool(self.fixture.member, {"resource_uuid": resource.uuid.hex})
        )
        self.assertEqual(component["status"], Status.INSUFFICIENT_HISTORY)
        self.assertEqual(component["rate_window"]["days"], 6)
        self.assertIsNone(component["projected_exhaustion_date"])

    def test_exhausted_allocation(self):
        resource = self.make_resource("spent", {"gpu_hours": 500})
        self.report("2026-12-01", 600, resource=resource)
        component = self.only_component(
            self.run_tool(self.fixture.member, {"resource_uuid": resource.uuid.hex})
        )
        self.assertEqual(component["status"], Status.EXHAUSTED)
        self.assertEqual(component["remaining"], "-100.00")

    def test_allocation_that_lasts_reports_unused_hours(self):
        resource = self.make_resource("slow", {"gpu_hours": 10000})
        self.report("2026-12-01", 510, resource=resource)
        component = self.only_component(
            self.run_tool(self.fixture.member, {"resource_uuid": resource.uuid.hex})
        )
        self.assertEqual(component["status"], Status.LASTS_TO_END)
        # 10 a day for the 101 days left, 30 April included: 9490 - 1010.
        self.assertEqual(component["projected_unused_at_end"], "8480.00")

    def test_idle_usage_component(self):
        cpu = mp_models.OfferingComponent.objects.create(
            offering=self.offering,
            type="cpu_hours",
            name="CPU hours",
            measured_unit="hours",
            billing_type=BillingTypes.USAGE,
            limit_period=LimitPeriods.MONTH,
        )
        resource = self.make_resource("idle", {"cpu_hours": 100})
        component = self.only_component(
            self.run_tool(self.fixture.member, {"resource_uuid": resource.uuid.hex})
        )
        self.assertEqual(component["type"], cpu.type)
        self.assertEqual(component["status"], Status.IDLE)
        self.assertEqual(component["period_end"], "2027-01-31")

    def test_monthly_limit_counts_the_current_month(self):
        self.gpu.limit_period = LimitPeriods.MONTH
        self.gpu.save()
        component = self.only_component(
            self.run_tool(
                self.fixture.member, {"resource_uuid": self.resource.uuid.hex}
            )
        )
        self.assertEqual(component["used"], "2000.00")
        self.assertEqual(component["period_end"], "2027-01-31")
        # 8000 left at 100 a day outlasts the 11 days to the month's end.
        self.assertEqual(component["status"], Status.LASTS_TO_END)

    def test_rented_component_without_usage_is_left_out(self):
        mp_models.OfferingComponent.objects.create(
            offering=self.offering,
            type="cores",
            name="Cores",
            billing_type=BillingTypes.LIMIT,
        )
        self.resource.limits = {"gpu_hours": 10000, "cores": 4}
        self.resource.save()
        result = self.run_tool(
            self.fixture.member, {"resource_uuid": self.resource.uuid.hex}
        )
        self.assertEqual(
            [c["type"] for c in result["data"]["components"]], ["gpu_hours"]
        )

    def test_inaccessible_resource_is_not_found(self):
        outsider = structure_factories.UserFactory()
        result = self.run_tool(outsider, {"resource_uuid": self.resource.uuid.hex})
        self.assertEqual(result["type"], "error")

    def test_usage_hidden_from_resource_project_only_viewer(self):
        resource_project = mp_models.ResourceProject.objects.create(
            resource=self.resource, name="Project A"
        )
        viewer = structure_factories.UserFactory()
        role = Role.objects.create(
            name="RP",
            content_type=ContentType.objects.get_for_model(mp_models.ResourceProject),
            is_system_role=False,
        )
        add_user(resource_project, viewer, role)
        result = self.run_tool(viewer, {"resource_uuid": self.resource.uuid.hex})
        self.assertEqual(result["type"], "success", result)
        self.assertEqual(result["data"]["components"], [])
        self.assertEqual(result["data"]["restricted_fields"], ["components"])

    def test_project_scope_lists_components(self):
        result = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )
        self.assertEqual(result["data"]["scope"]["type"], "project")
        self.assertEqual(len(result["data"]["components"]), 1)
        self.assertIsNone(result["data"]["credit"])

    # Credit

    def make_credits(self, project_value=Decimal(500), **project_credit):
        customer_credit = invoice_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal(10000)
        )
        credit = invoice_factories.ProjectCreditFactory(
            project=self.fixture.project, value=project_value, **project_credit
        )
        for obj in (customer_credit, credit):
            type(obj).objects.filter(pk=obj.pk).update(
                created=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
            )
        return customer_credit, credit

    def bill(self, invoice, amount, **kwargs):
        return invoice_factories.InvoiceItemFactory(
            invoice=invoice,
            project=self.fixture.project,
            resource=self.resource,
            unit_price=Decimal(amount),
            quantity=1,
            **kwargs,
        )

    def test_project_credit_forecast_from_last_months_draw(self):
        with freeze_time("2026-12-20"):
            self.make_credits(end_date=d("2027-06-01"))
            # Taxed: the ledger moves the balance by the net cost, so the rate
            # must not carry the 20% the items' totals do.
            december = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2026, month=12, tax_percent=20
            )
            self.bill(december, 255)
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=december.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
        result = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )
        credit = result["data"]["credit"]
        self.assertEqual(credit["source"], "project")
        self.assertEqual(credit["balance"], "245.00")
        # 255 drawn over the 51-day window.
        self.assertEqual(credit["daily_rate"], "5.0000")
        self.assertEqual(credit["status"], Status.RUNS_OUT_BEFORE_END)
        self.assertEqual(credit["projected_exhaustion_date"], "2027-03-10")
        # Ending on 1 June it pays through May: 132 days of use left, less
        # the 49 it lasts.
        self.assertEqual(credit["end_date"], "2027-05-31")
        self.assertEqual(credit["margin_days"], 83)
        self.assertFalse(credit["limited_by_organization_credit"])

    def test_month_compensated_twice_counts_once(self):
        # Staff applied December mid-month and the month-end run applied it
        # again: the second apply rolls the first back first.
        with freeze_time("2026-12-20"):
            self.make_credits(end_date=d("2027-06-01"))
            december = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2026, month=12
            )
            self.bill(december, 310)
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=december.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["balance"], "190.00")
        # 310 over the 51-day window, not twice that.
        self.assertEqual(credit["daily_rate"], "6.0784")

    def test_current_month_counts_only_what_has_accrued(self):
        self.make_credits(project_value=Decimal(1000))
        january = invoice_factories.InvoiceFactory(
            customer=self.fixture.customer, year=2027, month=1
        )
        # Booked on the 1st for the whole month, as fixed prices are.
        self.bill(
            january,
            310,
            unit=invoice_models.InvoiceItem.Units.PER_MONTH,
            start=datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
            end=datetime.datetime(2027, 2, 1, tzinfo=datetime.UTC),
        )
        # Usage accrues as it is reported: all of it is to date.
        self.bill(
            january,
            100,
            unit=invoice_models.InvoiceItem.Units.QUANTITY,
            start=datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
            end=datetime.datetime(2027, 2, 1, tzinfo=datetime.UTC),
            details={"plan_period_uuid": "0" * 32},
        )
        credit = self.run_tool(
            self.fixture.member,
            {"project_uuid": self.fixture.project.uuid.hex, "lookback_months": 0},
        )["data"]["credit"]
        # 19.5 of 31 days of the fixed price, plus the usage: 195 + 100.
        self.assertEqual(credit["balance"], "705.00")
        self.assertEqual(credit["daily_rate"], "14.7500")
        # 705 at 14.75 a day lasts 48 days. Counting the whole month's fixed
        # price as drawn read 590 left at 20.50 a day: 29 days.
        self.assertEqual(credit["projected_exhaustion_date"], "2027-03-09")

    def january_credit(self, *items):
        self.make_credits(project_value=Decimal(10000))
        january = invoice_factories.InvoiceFactory(
            customer=self.fixture.customer, year=2027, month=1
        )
        for amount, kwargs in items:
            self.bill(january, amount, **kwargs)
        return self.run_tool(
            self.fixture.member,
            {"project_uuid": self.fixture.project.uuid.hex, "lookback_months": 0},
        )["data"]["credit"]

    def booked(self, start, end, **kwargs):
        return {
            "unit": invoice_models.InvoiceItem.Units.QUANTITY,
            "start": datetime.datetime.fromisoformat(f"{start}T00:00:00+00:00"),
            "end": datetime.datetime.fromisoformat(f"{end}T00:00:00+00:00"),
            **kwargs,
        }

    def test_annual_limit_item_is_drawn_in_full_and_not_extrapolated(self):
        credit = self.january_credit((3100, self.booked("2027-01-01", "2028-01-01")))
        # January's run draws all of it, whatever the date.
        self.assertEqual(credit["balance"], "6900.00")
        # Nothing recurs, so nothing is projected; the renewal is reported.
        self.assertEqual(credit["daily_rate"], "0.0000")
        self.assertEqual(credit["status"], Status.IDLE)
        self.assertEqual(
            credit["next_upfront_charge"],
            {"date": "2028-01-01", "amount": "3100.00", "covered_by_balance": True},
        )

    def test_quarterly_limit_item_is_drawn_in_full_and_not_extrapolated(self):
        credit = self.january_credit((3100, self.booked("2027-01-01", "2027-04-01")))
        self.assertEqual(credit["balance"], "6900.00")
        self.assertEqual(credit["daily_rate"], "0.0000")
        self.assertEqual(credit["next_upfront_charge"]["date"], "2027-04-01")

    def test_prepaid_term_booked_like_billing_is_up_front(self):
        # As the billing code books a prepaid line: from the order to the end
        # of the month, with the details that say it is prepaid.
        now = timezone.now()
        credit = self.january_credit(
            (
                600,
                {
                    "unit": invoice_models.InvoiceItem.Units.QUANTITY,
                    "start": now,
                    "end": core_utils.month_end(now),
                    "details": {ALLOCATION_KEY: True},
                },
            )
        )
        self.assertEqual(credit["balance"], "9400.00")
        self.assertEqual(credit["daily_rate"], "0.0000")
        # It pays until the resource ends.
        self.assertEqual(
            credit["next_upfront_charge"],
            {"date": "2027-05-01", "amount": "600.00", "covered_by_balance": True},
        )

    def closed_january(self, lookback, annual=8000, end="2028-01-01", monthly=31):
        with freeze_time("2027-01-31"):
            self.make_credits(project_value=Decimal(9000))
            january = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2027, month=1
            )
            self.bill(january, annual, **self.booked("2027-01-01", end))
            self.bill(january, monthly, **self.booked("2027-01-01", "2027-02-01"))
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=january.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
            february = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2027, month=2
            )
            self.bill(february, monthly, **self.booked("2027-02-01", "2027-03-01"))
        with freeze_time("2027-02-20 12:00"):
            return self.run_tool(
                self.fixture.member,
                {
                    "project_uuid": self.fixture.project.uuid.hex,
                    "lookback_months": lookback,
                },
            )["data"]["credit"]

    def assert_annual_not_repeated(self, lookback, rate):
        credit = self.closed_january(lookback)
        # 9000 - 8031 drawn in January - 19.5 of 28 days of 31.
        self.assertEqual(credit["balance"], "947.41")
        # Only the 31 a month recurs: January's 31 and February's 21.59 so
        # far, over the window.
        self.assertEqual(credit["daily_rate"], rate)
        self.assertEqual(credit["status"], Status.OPEN_ENDED)
        self.assertEqual(
            credit["next_upfront_charge"],
            {"date": "2028-01-01", "amount": "8000.00", "covered_by_balance": False},
        )

    def test_annual_charge_drawn_last_month_is_not_repeated(self):
        self.assert_annual_not_repeated(1, "1.0312")  # 51 days

    def test_annual_charge_not_repeated_over_a_longer_window(self):
        self.assert_annual_not_repeated(3, "0.4695")  # 112 days

    def test_quarterly_charge_drawn_last_month_is_not_repeated(self):
        credit = self.closed_january(1, annual=3100, end="2027-04-01", monthly=0)
        self.assertEqual(credit["balance"], "5900.00")
        self.assertEqual(credit["status"], Status.IDLE)
        self.assertEqual(credit["next_upfront_charge"]["date"], "2027-04-01")

    def test_capped_month_pays_the_cheaper_recurring_cost_first(self):
        # A 1000 allocation against 200 recurring and an 8000 annual charge:
        # the run draws the 200 first, then 800 of the annual charge.
        with freeze_time("2026-12-31"):
            self.make_credits(project_value=Decimal(1000))
            december = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2026, month=12
            )
            self.bill(december, 200, **self.booked("2026-12-01", "2027-01-01"))
            self.bill(december, 8000, **self.booked("2026-12-01", "2027-12-01"))
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=december.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        # 200 recurring over the 51-day window; split in proportion it would
        # read 24.39.
        self.assertEqual(credit["daily_rate"], "3.9216")

    def test_plan_billing_mode_decides_usage(self):
        # A limit-type component billed as usage by the plan's billing mode:
        # its item carries a plan period and has accrued in full.
        self.gpu.billing_type = BillingTypes.LIMIT
        self.gpu.save()
        plan_component = mp_factories.PlanComponentFactory(component=self.gpu)
        credit = self.january_credit(
            (
                3100,
                self.booked(
                    "2027-01-01",
                    "2027-02-01",
                    plan_component=plan_component,
                    details={"plan_period_uuid": "0" * 32},
                ),
            )
        )
        self.assertEqual(credit["balance"], "6900.00")

    def test_usage_component_billed_as_limit_accrues_over_time(self):
        # The other way round: a usage-type component the plan bills as a
        # limit carries limit periods, not a plan period, on its item and is
        # booked up front.
        self.gpu.billing_type = BillingTypes.USAGE
        self.gpu.save()
        plan_component = mp_factories.PlanComponentFactory(component=self.gpu)
        credit = self.january_credit(
            (
                3100,
                self.booked(
                    "2027-01-01",
                    "2027-02-01",
                    plan_component=plan_component,
                    details={"resource_limit_periods": []},
                ),
            )
        )
        self.assertEqual(credit["balance"], "8050.00")

    def test_allocation_on_mixed_organization_credit_stops_at_its_end(self):
        with freeze_time("2026-12-20"):
            customer_credit = invoice_factories.CustomerCreditFactory(
                customer=self.fixture.customer,
                value=Decimal(6900),
                end_date=d("2027-02-01"),
            )
            with ledger.credit_transaction_type(
                invoice_models.CreditTransaction.Types.TOP_UP
            ):
                customer_credit.value += Decimal(10)
                customer_credit.save()
            project_credit = invoice_factories.ProjectCreditFactory(
                project=self.fixture.project, value=Decimal(2000)
            )
            for obj in (customer_credit, project_credit):
                type(obj).objects.filter(pk=obj.pk).update(
                    created=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
                )
            december = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2026, month=12
            )
            self.bill(december, 102)
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=december.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["balance"], "1898.00")
        # After 31 January the organization has only its 10 prepaid left to
        # fund the allocation with.
        self.assertEqual(credit["end_date"], "2027-01-31")
        self.assertEqual(credit["expiring_at_end"], "1888.00")
        self.assertEqual(credit["projected_unused_at_end"], "1864.00")

    def test_mid_month_project_credit_end_pays_the_month_before(self):
        # Zeroed on 1 April before March is compensated: it pays February.
        _, project_credit = self.make_credits()
        # Saving refuses such a date now, but older rows carry them.
        invoice_models.ProjectCredit.objects.filter(pk=project_credit.pk).update(
            end_date=d("2027-03-15")
        )
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["end_date"], "2027-02-28")

    def test_organization_credit_keeps_prepaid_money_past_its_end_date(self):
        with freeze_time("2026-12-20"):
            customer_credit = invoice_factories.CustomerCreditFactory(
                customer=self.fixture.customer,
                value=Decimal(300),
                end_date=d("2027-02-01"),
            )
            with ledger.credit_transaction_type(
                invoice_models.CreditTransaction.Types.TOP_UP
            ):
                customer_credit.value += Decimal(700)
                customer_credit.save()
            invoice_models.CustomerCredit.objects.filter(pk=customer_credit.pk).update(
                created=datetime.datetime(2026, 6, 1, tzinfo=datetime.UTC)
            )
            december = invoice_factories.InvoiceFactory(
                customer=self.fixture.customer, year=2026, month=12
            )
            self.bill(december, 102)
            MonthlyCompensation(self.fixture.customer).apply_compensations()
            invoice_models.Invoice.objects.filter(pk=december.pk).update(
                state=invoice_models.Invoice.States.CREATED
            )
        credit = self.run_tool(
            self.fixture.owner, {"customer_uuid": self.fixture.customer.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["source"], "organization")
        self.assertEqual(credit["balance"], "898.00")
        # Usage drew the granted 300 first: 198 of it is left to expire.
        self.assertEqual(credit["expiring_at_end"], "198.00")
        # Ending on 1 February it pays January only: 12 days at 2 a day take
        # 24 of it, 174 is lost, and the 700 prepaid runs on, neither "ended"
        # nor counted as unused.
        self.assertEqual(credit["end_date"], "2027-01-31")
        self.assertEqual(credit["status"], Status.OPEN_ENDED)
        self.assertEqual(credit["projected_unused_at_end"], "174.00")
        self.assertEqual(credit["days_until_exhaustion"], 12 + 350)

    def test_minimal_consumption_is_the_floor(self):
        self.make_credits(
            end_date=d("2027-06-01"),
            expected_consumption=Decimal(300),
        )
        result = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )
        credit = result["data"]["credit"]
        self.assertEqual(credit["observed_daily_draw"], "0.0000")
        self.assertEqual(credit["minimal_consumption_per_month"], "300.00")
        self.assertEqual(credit["daily_rate"], "10.0000")
        self.assertEqual(credit["projected_exhaustion_date"], "2027-03-11")

    def test_no_draw_is_idle(self):
        self.make_credits()
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["status"], Status.IDLE)

    def test_organization_credit_needs_a_customer_role(self):
        invoice_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal(1000)
        )
        arguments = {"project_uuid": self.fixture.project.uuid.hex}
        self.assertIsNone(
            self.run_tool(self.fixture.member, arguments)["data"]["credit"]
        )
        credit = self.run_tool(self.fixture.owner, arguments)["data"]["credit"]
        self.assertEqual(credit["source"], "organization")
        self.assertEqual(credit["balance"], "1000.00")

    def test_customer_scope(self):
        invoice_factories.CustomerCreditFactory(
            customer=self.fixture.customer, value=Decimal(1000)
        )
        result = self.run_tool(
            self.fixture.owner, {"customer_uuid": self.fixture.customer.uuid.hex}
        )
        self.assertEqual(result["data"]["scope"]["type"], "customer")
        self.assertEqual(result["data"]["components"], [])
        self.assertEqual(result["data"]["credit"]["source"], "organization")

    def test_project_allocation_limited_by_organization_credit(self):
        customer_credit, _ = self.make_credits()
        invoice_models.CustomerCredit.objects.filter(pk=customer_credit.pk).update(
            value=Decimal(200)
        )
        credit = self.run_tool(
            self.fixture.member, {"project_uuid": self.fixture.project.uuid.hex}
        )["data"]["credit"]
        self.assertEqual(credit["balance"], "200.00")
        self.assertTrue(credit["limited_by_organization_credit"])
