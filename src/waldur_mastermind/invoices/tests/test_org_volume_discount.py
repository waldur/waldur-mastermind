"""Organization-aggregated volume discounts.

Volume discounts are computed on the total billed quantity of one offering
component, summed across every resource of that offering in the customer's
invoice, and distributed back as paired negative line items. These tests build
the invoice items directly and exercise the finalization pass in isolation.
"""

from decimal import Decimal

from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing_limit import LimitPeriodProcessor
from waldur_mastermind.invoices.tests import factories as invoice_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BillingModes,
    BillingTypes,
    DiscountAggregations,
    LimitPeriods,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures


@freeze_time("2024-01-15")
class OrgAggregatedVolumeDiscountTest(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.offering = marketplace_factories.OfferingFactory(customer=self.customer)
        self.offering_component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="ram",
            name="RAM",
            billing_type=BillingTypes.USAGE,
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.plan_component = marketplace_factories.PlanComponentFactory(
            plan=self.plan,
            component=self.offering_component,
            price=Decimal("10"),
        )
        self.invoice = invoice_factories.InvoiceFactory(customer=self.customer)

    def _add_resource_item(self, usage, project=None, plan_component=None):
        plan_component = plan_component or self.plan_component
        project = project or structure_factories.ProjectFactory(customer=self.customer)
        resource = marketplace_factories.ResourceFactory(
            offering=present(plan_component.component).offering,
            plan=plan_component.plan,
            project=project,
        )
        now = timezone.now()
        return invoices_models.InvoiceItem.objects.create(
            invoice=self.invoice,
            resource=resource,
            plan_component=plan_component,
            project=project,
            unit_price=plan_component.price,
            quantity=Decimal(usage),
            unit=invoices_models.InvoiceItem.Units.QUANTITY,
            start=now,
            end=now,
            details={
                "offering_component_type": present(plan_component.component).type,
                billing_discount.DISCOUNT_USAGE_KEY: float(usage),
            },
        )

    def _discount_items(self):
        return invoices_models.InvoiceItem.objects.filter(
            invoice=self.invoice, details__is_discount=True
        )

    def test_usage_is_summed_across_projects_to_cross_the_tier(self):
        # Threshold 10; neither resource alone reaches it, together they do.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.save()
        item_a = self._add_resource_item(usage=6)
        item_b = self._add_resource_item(usage=6)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 2)
        for item in discounts:
            self.assertEqual(item.details["aggregated_usage"], 12.0)
            self.assertEqual(item.details["discount_percent"], 20.0)

        # Each discount is 20% of its own resource's line charge -> attribution
        # is preserved per project.
        discount_a = discounts.get(resource=item_a.resource)
        discount_b = discounts.get(resource=item_b.resource)
        self.assertEqual(
            discount_a.unit_price,
            -(item_a.unit_price * item_a.quantity * Decimal("0.20")),
        )
        self.assertEqual(
            discount_b.unit_price,
            -(item_b.unit_price * item_b.quantity * Decimal("0.20")),
        )
        self.assertEqual(discount_a.project, item_a.project)

    def test_no_discount_when_aggregate_below_threshold(self):
        self.plan_component.discount_formula = "20 if usage >= 100 else 0"
        self.plan_component.save()
        self._add_resource_item(usage=6)
        self._add_resource_item(usage=6)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        self.assertEqual(self._discount_items().count(), 0)

    def test_different_offerings_are_not_aggregated_together(self):
        # Same component type "ram" on a second, separate offering. With
        # "same offering only" grouping, the two resources never combine.
        self.plan_component.discount_formula = "50 if usage >= 10 else 0"
        self.plan_component.save()

        other_offering = marketplace_factories.OfferingFactory(customer=self.customer)
        other_component = marketplace_factories.OfferingComponentFactory(
            offering=other_offering,
            type="ram",
            name="RAM",
            billing_type=BillingTypes.USAGE,
        )
        other_plan = marketplace_factories.PlanFactory(offering=other_offering)
        other_plan_component = marketplace_factories.PlanComponentFactory(
            plan=other_plan,
            component=other_component,
            price=Decimal("10"),
            discount_formula="50 if usage >= 10 else 0",
        )

        self._add_resource_item(usage=6)
        self._add_resource_item(usage=6, plan_component=other_plan_component)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        # 6 per offering, each below its own threshold of 10.
        self.assertEqual(self._discount_items().count(), 0)

    def test_invoice_price_is_reduced_for_downstream_steps(self):
        # The pass runs before compensation and affiliate accrual, so the
        # post-discount invoice.price is what those steps see.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.save()
        self._add_resource_item(usage=12)  # gross = 10 * 12 = 120

        gross = self.invoice.price
        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        net = invoices_models.Invoice.objects.get(pk=self.invoice.pk).price

        self.assertEqual(gross, Decimal("120"))
        self.assertEqual(net, Decimal("96"))  # 120 - 20% = 96

    def test_per_resource_scope_does_not_sum_across_resources(self):
        # Threshold 10, per-resource scope: two resources of 6 each stay below
        # the threshold individually, so neither is discounted — unlike the
        # aggregated scope where 6 + 6 = 12 would cross it.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.discount_aggregation = DiscountAggregations.PER_RESOURCE
        self.plan_component.save()
        self._add_resource_item(usage=6)
        self._add_resource_item(usage=6)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        self.assertEqual(self._discount_items().count(), 0)

    def test_per_resource_scope_uses_only_the_single_resource_usage(self):
        # One resource of 12 crosses the threshold on its own; a sibling of 6
        # does not and must be left undiscounted under the per-resource scope.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.discount_aggregation = DiscountAggregations.PER_RESOURCE
        self.plan_component.save()
        big = self._add_resource_item(usage=12)
        small = self._add_resource_item(usage=6)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 1)
        discount = discounts.get()
        self.assertEqual(discount.resource, big.resource)
        self.assertEqual(discount.details["aggregated_usage"], 12.0)
        self.assertFalse(discounts.filter(resource=small.resource).exists())

    def _add_second_plan_component(self, **kwargs):
        """Second plan of the same offering, sharing the offering component."""
        other_plan = marketplace_factories.PlanFactory(offering=self.offering)
        return marketplace_factories.PlanComponentFactory(
            plan=other_plan,
            component=self.offering_component,
            price=Decimal("10"),
            **kwargs,
        )

    def test_plan_without_discount_does_not_inherit_another_plans_formula(self):
        # Discount configured only on plan A; the resource billed under plan B
        # crosses the threshold but must stay undiscounted.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.save()
        other_plan_component = self._add_second_plan_component()

        discounted = self._add_resource_item(usage=12)
        undiscounted = self._add_resource_item(
            usage=12, plan_component=other_plan_component
        )

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 1)
        self.assertEqual(discounts.get().resource, discounted.resource)
        self.assertFalse(discounts.filter(resource=undiscounted.resource).exists())

    def test_each_plan_is_discounted_by_its_own_formula(self):
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.save()
        other_plan_component = self._add_second_plan_component(
            discount_formula="50 if usage >= 10 else 0"
        )

        item_a = self._add_resource_item(usage=12)
        item_b = self._add_resource_item(usage=12, plan_component=other_plan_component)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 2)
        self.assertEqual(
            discounts.get(resource=item_a.resource).details["discount_percent"], 20.0
        )
        self.assertEqual(
            discounts.get(resource=item_b.resource).details["discount_percent"], 50.0
        )

    def test_aggregation_scope_is_resolved_per_plan(self):
        # Plan A: per-resource — two resources of 6 each stay below the
        # threshold individually. Plan B: per-customer — two resources of 6
        # each cross it together. Plan A's usage must not leak into plan B's
        # aggregate and vice versa.
        self.plan_component.discount_formula = "20 if usage >= 10 else 0"
        self.plan_component.discount_aggregation = DiscountAggregations.PER_RESOURCE
        self.plan_component.save()
        other_plan_component = self._add_second_plan_component(
            discount_formula="50 if usage >= 10 else 0",
            discount_aggregation=DiscountAggregations.PER_CUSTOMER,
        )

        self._add_resource_item(usage=6)
        self._add_resource_item(usage=6)
        item_b1 = self._add_resource_item(usage=6, plan_component=other_plan_component)
        item_b2 = self._add_resource_item(usage=6, plan_component=other_plan_component)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 2)
        self.assertEqual(
            {discount.resource for discount in discounts},
            {item_b1.resource, item_b2.resource},
        )
        for discount in discounts:
            self.assertEqual(discount.details["discount_percent"], 50.0)
            self.assertEqual(discount.details["aggregated_usage"], 12.0)


