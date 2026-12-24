"""The month's invoice created by an event on one resource bills the customer's
resources as the monthly invoice does: the event is billed on its own."""

import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import test

from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import present
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.tests import factories

from .test_prepaid_limit_change_scenarios import PrepaidScenarioMixin

END = datetime.date(2027, 7, 3)


class InvoiceCreatedByAnOrderTest(PrepaidScenarioMixin, test.APITestCase):
    def _items(self, resource, year, month):
        return invoices_models.InvoiceItem.objects.filter(
            resource=resource, invoice__year=year, invoice__month=month
        )

    def _new_resource(self, **kwargs):
        return factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            end_date=END,
            **kwargs,
        )

    def test_a_purchase_creating_the_invoice_does_not_charge_another_prepaid_term(
        self,
    ):
        with freeze_time("2026-11-26"):
            self._make_resource(60, END, keep_purchase=True)
        first = self.resource
        # 60 TB x 2.56 x (7 + 7/30) months
        self.assertEqual(
            sum(item.total for item in self._items(first, 2026, 11)),
            Decimal("1111.04"),
        )

        with freeze_time("2026-12-01"):
            # No December invoice yet: this purchase creates it.
            self.assertFalse(
                invoices_models.Invoice.objects.filter(
                    customer=self.offering.customer, year=2026, month=12
                ).exists()
            )
            second = self._new_resource(limits={"storage": 60})
            second.set_state_ok()
            second.save()

        self.assertFalse(self._items(first, 2026, 12).exists())
        # The purchase itself is charged once: 60 TB x 2.56 x (7 + 2/30) months.
        self.assertEqual(
            [item.total for item in self._items(second, 2026, 12)],
            [Decimal("1085.44")],
        )

    def _add_component(self, billing_type, type, price, **kwargs):
        factories.PlanComponentFactory(
            plan=self.plan,
            component=factories.OfferingComponentFactory(
                offering=self.offering, billing_type=billing_type, type=type
            ),
            price=Decimal(price),
            **kwargs,
        )

    def test_a_plan_switch_creating_the_invoice_charges_only_its_resource(self):
        # A plan switch creates the invoice before it reaches _register; this
        # checks _register itself creating it.
        with freeze_time("2026-11-26"):
            self._make_resource(60, END, keep_purchase=True)
        self._add_component(BillingTypes.ON_PLAN_SWITCH, "switch", "50")
        first = self.resource
        with freeze_time("2026-11-26"):
            second = self._new_resource(limits={"storage": 10})
            second.set_state_ok()
            second.save()

        with freeze_time("2026-12-01"):
            MarketplaceBillingService._register(second, order_type=OrderTypes.UPDATE)

        self.assertFalse(self._items(first, 2026, 12).exists())
        switch_charges = self._items(second, 2026, 12).filter(
            plan_component__component__type="switch"
        )
        self.assertEqual([item.total for item in switch_charges], [Decimal("50.00")])

    def test_an_invoice_created_mid_month_bills_the_others_from_the_first(self):
        with freeze_time("2026-11-26"):
            self._make_resource(60, END, keep_purchase=True)
        self._add_component(BillingTypes.FIXED, "support", "31", amount=1)
        first = self.resource

        with freeze_time("2026-12-15 10:00"):
            second = self._new_resource(limits={"storage": 10})
            second.set_state_ok()
            second.save()

        support = self._items(first, 2026, 12).get(
            plan_component__component__type="support"
        )
        self.assertEqual(support.start.date(), datetime.date(2026, 12, 1))
        self.assertEqual(support.end.date(), datetime.date(2026, 12, 31))
        self.assertFalse(
            self._items(first, 2026, 12)
            .filter(plan_component__component__type="storage")
            .exists()
        )

    def test_a_limit_change_on_a_terminated_prepaid_resource_is_not_billed(self):
        def items():
            return list(
                invoices_models.InvoiceItem.objects.filter(resource=self.resource)
                .order_by("pk")
                .values_list("pk", "quantity", "unit_price", "start", "end")
            )

        # In the month of the termination and in a later one.
        for moment in ("2026-11-25", "2026-12-15"):
            with self.subTest(moment=moment):
                with freeze_time("2026-11-10"):
                    self._make_resource(60, END, keep_purchase=True)
                with freeze_time("2026-11-20"):
                    self.resource.set_state_terminating()
                    self.resource.save()
                    self.resource.set_state_terminated()
                    self.resource.save()
                before = items()
                with freeze_time(moment):
                    self.resource.refresh_from_db()
                    self.resource.limits = {"storage": 100}
                    self.resource.save()
                self.assertEqual(items(), before)


