"""A limit-change order on a prepaid resource records the quote billing charges.

Storage at 2.56 per TB per month, as in the prepaid scenarios the invoice is
checked against there. The order's cost change (cost less old_cost) is the
quote's net total, and its ``cost_lines`` are the quote's lines; components
that are not prepaid keep the estimate on top.
"""

import dataclasses
import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.tests.helpers import ApiTestCaseHost, present
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace import hooks, models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    DiscountAggregations,
    LimitDecreasePolicies,
    LimitPeriods,
    OfferingStates,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_support import utils as support_utils

TIER = "30 if usage >= 100 else 0"


class LimitChangeOrderQuoteMixin(ApiTestCaseHost):
    def _make_resource(
        self, limits, end_date, discount_formula="", prepaid=True, cpu=False
    ):
        self.user = structure_factories.UserFactory(is_staff=True)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        self.plan = factories.PlanFactory(
            offering=self.offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        if prepaid:
            storage = factories.OfferingComponentFactory(
                offering=self.offering,
                billing_type=BillingTypes.ONE_TIME,
                is_prepaid=True,
                limit_period=LimitPeriods.MONTH,
                type="storage",
                name="Storage",
                measured_unit="TB",
            )
            factories.PlanComponentFactory(
                plan=self.plan,
                component=storage,
                price=Decimal("2.56"),
                discount_formula=discount_formula,
                discount_aggregation=DiscountAggregations.PER_RESOURCE,
            )
        if cpu:
            component = factories.OfferingComponentFactory(
                offering=self.offering,
                billing_type=BillingTypes.LIMIT,
                is_prepaid=False,
                limit_period=LimitPeriods.MONTH,
                type="cpu",
                name="CPU",
            )
            factories.PlanComponentFactory(
                plan=self.plan, component=component, price=Decimal("1")
            )
        self.project = present(self.offering.customer).projects.create(
            name="test-project"
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits=limits,
            end_date=end_date,
        )
        self.resource.set_state_ok()
        self.resource.save()
        # The purchase is charged elsewhere; each test counts only its own.
        invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()
        self.client.force_authenticate(self.user)

    def _stretching(self):
        self.offering.plugin_options = {
            "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM
        }
        self.offering.save()

    def _estimate(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_limit_change"),
            {"limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def _order(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "update_limits"),
            {"limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.Order.objects.get(uuid=response.data["order_uuid"])

    def _cost_change(self, order):
        return order.cost - order.old_cost_estimate

    def _invoiced(self):
        for invoice in invoices_models.Invoice.objects.filter(
            customer=self.offering.customer
        ):
            billing_discount.apply_aggregated_volume_discounts(invoice, estimate=True)
        return sum(
            (
                item.total
                for item in invoices_models.InvoiceItem.objects.filter(
                    resource=self.resource
                )
            ),
            Decimal("0"),
        )

    def _execute(self, order):
        models.Order.objects.filter(pk=order.pk).update(state=OrderStates.EXECUTING)
        order.refresh_from_db()
        with self.captureOnCommitCallbacks(execute=True):
            orders_utils.process_order(order, self.user)
        self.resource.refresh_from_db()


class LimitChangeOrderQuoteTest(LimitChangeOrderQuoteMixin, test.APITestCase):
    @freeze_time("2026-11-26")
    def test_raise_records_the_discounted_quote(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        estimate = self._estimate({"storage": 200})

        order = self._order({"storage": 200})

        # 150 x 2.56 x 7 7/30 calendar months = 2777.60, less 30% for a 200 TB
        # allocation. As a renewal's, the order's cost is what it charges.
        self.assertEqual(order.cost, Decimal("1944.32"))
        self.assertEqual(order.old_cost, Decimal("0"))
        self.assertEqual(self._cost_change(order), Decimal("1944.32"))
        self.assertEqual(self._cost_change(order), Decimal(estimate["total"]))
        self.assertNotIn("new_end_date", order.attributes)
        [line] = order.attributes["cost_lines"]
        self.assertEqual(
            set(line),
            {
                "component_type",
                "start",
                "end",
                "months",
                "days",
                "months_exact",
                "current_limit",
                "new_limit",
                "quantity",
                "unit_price",
                "total",
                "discount_percent",
                "discount_total",
                "discount_deferred",
            },
        )
        self.assertEqual(line["component_type"], "storage")
        self.assertEqual(line["start"], "2026-11-26")
        self.assertEqual(line["end"], "2027-07-03")
        self.assertEqual(line["days"], 219)
        # 26 Nov to 3 Jul: 7 months back from 3 Jul, and 7 of the 30 days of
        # 3 Nov - 3 Dec.
        self.assertEqual(Decimal(line["months_exact"]), Decimal("7.2333333333"))
        self.assertEqual(line["months"], 8)
        self.assertEqual(Decimal(line["current_limit"]), Decimal("50"))
        self.assertEqual(Decimal(line["new_limit"]), Decimal("200"))
        # 150 x 7 7/30 months
        self.assertEqual(Decimal(line["quantity"]), Decimal("1085"))
        self.assertEqual(Decimal(line["unit_price"]), Decimal("2.56"))
        self.assertEqual(Decimal(line["total"]), Decimal("2777.60"))
        self.assertEqual(Decimal(line["discount_percent"]), Decimal("30"))
        self.assertEqual(Decimal(line["discount_total"]), Decimal("833.28"))
        self.assertFalse(line["discount_deferred"])
        [quoted] = estimate["lines"]
        self.assertEqual(Decimal(line["total"]), Decimal(quoted["total"]))
        self.assertEqual(
            Decimal(line["discount_total"]), Decimal(quoted["discount_total"])
        )

    @freeze_time("2026-11-26")
    def test_raise_costs_what_the_invoice_charges(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._order({"storage": 200})

        self._execute(order)

        self.assertEqual(self.resource.limits, {"storage": 200})
        self.assertEqual(self._invoiced(), self._cost_change(order))

    @freeze_time("2026-11-25")
    def test_decrease_records_the_credit(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))

        order = self._order({"storage": 15})

        # -5 x 2.56 x 12 months
        self.assertEqual(self._cost_change(order), Decimal("-153.60"))
        [line] = order.attributes["cost_lines"]
        self.assertEqual(Decimal(line["quantity"]), Decimal("-60"))
        self.assertEqual(Decimal(line["total"]), Decimal("-153.60"))
        self.assertNotIn("new_end_date", order.attributes)

        self._execute(order)
        self.assertEqual(self._invoiced(), Decimal("-153.60"))

    @freeze_time("2026-11-25")
    def test_stretch_records_the_new_end_date_and_no_credit(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()

        order = self._order({"storage": 15})

        # 365 days at 20 TB last 487 days at 15 TB.
        self.assertEqual(order.attributes["cost_lines"], [])
        self.assertEqual(order.attributes["new_end_date"], "2028-03-26")
        self.assertEqual(self._cost_change(order), Decimal("0"))

        self._execute(order)
        self.assertEqual(self.resource.end_date, datetime.date(2028, 3, 26))

    def test_raise_approved_days_later_is_charged_the_days_left(self):
        # Quoted with 219 days left; on the day it completes 213 are.
        with freeze_time("2026-11-26"):
            self._make_resource(
                {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
            )
            order = self._order({"storage": 200})
            self.assertEqual(order.cost, Decimal("1944.32"))
        with freeze_time("2026-12-02"):
            self._execute(order)

            # 150 x 2.56 x 7 1/30 months = 2700.80, less 30%.
            self.assertEqual(self._invoiced(), Decimal("1890.56"))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.cost, Decimal("1890.56"))
        self.assertEqual(order.old_cost, Decimal("0"))
        [line] = order.attributes["cost_lines"]
        self.assertEqual(line["days"], 213)
        self.assertEqual(Decimal(line["total"]), Decimal("2700.80"))
        # Priced on the day it was applied.
        self.assertEqual(line["start"], "2026-12-02")

    def test_raise_completed_by_the_backend_later_is_updated(self):
        with freeze_time("2026-11-26"):
            self._make_resource(
                {"storage": 50}, datetime.date(2027, 7, 1), discount_formula=TIER
            )
            order = self._order({"storage": 200})
        models.Order.objects.filter(pk=order.pk).update(state=OrderStates.EXECUTING)
        with freeze_time("2026-12-02"):
            with self.captureOnCommitCallbacks(execute=True):
                orders_services.complete_order(
                    order_or_resource=self.resource, order_type=OrderTypes.UPDATE
                )

            # 150 x 2.56 x 6 30/31 months = 2675.62, less 30%.
            self.assertEqual(self._invoiced(), Decimal("1872.93"))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.cost, Decimal("1872.93"))
        self.assertEqual(order.attributes["cost_lines"][0]["days"], 211)

    def test_a_newer_rejected_order_does_not_hide_the_one_applied(self):
        with freeze_time("2026-11-26"):
            self._make_resource(
                {"storage": 50}, datetime.date(2027, 7, 1), discount_formula=TIER
            )
            order = self._order({"storage": 200})
        with freeze_time("2026-11-30"):
            factories.OrderFactory(
                resource=self.resource,
                project=self.project,
                offering=self.offering,
                plan=self.plan,
                type=OrderTypes.UPDATE,
                state=OrderStates.REJECTED,
                limits={"storage": 300},
                attributes={"old_limits": {"storage": 50}, "cost_lines": []},
            )
        with freeze_time("2026-12-02"):
            self._execute(order)

            self.assertEqual(self._invoiced(), Decimal("1872.93"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("1872.93"))

    @freeze_time("2026-11-25")
    def test_limits_reported_before_completion_keep_the_recorded_end_date(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._order({"storage": 15})
        models.Order.objects.filter(pk=order.pk).update(state=OrderStates.EXECUTING)
        # The backend reports the new limits first, then that the order is done.
        self.resource.limits = {"storage": 15}
        self.resource.save()
        order.refresh_from_db()
        self.assertEqual(order.attributes["new_end_date"], "2028-03-26")

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=self.resource, order_type=OrderTypes.UPDATE
            )

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertEqual(order.attributes["new_end_date"], "2028-03-26")
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2028, 3, 26))

    @freeze_time("2026-11-26")
    def test_limits_set_while_pending_are_what_the_order_is_charged_from(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._order({"storage": 200})
        self.resource.limits = {"storage": 100}
        self.resource.save()
        invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()

        self._execute(order)

        # 100 x 2.56 x 7 7/30 months = 1851.74, less 30% for a 200 TB
        # allocation.
        self.assertEqual(self._invoiced(), Decimal("1296.22"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("1296.22"))
        [line] = order.attributes["cost_lines"]
        self.assertEqual(Decimal(line["current_limit"]), Decimal("100"))

    def test_raise_after_the_end_date_was_extended_is_charged_to_it(self):
        with freeze_time("2026-11-26"):
            self._make_resource(
                {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
            )
            order = self._order({"storage": 200})
            self.resource.end_date = datetime.date(2027, 12, 3)
            self.resource.save()

            self._execute(order)

            # 150 x 2.56 x 12 7/30 months to the new end date = 4697.60,
            # less 30%.
            self.assertEqual(self._invoiced(), Decimal("3288.32"))
        self.assertEqual(self.resource.end_date, datetime.date(2027, 12, 3))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("3288.32"))

    def test_stretch_after_the_end_date_was_extended_does_not_move_it_back(self):
        with freeze_time("2026-11-25"):
            self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
            self._stretching()
            order = self._order({"storage": 15})
            self.assertEqual(order.attributes["new_end_date"], "2028-03-26")
            self.resource.end_date = datetime.date(2028, 6, 1)
            self.resource.save()

            self._execute(order)

        # Stretched from the end date it has now: 554 days x 20 / 15 -> 739.
        self.assertEqual(self.resource.end_date, datetime.date(2028, 12, 3))
        order.refresh_from_db()
        self.assertEqual(order.attributes["new_end_date"], "2028-12-03")

    def test_stretch_approved_months_later_is_stretched_from_that_day(self):
        with freeze_time("2026-11-25"):
            self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
            self._stretching()
            order = self._order({"storage": 15})
            self.assertEqual(order.attributes["new_end_date"], "2028-03-26")
        with freeze_time("2027-03-25"):
            self._execute(order)

        # 245 days left x 20 / 15 = 326.67 -> 327 days from 25 Mar 2027.
        self.assertEqual(self.resource.end_date, datetime.date(2028, 2, 15))
        order.refresh_from_db()
        self.assertEqual(order.attributes["new_end_date"], "2028-02-15")
        self.assertEqual(order.attributes["cost_lines"], [])

    @freeze_time("2026-11-25")
    def test_component_no_longer_prepaid_leaves_no_quote_on_the_order(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._order({"storage": 15})
        self.assertIn("new_end_date", order.attributes)
        models.OfferingComponent.objects.filter(
            offering=self.offering, type="storage"
        ).update(billing_type=BillingTypes.LIMIT, is_prepaid=False)

        self._execute(order)

        self.assertEqual(self.resource.end_date, datetime.date(2027, 11, 25))
        self.assertFalse(
            invoices_models.InvoiceItem.objects.filter(
                resource=self.resource, details__is_supplementary=True
            ).exists()
        )
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        # Still a quoted change, with nothing prepaid charged.
        self.assertEqual(order.attributes["cost_lines"], [])
        self.assertNotIn("new_end_date", order.attributes)
        self.assertEqual(order.cost, Decimal("0"))
        self.assertEqual(order.old_cost, Decimal("0"))

    @freeze_time("2026-11-25")
    def test_stretch_applied_without_billing_keeps_no_end_date(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._order({"storage": 15})

        with skip_side_effects():
            self._execute(order)

        self.assertEqual(self.resource.end_date, datetime.date(2027, 11, 25))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)
        self.assertNotIn("new_end_date", order.attributes)

    @freeze_time("2026-11-26")
    def test_limit_change_without_an_order_is_quoted_when_saved(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        # A pending order's quote is neither billed nor changed by it.
        order = self._order({"storage": 200})

        self.resource.limits = {"storage": 100}
        self.resource.save()

        # 50 x 2.56 x 7 7/30 months = 925.87, less 30% for a 100 TB
        # allocation.
        self.assertEqual(self._invoiced(), Decimal("648.10"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("1944.32"))

    @freeze_time("2026-11-26")
    def test_support_ticket_names_the_cost_of_the_change(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._order({"storage": 200})

        description = support_utils.format_update_limits_description(order)

        self.assertIn("Cost of this change: 1944.32", description)
        self.assertNotIn("New end date", description)
        self.assertNotIn("recurring", description)

    @freeze_time("2026-11-25")
    def test_stretch_applied_at_once_keeps_the_moved_end_date(self):
        # The processor commits the limits; billing moves the end date as that
        # commits, before the success handler saves the resource it was given.
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._order({"storage": 15})

        self._execute(order)

        self.assertEqual(self.resource.limits, {"storage": 15})
        self.assertEqual(self.resource.end_date, datetime.date(2028, 3, 26))
        self.assertIsNotNone(self.resource.end_date_updated_at)
        self.assertEqual(self._invoiced(), Decimal("0"))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.DONE)

    @freeze_time("2026-11-25")
    def test_stretch_completed_by_the_backend_moves_the_end_date_once(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._order({"storage": 15})
        models.Order.objects.filter(pk=order.pk).update(state=OrderStates.EXECUTING)

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=self.resource, order_type=OrderTypes.UPDATE
            )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits, {"storage": 15})
        self.assertEqual(self.resource.end_date, datetime.date(2028, 3, 26))

    @freeze_time("2026-11-26")
    def test_mixed_offering_adds_the_estimate_of_limit_components(self):
        self._make_resource(
            {"storage": 50, "cpu": 10},
            datetime.date(2027, 7, 3),
            discount_formula=TIER,
            cpu=True,
        )

        order = self._order({"storage": 200, "cpu": 20})

        # The quote, plus 10 more CPU at 1 a month as estimated today.
        self.assertEqual(self._cost_change(order), Decimal("1944.32") + 10)
        [line] = order.attributes["cost_lines"]
        self.assertEqual(line["component_type"], "storage")

    @freeze_time("2026-11-26")
    def test_support_ticket_separates_the_recurring_cost_change(self):
        self._make_resource(
            {"storage": 50, "cpu": 10},
            datetime.date(2027, 7, 3),
            discount_formula=TIER,
            cpu=True,
        )
        order = self._order({"storage": 200, "cpu": 20})

        description = support_utils.format_update_limits_description(order)

        self.assertIn("Cost of this change: 1944.32\n", description)
        self.assertIn("Change of the recurring cost: +10.00 per month\n", description)

    @freeze_time("2026-11-26")
    def test_raise_of_a_limit_component_alone_records_no_line(self):
        self._make_resource(
            {"storage": 50, "cpu": 10}, datetime.date(2027, 7, 3), cpu=True
        )

        order = self._order({"storage": 50, "cpu": 20})

        self.assertEqual(order.attributes["cost_lines"], [])
        self.assertEqual(self._cost_change(order), Decimal("10"))

    @freeze_time("2026-11-26")
    def test_order_without_prepaid_components_is_estimated_as_before(self):
        self._make_resource(
            {"cpu": 10}, datetime.date(2027, 7, 3), prepaid=False, cpu=True
        )

        order = self._order({"cpu": 20})

        self.assertNotIn("cost_lines", order.attributes)
        self.assertNotIn("new_end_date", order.attributes)
        self.assertEqual(order.cost, self.plan.get_estimate({"cpu": 20}, None, None))
        self.assertEqual(self._cost_change(order), Decimal("10"))

    @freeze_time("2026-11-26")
    def test_cost_policy_preflight_sees_the_net_increase(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = models.Order(
            project=self.project,
            created_by=self.user,
            resource=self.resource,
            offering=self.offering,
            plan=self.plan,
            type=OrderTypes.UPDATE,
            limits={"storage": 200},
            attributes={"old_limits": self.resource.limits},
        )
        seen = []

        def record(resource, cost):
            seen.append(cost)

        provider = dataclasses.replace(
            hooks.policy.require(), validate_resource_cost=record
        )
        with hooks.policy.override(provider):
            order.init_cost()

        self.assertEqual(seen, [Decimal("1944.32")])


class LimitChangeOrderEditTest(LimitChangeOrderQuoteMixin, test.APITestCase):
    def _pending(self, order):
        models.Order.objects.filter(pk=order.pk).update(
            state=OrderStates.PENDING_CONSUMER
        )
        order.refresh_from_db()
        return order

    @freeze_time("2026-11-26")
    def test_an_edit_cannot_change_the_recorded_quote(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._pending(self._order({"storage": 200}))
        recorded = order.attributes["cost_lines"]
        cost = order.cost

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {
                "attributes": {
                    **order.attributes,
                    "cost_lines": [],
                    "new_end_date": "2030-01-01",
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(order.attributes["cost_lines"], recorded)
        self.assertNotIn("new_end_date", order.attributes)
        self.assertEqual(order.cost, cost)

    @freeze_time("2026-11-26")
    def test_an_edit_of_the_limits_quotes_them_again(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._pending(self._order({"storage": 200}))

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"limits": {"storage": 150}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        [line] = order.attributes["cost_lines"]
        self.assertEqual(Decimal(line["new_limit"]), Decimal("150"))
        # 100 x 2.56 x 7 7/30 months = 1851.74, less 30% for a 150 TB
        # allocation.
        self.assertEqual(self._cost_change(order), Decimal("1296.22"))

    @freeze_time("2026-11-25")
    def test_an_edit_after_storage_stops_being_prepaid_drops_the_quote(self):
        self._make_resource({"storage": 20}, datetime.date(2027, 11, 25))
        self._stretching()
        order = self._pending(self._order({"storage": 15}))
        self.assertIn("new_end_date", order.attributes)
        models.OfferingComponent.objects.filter(
            offering=self.offering, type="storage"
        ).update(billing_type=BillingTypes.LIMIT, is_prepaid=False)

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"limits": {"storage": 10}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertNotIn("cost_lines", order.attributes)
        self.assertNotIn("new_end_date", order.attributes)
        self.assertFalse(order.is_quoted_limit_change)

    @freeze_time("2026-11-26")
    def test_an_edit_of_the_start_date_quotes_from_it(self):
        self._make_resource(
            {"storage": 50}, datetime.date(2027, 7, 3), discount_formula=TIER
        )
        order = self._pending(self._order({"storage": 200}))

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"start_date": "2027-01-05"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        [line] = order.attributes["cost_lines"]
        self.assertEqual(line["start"], "2027-01-05")
        self.assertEqual(line["days"], 179)
        # 150 x 2.56 x 5 29/31 months = 2279.23, less 30%.
        self.assertEqual(order.cost, Decimal("1595.46"))