@freeze_time("2024-01-15")
class TotalLimitVolumeDiscountTest(test.APITestCase):
    """TOTAL-period limit components are billed as incremental delta items.

    Every delta item must carry the signed limit change in ``discount_usage``
    so tier formulas evaluate on what the month bought, net of decreases. A
    decrease is refunded at the discount the capacity it gives back was
    charged at.
    """

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        self.project = structure_factories.ProjectFactory(customer=self.customer)
        self.offering = marketplace_factories.OfferingFactory(customer=self.customer)
        self.offering_component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type="storage",
            name="Storage",
            billing_type=BillingTypes.LIMIT,
            limit_period=LimitPeriods.TOTAL,
        )
        self.plan = marketplace_factories.PlanFactory(offering=self.offering)
        self.plan_component = marketplace_factories.PlanComponentFactory(
            plan=self.plan,
            component=self.offering_component,
            price=Decimal("10"),
            discount_formula="20 if usage >= 100 else 0",
            discount_aggregation=DiscountAggregations.PER_RESOURCE,
        )
        self.invoice = invoice_factories.InvoiceFactory(customer=self.customer)
        self.resource = marketplace_factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            state=ResourceStates.OK,
            limits={"storage": 50},
        )
        # The scenarios drive billing explicitly through LimitPeriodProcessor;
        # drop anything signal handlers may have produced along the way.
        invoices_models.InvoiceItem.objects.all().delete()

    def _bill_creation(self):
        now = timezone.now()
        LimitPeriodProcessor.process_creation(
            self.resource,
            self.plan_component,
            self.invoice,
            now,
            now,
            OrderTypes.CREATE,
        )

    def _set_limit(self, new_limit):
        # Queryset update: saving the model would fire limit-change billing
        # handlers, and these scenarios drive billing explicitly.
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            limits={"storage": new_limit}
        )
        self.resource.refresh_from_db()

    def _update_limit(self, new_limit):
        self._set_limit(new_limit)
        LimitPeriodProcessor.process_update(
            self.resource, self.invoice, "storage", new_limit
        )

    def _main_items(self):
        # has_key: excluding on details__is_discount=True would also drop rows
        # where the key is absent (JSON NULL), i.e. every main item.
        return invoices_models.InvoiceItem.objects.filter(invoice=self.invoice).exclude(
            details__has_key="is_discount"
        )

    def _discount_items(self):
        return invoices_models.InvoiceItem.objects.filter(
            invoice=self.invoice, details__is_discount=True
        )

    def test_limit_increase_crosses_the_tier(self):
        self._bill_creation()
        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        self.assertEqual(self._discount_items().count(), 0)

        self._update_limit(150)

        increment = self._main_items().get(quantity=100)
        self.assertEqual(increment.details[billing_discount.DISCOUNT_USAGE_KEY], 100.0)

        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        discounts = self._discount_items()
        # One discount line per positive charge item, both computed at the
        # 150-based tier percentage.
        self.assertEqual(discounts.count(), 2)
        for item in discounts:
            self.assertEqual(item.details["aggregated_usage"], 150.0)
            self.assertEqual(item.details["discount_percent"], 20.0)
        total_discount = sum(-item.unit_price for item in discounts)
        self.assertEqual(total_discount, Decimal("10") * 150 * Decimal("0.20"))

    def test_limit_decrease_below_tier_removes_discount(self):
        self._set_limit(150)
        self._bill_creation()
        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        self.assertEqual(self._discount_items().count(), 1)

        self._update_limit(50)

        compensation = self._main_items().get(unit_price__lt=0)
        self.assertEqual(
            compensation.details[billing_discount.DISCOUNT_USAGE_KEY], -100.0
        )

        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        # Net limit is 50, below the 100 tier: no discount survives the rerun.
        self.assertEqual(self._discount_items().count(), 0)

    def _net(self, invoice=None):
        return sum(
            item.unit_price * item.quantity
            for item in invoices_models.InvoiceItem.objects.filter(
                invoice=invoice or self.invoice
            )
        )

    def _bill_month(self, months_ago, limit):
        """Set the limit to ``limit`` on the invoice of ``months_ago`` months
        back and close that invoice with final discount lines."""
        index = self.invoice.year * 12 + self.invoice.month - 1 - months_ago
        invoice = invoice_factories.InvoiceFactory(
            customer=self.customer, year=index // 12, month=index % 12 + 1
        )
        bought = invoices_models.InvoiceItem.objects.filter(
            resource=self.resource
        ).exists()
        self._set_limit(limit)
        if bought:
            LimitPeriodProcessor.process_update(
                self.resource, invoice, "storage", limit
            )
        else:
            now = timezone.now()
            LimitPeriodProcessor.process_creation(
                self.resource,
                self.plan_component,
                invoice,
                now,
                now,
                OrderTypes.CREATE,
            )
        billing_discount.apply_aggregated_volume_discounts(invoice)
        invoice.state = invoices_models.Invoice.States.CREATED
        invoice.save(update_fields=["state"])
        return invoice

    def _bill_last_month(self, limit):
        return self._bill_month(1, limit)

    def test_limit_decrease_above_tier_refunds_at_the_months_percent(self):
        self._set_limit(300)
        self._bill_creation()

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        # 3000 - 600 for the charge, -1500 + 300 for the compensation: the
        # month bought 150, discounted at the 150 tier.
        self.assertEqual(self._net(), Decimal("1200"))
        compensation = self._main_items().get(unit_price__lt=0)
        self.assertEqual(
            compensation.details[billing_discount.DISCOUNT_USAGE_KEY], -150.0
        )
        self.assertNotIn(billing_discount.CREDIT_PERCENT_KEY, compensation.details)
        self.assertTrue(compensation.details[billing_discount.REVERSAL_KEY])
        for line in self._discount_items():
            self.assertEqual(line.details["aggregated_usage"], 150.0)
            self.assertEqual(line.details["discount_percent"], 20.0)

    def test_limit_bought_last_month_is_refunded_at_its_percent(self):
        self.plan_component.discount_formula = (
            "30 if usage >= 200 else (20 if usage >= 100 else 0)"
        )
        self.plan_component.save(update_fields=["discount_formula"])
        last_month = self._bill_last_month(300)
        self.assertEqual(self._net(last_month), Decimal("2100"))

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        credit = self._main_items().get()
        self.assertEqual(credit.unit_price * credit.quantity, Decimal("-1500"))
        self.assertEqual(credit.details[billing_discount.CREDIT_PERCENT_KEY], "30.0")
        self.assertEqual(self._net(), Decimal("-1050"))

    def test_limit_bought_without_discount_is_refunded_at_list_price(self):
        self.plan_component.discount_formula = ""
        self.plan_component.save(update_fields=["discount_formula"])
        self._bill_last_month(300)
        self.plan_component.discount_formula = "20 if usage >= 100 else 0"
        self.plan_component.save(update_fields=["discount_formula"])

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        self.assertEqual(self._discount_items().count(), 0)
        self.assertEqual(self._net(), Decimal("-1500"))

    def test_earlier_credit_adds_no_volume_to_this_months_charges(self):
        # 300 bought last month at 20%; this month lowered to 150 and raised
        # by 120 to 270. The credit for last month's capacity must not sink
        # the 120 bought now below the tier.
        self._bill_last_month(300)

        self._update_limit(150)
        self._update_limit(270)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        # -1500 + 300 for the credit, 1200 - 240 for the raise.
        self.assertEqual(self._net(), Decimal("-240"))
        raise_line = self._discount_items().get(details__aggregated_usage=120.0)
        self.assertEqual(raise_line.details["discount_percent"], 20.0)

    def test_decrease_gives_back_this_months_capacity_first(self):
        # 200 bought last month at 20%, 100 more this month, then lowered to
        # 50: 100 of this month's purchase and 150 of last month's go back.
        self._bill_last_month(200)
        self._update_limit(300)
        self._update_limit(50)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        this_month = self._main_items().get(
            unit_price__lt=0,
            details__has_key=billing_discount.DISCOUNT_USAGE_KEY,
            quantity=100,
        )
        self.assertNotIn(billing_discount.CREDIT_PERCENT_KEY, this_month.details)
        credit = self._main_items().get(quantity=150)
        self.assertEqual(credit.details[billing_discount.CREDIT_PERCENT_KEY], "20.0")
        # The month nets to no volume, so its own charge and reversal get no
        # discount; the credit is given back at 20%: -1500 + 300.
        self.assertEqual(self._net(), Decimal("-1200"))

    def test_earlier_capacity_is_given_back_newest_first_at_each_percent(self):
        # 300 bought two months ago at 20% (2400), 50 more last month below the
        # tier (500). Lowering to 100 gives back last month's 50 at list price
        # and 200 of the first purchase at 20%.
        self._bill_month(2, 300)
        self._bill_month(1, 350)

        self._update_limit(100)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        credits = {
            item.quantity: item.details[billing_discount.CREDIT_PERCENT_KEY]
            for item in self._main_items()
        }
        self.assertEqual(credits, {50: "0", 200: "20.0"})
        self.assertEqual(self._net(), Decimal("-2100"))
        for line in self._discount_items():
            self.assertEqual(line.details["aggregated_usage"], 200.0)

    def test_unmarked_compensation_gets_no_discount_line(self):
        # A compensation written before reversals were marked keeps the
        # behaviour it was billed under: it nets the volume but is refunded at
        # list price.
        self._set_limit(300)
        self._bill_creation()
        charge = self._main_items().get()
        details = dict(charge.details)
        details[billing_discount.DISCOUNT_USAGE_KEY] = -150.0
        invoices_models.InvoiceItem.objects.create(
            invoice=self.invoice,
            resource=self.resource,
            plan_component=self.plan_component,
            project=self.project,
            unit_price=-charge.unit_price,
            quantity=150,
            unit=invoices_models.InvoiceItem.Units.QUANTITY,
            details=details,
        )

        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        line = self._discount_items().get()
        self.assertEqual(line.details["discount_of_item"], charge.uuid.hex)
        self.assertEqual(self._net(), Decimal("900"))

    def test_reversal_after_plan_switch_stays_with_the_charge_plan(self):
        self._set_limit(300)
        self._bill_creation()
        other_plan = marketplace_factories.PlanFactory(offering=self.offering)
        marketplace_factories.PlanComponentFactory(
            plan=other_plan, component=self.offering_component, price=Decimal("10")
        )
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            plan=other_plan
        )

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        reversal = self._main_items().get(unit_price__lt=0)
        self.assertEqual(reversal.plan_component, self.plan_component)
        # 3000 - 600 for the charge, -1500 + 300 for the reversal.
        self.assertEqual(self._net(), Decimal("1200"))

    def test_discount_items_do_not_distort_already_billed_total(self):
        self._set_limit(150)
        self._bill_creation()
        billing_discount.apply_aggregated_volume_discounts(self.invoice)
        self.assertEqual(self._discount_items().count(), 1)

        # Re-reporting the same limit after discounts were materialized must be
        # a no-op: discount lines are excluded from the already-billed total.
        LimitPeriodProcessor.process_update(self.resource, self.invoice, "storage", 150)
        self.assertEqual(self._main_items().count(), 1)

    def _switch_plan(self, price=Decimal("10")):
        other_plan = marketplace_factories.PlanFactory(offering=self.offering)
        other_component = marketplace_factories.PlanComponentFactory(
            plan=other_plan, component=self.offering_component, price=price
        )
        marketplace_models.Resource.objects.filter(pk=self.resource.pk).update(
            plan=other_plan
        )
        self.resource.refresh_from_db()
        return other_component

    def test_charge_without_plan_component_is_given_back_as_a_credit(self):
        self._set_limit(300)
        self._bill_creation()
        other_component = self._switch_plan()
        self.plan_component.delete()

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        credit = self._main_items().get(unit_price__lt=0)
        self.assertEqual(credit.plan_component, other_component)
        self.assertEqual(credit.details[billing_discount.CREDIT_PERCENT_KEY], "0")
        self.assertNotIn(billing_discount.REVERSAL_KEY, credit.details)
        self.assertEqual(self._net(), Decimal("1500"))

    def test_decrease_refunds_the_price_charged(self):
        self._set_limit(300)
        self._bill_creation()
        self.plan_component.price = Decimal("12")
        self.plan_component.save(update_fields=["price"])

        self._update_limit(150)
        billing_discount.apply_aggregated_volume_discounts(self.invoice)

        reversal = self._main_items().get(unit_price__lt=0)
        self.assertEqual(reversal.unit_price, Decimal("-10"))
        self.assertEqual(self._net(), Decimal("1200"))

    def test_unlimited_limit_gives_nothing_back(self):
        self._set_limit(300)
        self._bill_creation()

        self._update_limit(-1)

        self.assertEqual(self._main_items().count(), 1)

    def test_free_plan_decreases_are_not_replayed_as_charges(self):
        self.plan_component.price = Decimal("0")
        self.plan_component.save(update_fields=["price"])
        self._set_limit(300)
        self._bill_creation()

        self._update_limit(150)
        self._update_limit(100)

        last = self._main_items().order_by("-id").first()
        self.assertEqual(last.quantity, 50)
        self.assertEqual(last.details[billing_discount.DISCOUNT_USAGE_KEY], -50.0)

    def test_usage_items_before_a_plan_switch_are_not_in_the_total(self):
        self.offering_component.billed_per_plan = True
        self.offering_component.save(update_fields=["billed_per_plan"])
        usage_plan = marketplace_factories.PlanFactory(
            offering=self.offering, billing_mode=BillingModes.USAGE
        )
        usage_component = marketplace_factories.PlanComponentFactory(
            plan=usage_plan, component=self.offering_component, price=Decimal("1")
        )
        invoices_models.InvoiceItem.objects.create(
            invoice=self.invoice,
            resource=self.resource,
            plan_component=usage_component,
            project=self.project,
            unit_price=Decimal("1"),
            quantity=40,
            unit=invoices_models.InvoiceItem.Units.QUANTITY,
            details={
                "offering_component_type": "storage",
                billing_discount.DISCOUNT_USAGE_KEY: 40.0,
            },
        )

        self._update_limit(300)
        charge = self._main_items().get(plan_component=self.plan_component)
        self.assertEqual(charge.quantity, 300)

        self._update_limit(100)
        decrease = self._main_items().get(unit_price__lt=0)
        self.assertEqual(decrease.quantity, 200)
        self.assertEqual(decrease.plan_component, self.plan_component)

    def test_credit_is_estimated_after_the_formula_is_cleared(self):
        self._bill_last_month(300)
        self._update_limit(150)
        self.plan_component.discount_formula = ""
        self.plan_component.save(update_fields=["discount_formula"])
        self.assertEqual(self._discount_items().count(), 0)

        billing_discount.refresh_open_invoices(
            invoices_models.Invoice.objects.filter(pk=self.invoice.pk)
        )

        line = self._discount_items().get()
        self.assertEqual(line.details["discount_percent"], 20.0)
        self.assertEqual(self._net(), Decimal("-1200"))

    def test_monthly_items_before_a_plan_switch_are_not_in_the_total(self):
        self.offering_component.billed_per_plan = True
        self.offering_component.save(update_fields=["billed_per_plan"])
        monthly_plan = marketplace_factories.PlanFactory(
            offering=self.offering, billing_mode=BillingModes.LIMIT
        )
        monthly_component = marketplace_factories.PlanComponentFactory(
            plan=monthly_plan, component=self.offering_component, price=Decimal("1")
        )
        invoices_models.InvoiceItem.objects.create(
            invoice=self.invoice,
            resource=self.resource,
            plan_component=monthly_component,
            project=self.project,
            unit_price=Decimal("1"),
            quantity=500,
            unit=invoices_models.InvoiceItem.Units.PER_DAY,
            details={
                "offering_component_type": "storage",
                billing_discount.DISCOUNT_USAGE_KEY: 50.0,
            },
        )

        self._update_limit(300)

        charge = self._main_items().get(plan_component=self.plan_component)
        self.assertEqual(charge.quantity, 300)
        self.assertEqual(charge.unit_price, Decimal("10"))


