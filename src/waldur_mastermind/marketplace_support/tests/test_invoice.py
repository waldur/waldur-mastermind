import datetime
from decimal import Decimal
from typing import cast

import pytest
from ddt import data, ddt
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import present
from waldur_core.core.utils import month_end
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.invoices.tasks import create_monthly_invoices
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import BillingTypes, OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.support import models as support_models
from waldur_mastermind.support.tests import factories as support_factories

from . import fixtures


@pytest.mark.override_config(
    WALDUR_SUPPORT_ENABLED=True, WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE="basic"
)
@freeze_time("2018-01-01")
class InvoicesBaseTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.SupportFixture()
        self.order = self.fixture.order
        self.order.set_state_executing()
        self.order.save()
        support_factories.IssueStatusFactory(
            name="done", type=support_models.IssueStatus.Types.RESOLVED
        )
        support_factories.IssueStatusFactory(
            name="canceled", type=support_models.IssueStatus.Types.CANCELED
        )

    def order_process(self, order: marketplace_models.Order):
        orders_utils.process_order(order, self.fixture.staff)

        order.refresh_from_db()
        self.assertIsNotNone(order.resource.scope, order.error_message)
        self.issue = cast(support_models.Issue, order.resource.scope)
        self.issue.set_resolved()
        order.resource.refresh_from_db()

    def get_invoice(self):
        date = datetime.date.today()
        return invoices_models.Invoice.objects.get(
            customer=self.fixture.customer,
            month=date.month,
            year=date.year,
        )


class InvoicesTest(InvoicesBaseTest):
    def test_create_invoice(self):
        self.order_process(self.order)
        invoice = self.get_invoice()
        self.assertEqual(invoice.total, self.fixture.plan.unit_price)
        self.assertEqual(invoice.items.count(), 2)
        self.assertTrue(
            invoice.items.filter(
                details__plan_component_id=self.fixture.plan_component_cpu.id
            ).exists()
        )
        self.assertTrue(
            invoice.items.filter(
                details__plan_component_id=self.fixture.plan_component_ram.id
            ).exists()
        )

    def test_amount_is_multiplied_by_price(self):
        # Arrange
        self.fixture.plan_component_cpu.amount = 0
        self.fixture.plan_component_ram.amount = 0

        self.fixture.plan_component_cpu.save()
        self.fixture.plan_component_ram.save()

        # Act
        self.order_process(self.order)

        invoice = self.get_invoice()
        self.assertEqual(invoice.total, 0)

    def test_update_invoice_if_added_new_offering(self):
        self.order_process(self.order)
        self.order_process(self.fixture.new_order)

        invoice = self.get_invoice()
        self.assertEqual(invoice.total, self.fixture.plan.unit_price * 2)

    def test_terminate_offering(self):
        self.order_process(self.order)
        self.order.resource.set_state_terminating()
        self.order.resource.save()
        self.order.resource.set_state_terminated()
        self.order.resource.save()

        for item in invoices_models.InvoiceItem.objects.filter(
            resource=self.order.resource
        ):
            self.assertEqual(item.end, timezone.now())

    def test_switch_plan_resource(self):
        self.order_process(self.order)

        with freeze_time("2018-01-15"):
            resource = self.order.resource
            resource.plan = self.fixture.new_plan
            resource.save()

            new_start = datetime.datetime.now()
            end = month_end(new_start)

            old_items = invoices_models.InvoiceItem.objects.filter(
                project=resource.project,
                end=new_start,
            )

            unit_price = 0
            self.assertEqual(old_items.count(), self.fixture.plan.components.count())

            for i in old_items:
                self.assertTrue(self.fixture.plan.name in i.name)
                unit_price += i.unit_price

            self.assertEqual(unit_price, self.fixture.plan.unit_price)

            new_items = invoices_models.InvoiceItem.objects.filter(
                project=resource.project,
                start=new_start,
                end=end,
            )

            unit_price = 0
            self.assertEqual(new_items.count(), 2)

            for i in new_items:
                self.assertTrue(self.fixture.new_plan.name in i.name)
                unit_price += i.unit_price

            self.assertEqual(unit_price, self.fixture.new_plan.unit_price)

    def test_invoice_item_should_include_service_provider_info(self):
        self.order_process(self.order)
        invoice = self.get_invoice()
        details = invoice.items.first().details
        self.assertTrue("service_provider_name" in details.keys())
        self.assertEqual(
            details["service_provider_name"], present(self.order.offering.customer).name
        )
        self.assertTrue("service_provider_uuid" in details.keys())
        self.assertEqual(
            details["service_provider_uuid"], self.fixture.service_provider.uuid.hex
        )


