"""The month's invoice created by one resource's order bills the customer's
other resources as the monthly invoice does: the order is not theirs."""

import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.marketplace.enums import BillingTypes, OrderTypes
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
        # Today a plan switch reaches _register after _terminate has created
        # the invoice; this checks _register itself creating it.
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