class LimitChangeCreatingTheInvoiceTest(test.APITestCase):
    """A limit change that creates the month's invoice bills the resource as if
    the monthly invoice had been there: the old limits until the change."""

    def _resource(self, limit_period):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        component = factories.OfferingComponentFactory(
            offering=offering,
            billing_type=BillingTypes.LIMIT,
            limit_period=limit_period,
            type="cpu",
        )
        plan = factories.PlanFactory(
            offering=offering, unit=models.Plan.Units.PER_MONTH, unit_price=0
        )
        factories.PlanComponentFactory(
            plan=plan, component=component, price=Decimal("31")
        )
        with freeze_time("2026-11-10"):
            resource = factories.ResourceFactory(
                offering=offering,
                plan=plan,
                project=present(offering.customer).projects.create(name="project"),
                limits={"cpu": 10},
            )
            resource.set_state_ok()
            resource.save()
        return resource

    def _terminated(self, limit_period):
        resource = self._resource(limit_period)
        with freeze_time("2026-11-20"):
            resource.set_state_terminating()
            resource.save()
            resource.set_state_terminated()
            resource.save()
        return resource

    def _raise_and_bill(self, resource, moment, monthly_invoice_first):
        if monthly_invoice_first:
            with freeze_time(core_utils.month_start(moment)):
                MarketplaceBillingService.get_or_create_invoice(
                    resource.project.customer, core_utils.month_start(moment)
                )
        with freeze_time(moment):
            resource.refresh_from_db()
            resource.limits = {"cpu": 60}
            resource.save()
        return sum(
            item.total
            for item in invoices_models.InvoiceItem.objects.filter(
                resource=resource,
                invoice__year=moment.year,
                invoice__month=moment.month,
            )
        )

    def _check(self, limit_period, moment, expected, terminated=False):
        for monthly_invoice_first in (True, False):
            with self.subTest(monthly_invoice_first=monthly_invoice_first):
                if terminated:
                    resource = self._terminated(limit_period)
                else:
                    resource = self._resource(limit_period)
                self.assertEqual(
                    self._raise_and_bill(resource, moment, monthly_invoice_first),
                    expected,
                )

    def test_monthly_limit(self):
        # 10 x 31 / 31 x 14 days + 60 x 31 / 31 x 17 days
        self._check(
            LimitPeriods.MONTH,
            datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.UTC),
            Decimal("1160.00"),
        )

    def test_quarterly_limit_in_the_quarters_first_month(self):
        self._check(
            LimitPeriods.QUARTERLY,
            datetime.datetime(2027, 1, 15, 12, tzinfo=datetime.UTC),
            Decimal("1618.89"),
        )

    def test_a_limit_change_on_a_terminated_resource_is_not_billed_whoever_creates_the_invoice(
        self,
    ):
        # A backend sync can still write limits after termination. That save
        # bills nothing, whether or not the month's invoice is already there.
        moment = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.UTC)
        self._check(LimitPeriods.MONTH, moment, 0, terminated=True)

    def _all_items(self, resource):
        return list(
            invoices_models.InvoiceItem.objects.filter(resource=resource)
            .order_by("pk")
            .values_list("pk", "quantity", "unit_price", "start", "end")
        )

    def test_a_limit_change_in_the_termination_month_is_not_billed(self):
        resource = self._terminated(LimitPeriods.MONTH)
        before = self._all_items(resource)
        with freeze_time("2026-11-25"):
            resource.refresh_from_db()
            resource.limits = {"cpu": 60}
            resource.save()
        self.assertEqual(self._all_items(resource), before)

    def test_a_plan_change_on_a_terminated_resource_is_not_billed(self):
        resource = self._terminated(LimitPeriods.MONTH)
        old_plan = resource.plan
        new_plan = factories.PlanFactory(
            offering=resource.offering, unit=models.Plan.Units.PER_MONTH
        )
        before = self._all_items(resource)
        for moment, plan in (("2026-11-25", new_plan), ("2026-12-15", old_plan)):
            with self.subTest(moment=moment), freeze_time(moment):
                resource.refresh_from_db()
                resource.plan = plan
                resource.save()
                self.assertEqual(self._all_items(resource), before)