@ddt
class UsagesTest(InvoicesBaseTest):
    def setUp(self):
        super().setUp()
        self.fixture.offering_component_cpu.billing_type = BillingTypes.USAGE
        self.fixture.offering_component_cpu.save()
        self.fixture.update_plan_prices()

        self.order_process(self.order)

        # We get new resource because self.order.resource.refresh_from_db() updates tracker.changed()
        self.resource = marketplace_models.Resource.objects.get(
            pk=self.order.resource.pk
        )
        self.invoice = self.get_invoice()

    @freeze_time("2018-01-15")
    def test_invoice_price_includes_fixed_and_usage_components(self):
        self.assertEqual(self.invoice.price, self.fixture.plan.unit_price)
        self._create_usage(usage=10)

        self.invoice.refresh_from_db()
        expected = (
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
            + self.fixture.plan_component_cpu.price * 10
        )
        self.assertEqual(self.invoice.price, expected)

    def test_recurring_usage(self):
        self.fixture.offering_component_ram.delete()

        with freeze_time("2018-01-15"):
            self._create_usage(usage=10, missing_usage_policy="reuse")

        with freeze_time("2018-02-01"):
            create_monthly_invoices()
            invoice = invoices_models.Invoice.objects.get(
                customer=self.fixture.customer, month=2, year=2018
            )
            self.assertEqual(marketplace_models.ComponentUsage.objects.count(), 2)
            self.assertEqual(invoice.price, self.fixture.plan_component_cpu.price * 10)

    @freeze_time("2018-01-15")
    def test_new_usage_override_old_usage(self):
        self.assertEqual(self.invoice.price, self.fixture.plan.unit_price)
        usage = self._create_usage(usage=10)
        self.invoice.refresh_from_db()
        expected = (
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
            + self.fixture.plan_component_cpu.price * 10
        )
        self.assertEqual(self.invoice.price, expected)
        usage.usage = 15
        usage.save()

        self.invoice.refresh_from_db()
        expected = (
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
            + self.fixture.plan_component_cpu.price * 15
        )
        self.assertEqual(self.invoice.price, expected)

    @freeze_time("2018-01-15")
    def test_case_when_usage_is_reported_for_new_plan(self):
        self.assertEqual(self.invoice.items.count(), 1)
        self.assertEqual(self.invoice.price, self.fixture.plan.unit_price)
        self._switch_plan()
        self.assertEqual(self.invoice.items.count(), 2)
        fixed_price = (
            Decimal(self.fixture.plan.unit_price) * quantize_price(Decimal(15 / 31.0))
        ) + (
            Decimal(self.fixture.new_plan.unit_price)
            * quantize_price(Decimal(17 / 31.0))
        )
        self.assertEqual(self.invoice.price, fixed_price)
        self._create_usage(usage=10)

        self.invoice.refresh_from_db()
        self.assertEqual(
            self.invoice.price,
            fixed_price + self.fixture.new_plan_component_cpu.price * 10,
        )

    @freeze_time("2018-01-15")
    def test_case_when_usage_is_reported_for_switched_plan(self):
        self.assertEqual(self.invoice.price, self.fixture.plan.unit_price)
        self._switch_plan()
        fixed_price = (
            Decimal(self.fixture.plan.unit_price) * quantize_price(Decimal(15 / 31.0))
        ) + (
            Decimal(self.fixture.new_plan.unit_price)
            * quantize_price(Decimal(17 / 31.0))
        )
        self.assertEqual(self.invoice.price, fixed_price)
        self._create_usage(datetime.date(2018, 1, 10), usage=10)

        self.invoice.refresh_from_db()
        self.assertEqual(
            self.invoice.price, fixed_price + self.fixture.plan_component_cpu.price * 10
        )

    @freeze_time("2018-01-15")
    @data(5, 10, 20)
    def test_update_usage_component_amount(self, new_amount):
        self.assertEqual(self.invoice.price, self.fixture.plan.unit_price)
        component_usage = self._create_usage(usage=10)
        component_usage.usage = new_amount
        component_usage.save()

        self.invoice.refresh_from_db()
        self.assertEqual(
            self.invoice.price,
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
            + self.fixture.plan_component_cpu.price * new_amount,
        )

    def test_invoice_item_name_includes_component_name(self):
        self._create_usage(usage=10)
        invoice_item_name = self.invoice.items.last().name
        self.assertTrue(self.fixture.offering_component_cpu.name in invoice_item_name)

    def test_invoice_item_name_includes_resource_name(self):
        self._create_usage(usage=10)
        invoice_item_name = self.invoice.items.last().name
        self.assertTrue(self.resource.name in invoice_item_name)

    def _switch_plan(self):
        marketplace_factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
            plan=self.fixture.new_plan,
        )
        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.UPDATE
        )
        self.invoice.refresh_from_db()

    def _create_usage(self, date=None, **kwargs):
        date = date or datetime.date.today()
        plan_period = resources_utils.get_plan_period(self.resource, date)
        option = dict(
            resource=self.resource,
            component=self.fixture.offering_component_cpu,
            usage=10,
            date=date,
            billing_period=core_utils.month_start(date),
            plan_period=plan_period,
        )
        option.update(kwargs)
        return marketplace_models.ComponentUsage.objects.create(**option)