@freeze_time("2020-01-01")
class LimitUpdateDiscountBasisTest(test.APITestCase):
    """Mid-period limit changes must refresh the volume-discount basis.

    The basis follows the invoice item's prorated charge: the period-weighted
    average of the limits active during the billing period. January 2020 has
    31 days; a change on the 16th splits the month into 15/16-day (increase)
    or 16/15-day (decrease) sub-periods.
    """

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.component = self.fixture.offering_component
        self.component.billing_type = BillingTypes.LIMIT
        self.component.limit_period = LimitPeriods.MONTH
        self.component.save()

        self.plan_component = self.fixture.plan_component
        self.plan_component.price = 10
        self.plan_component.discount_formula = "20 if usage >= 100 else 0"
        self.plan_component.discount_aggregation = DiscountAggregations.PER_RESOURCE
        self.plan_component.save()

        self.resource = self.fixture.resource

    def _activate_with_limit(self, limit):
        self.resource.limits = {self.component.type: limit}
        self.resource.save()
        self.resource.set_state_ok()
        self.resource.save()

    def _get_invoice(self):
        return invoices_models.Invoice.objects.get(
            customer=self.resource.project.customer, year=2020, month=1
        )

    def _discount_items(self):
        return self._get_invoice().items.filter(details__is_discount=True)

    def test_limit_decrease_below_threshold_removes_discount(self):
        # Created at 120 (above the 100 tier), lowered to 10 on Jan 16:
        # weighted basis = (120 * 16 + 10 * 15) / 31 ~= 66.8 < 100.
        self._activate_with_limit(120)

        with freeze_time("2020-01-16"):
            self.resource.limits = {self.component.type: 10}
            self.resource.save()

        item = self._get_invoice().items.get(
            resource_id=self.resource.id,
            details__offering_component_type=self.component.type,
        )
        self.assertAlmostEqual(
            item.details[billing_discount.DISCOUNT_USAGE_KEY],
            (120 * 16 + 10 * 15) / 31,
            places=2,
        )

        billing_discount.apply_aggregated_volume_discounts(self._get_invoice())
        self.assertEqual(self._discount_items().count(), 0)

    def test_limit_increase_above_threshold_adds_discount(self):
        # Created at 10 (below the 100 tier), raised to 200 on Jan 16:
        # weighted basis = (10 * 15 + 200 * 16) / 31 ~= 108.1 >= 100.
        self._activate_with_limit(10)

        with freeze_time("2020-01-16"):
            self.resource.limits = {self.component.type: 200}
            self.resource.save()

        billing_discount.apply_aggregated_volume_discounts(self._get_invoice())

        discounts = self._discount_items()
        self.assertEqual(discounts.count(), 1)
        self.assertAlmostEqual(
            discounts.get().details["aggregated_usage"],
            (10 * 15 + 200 * 16) / 31,
            places=2,
        )