class PlanSwitchCreatingTheInvoiceTest(test.APITestCase):
    """A plan switch that creates the month's invoice bills the resource as if
    the monthly invoice had been there: the old plan and limits until the
    switch, the new ones from it."""

    MOMENT = datetime.datetime(2026, 12, 15, 12, tzinfo=datetime.UTC)

    def _plan(self, offering, cpu_price, support_price):
        plan = factories.PlanFactory(
            offering=offering, unit=models.Plan.Units.PER_MONTH, unit_price=0
        )
        factories.PlanComponentFactory(
            plan=plan, component=self.cpu, price=Decimal(cpu_price)
        )
        factories.PlanComponentFactory(
            plan=plan, component=self.support, price=Decimal(support_price), amount=1
        )
        return plan

    def _setup(self):
        offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        self.cpu = factories.OfferingComponentFactory(
            offering=offering,
            billing_type=BillingTypes.LIMIT,
            limit_period=LimitPeriods.MONTH,
            type="cpu",
        )
        self.support = factories.OfferingComponentFactory(
            offering=offering, billing_type=BillingTypes.FIXED, type="support"
        )
        self.old_plan = self._plan(offering, "31", "31")
        self.new_plan = self._plan(offering, "62", "93")
        project = present(offering.customer).projects.create(name="project")
        with freeze_time("2026-11-10"):
            resource, other = (
                factories.ResourceFactory(
                    offering=offering,
                    plan=self.old_plan,
                    project=project,
                    limits={"cpu": 10},
                )
                for _ in range(2)
            )
            for each in (resource, other):
                each.set_state_ok()
                each.save()
        return resource, other

    def _items(self, resource):
        return sorted(
            (
                present(item.plan_component).plan_id == self.new_plan.pk,
                present(present(item.plan_component).component).type,
                item.start,
                item.end,
                item.total,
            )
            for item in invoices_models.InvoiceItem.objects.filter(
                resource=resource,
                invoice__year=self.MOMENT.year,
                invoice__month=self.MOMENT.month,
            )
        )

    def _switch_and_bill(self, monthly_invoice_first, limits, update_fields=None):
        resource, other = self._setup()
        if monthly_invoice_first:
            month_start = core_utils.month_start(self.MOMENT)
            with freeze_time(month_start):
                MarketplaceBillingService.get_or_create_invoice(
                    resource.project.customer, month_start
                )
        with freeze_time(self.MOMENT):
            resource.refresh_from_db()
            resource.plan = self.new_plan
            resource.limits = limits
            resource.save(update_fields=update_fields)
        return self._items(resource), self._items(other)

    def _check(self, limits, expected, update_fields=None):
        by_monthly_task = self._switch_and_bill(True, limits, update_fields)
        by_the_switch = self._switch_and_bill(False, limits, update_fields)
        self.assertEqual(by_the_switch, by_monthly_task)
        self.assertEqual(sum(item[-1] for item in by_the_switch[0]), expected)

    def test_a_plan_switch(self):
        # A monthly limit is charged in full on each plan; the support is
        # prorated. Old plan until the 15th, 12:00: 10 cpu x 31 + 0.49 x 31
        # support. New plan from then: 10 cpu x 62 + 0.55 x 93 support.
        self._check({"cpu": 10}, Decimal("996.34"))

    def test_a_plan_switch_with_a_limit_change(self):
        # The old plan at the old 10 cpu, as above; the new one at 60 cpu:
        # 310 + 15.19 + 60 x 62 + 51.15.
        self._check({"cpu": 60}, Decimal("4096.34"))

    def test_limits_the_save_does_not_write_are_not_the_old_ones(self):
        # The instance holds 60 cpu but the save writes only the plan: the
        # old plan is billed at the stored 10 cpu.
        self._check({"cpu": 60}, Decimal("4096.34"), update_fields=["plan"])