class OneTimeTest(InvoicesBaseTest):
    def setUp(self):
        super().setUp()
        self.fixture.offering_component_cpu.billing_type = BillingTypes.ONE_TIME
        self.fixture.offering_component_cpu.save()
        self.fixture.update_plan_prices()

        self.order_process(self.order)
        self.resource = self.order.resource
        self.invoice = self.get_invoice()

    @freeze_time("2018-01-01")
    def test_calculate_one_time_component_if_resource_started_in_current_period(self):
        self.invoice.refresh_from_db()
        expected = (
            self.fixture.plan_component_cpu.price
            * self.fixture.plan_component_cpu.amount
            + self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
        )
        self.assertEqual(self.invoice.price, expected)

    @freeze_time("2018-02-01")
    def test_do_not_calculate_one_time_component_if_resource_started_not_in_current_period(
        self,
    ):
        MarketplaceBillingService._register(self.resource)
        self.invoice = self.get_invoice()
        expected = (
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
        )
        self.assertEqual(self.invoice.price, expected)


class OnPlanSwitchTest(InvoicesBaseTest):
    def setUp(self):
        super().setUp()
        self.fixture.offering_component_cpu.billing_type = BillingTypes.ON_PLAN_SWITCH
        self.fixture.offering_component_cpu.save()
        self.fixture.update_plan_prices()

        self.order_process(self.order)
        self.resource = self.order.resource
        self.invoice = self.get_invoice()

    @freeze_time("2018-02-01")
    def test_do_not_calculate_on_plan_switch_component_if_resource_started_not_in_current_period(
        self,
    ):
        MarketplaceBillingService._register(self.resource)
        self.invoice = self.get_invoice()
        expected = (
            self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
        )
        self.assertEqual(self.invoice.price, expected)

    @freeze_time("2018-03-01")
    def test_calculate_on_plan_switch_component_if_plan_has_been_switched_in_current_period(
        self,
    ):
        order = marketplace_factories.OrderFactory(
            type=OrderTypes.UPDATE,
            resource=self.resource,
            plan=self.fixture.plan,
        )
        order.set_state_executing()
        order.complete()
        order.save()
        MarketplaceBillingService._register(
            self.resource,
            timezone.now(),
            order_type=OrderTypes.UPDATE,
        )
        self.invoice = self.get_invoice()
        expected = (
            self.fixture.plan_component_cpu.price
            * self.fixture.plan_component_cpu.amount
            + self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
        )
        self.assertEqual(self.invoice.price, expected)


class LimitInvoiceTest(InvoicesBaseTest):
    def setUp(self):
        super().setUp()
        self.fixture.offering_component_cpu.billing_type = BillingTypes.LIMIT
        self.fixture.offering_component_cpu.save()
        self.fixture.update_plan_prices()
        self.order.limits = {self.fixture.offering_component_cpu.type: 16}
        self.order.save()

    def test_charge_is_based_on_limit(self):
        self.order_process(self.order)
        self.resource = self.order.resource
        self.invoice = self.get_invoice()
        expected = (
            self.fixture.plan_component_cpu.price * 16
            + self.fixture.plan_component_ram.price
            * self.fixture.plan_component_ram.amount
        )
        self.assertEqual(self.invoice.price, expected)
