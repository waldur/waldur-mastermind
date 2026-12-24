"""What a prepaid allocation is charged when its limit changes or it is renewed,
end to end: the figure the consumer is quoted and the invoice it gets.

Storage at 2.56 per TB per month (30.72 per TB per year). Every prepaid period
is counted in calendar months: whole months counted back from the end date, and
the days left over at the start as the fraction of the month they fall in
(``core_utils.calendar_months``):

- the purchase pays the limit x 2.56 x the months to the end date;
- a raised limit pays the difference x 2.56 x the months to the current end,
  in a renewal as outside one;
- a renewal pays the new limit x 2.56 x the extension months on top;
- a renewal that lowers the limit gets no credit for the current term, and with
  ``stretch_paid_term`` the paid-up term lasts longer instead, counted by the
  day (it converts value already paid, so no rounding gives any away);
- a lowered limit outside a renewal is credited for the months left, or, if
  staff set the offering's ``limit_decrease_policy`` to ``stretch_paid_term``,
  moves the end date out the same way;
- a volume discount is priced on the allocation, not the multiplied quantity.

Each scenario checks the quote against the invoice, so a change to either side
that makes them disagree fails here.
"""

import datetime
from decimal import Decimal
from unittest import mock

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.tests.helpers import ApiTestCaseHost, present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    DiscountAggregations,
    LimitDecreasePolicies,
    LimitPeriods,
    OfferingStates,
    OrderStates,
    OrderTypes,
    RenewalTerms,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.utils import get_renewal_cost

TIER = "30 if usage >= 100 else 0"


class PrepaidScenarioMixin(ApiTestCaseHost):
    def _make_resource(
        self,
        limit,
        end_date,
        discount_formula="",
        aggregation=DiscountAggregations.PER_RESOURCE,
        keep_purchase=False,
        activate=True,
        attributes=None,
    ):
        self.user = structure_factories.UserFactory(is_staff=True)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        component = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="storage",
            name="Storage",
            measured_unit="TB",
        )
        self.plan = factories.PlanFactory(
            offering=self.offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        factories.PlanComponentFactory(
            plan=self.plan,
            component=component,
            price=Decimal("2.56"),
            discount_formula=discount_formula,
            discount_aggregation=aggregation,
        )
        self.project = present(self.offering.customer).projects.create(
            name="test-project"
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits={"storage": limit},
            end_date=end_date,
            attributes=attributes or {},
        )
        if not activate:
            return
        self.resource.set_state_ok()
        self.resource.save()
        if not keep_purchase:
            # The purchase is charged elsewhere; each scenario counts only its own.
            invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()

    def _place_purchase(self, limit, end_date, **attributes):
        """A resource ordered now and not yet activated, with its creation
        order priced as it is when placed."""
        self._make_resource(limit, end_date, activate=False, attributes=attributes)
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.EXECUTING,
            type=OrderTypes.CREATE,
            limits={"storage": limit},
            attributes={"end_date": end_date.isoformat(), **attributes},
        )
        order.init_cost()
        order.save()
        return order

    def _activate(self):
        self.resource.set_state_ok()
        self.resource.save()

    def _invoiced(self):
        """The resource's charges this month, volume discounts included."""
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

    def _invoiced_this_month(self):
        """The resource's charges on the open invoice, discounts included."""
        today = datetime.date.today()
        invoice = invoices_models.Invoice.objects.get(
            customer=self.offering.customer, year=today.year, month=today.month
        )
        billing_discount.apply_aggregated_volume_discounts(invoice, estimate=True)
        return sum(
            (item.total for item in invoice.items.filter(resource=self.resource)),
            Decimal("0"),
        )

    def _change_limit(self, limit):
        """A limit change outside a renewal: quoted, then applied."""
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_limit_change"),
            {"limits": {"storage": limit}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # The end date moves once the change commits.
        with self.captureOnCommitCallbacks(execute=True):
            self.resource.limits = {"storage": limit}
            self.resource.save()
        return response.data

    def _renew(self, months, limit):
        """A renewal: quoted, ordered at its quote, then processed."""
        limits = {"storage": limit}
        quote = self.resource.get_renewal_quote(months, limits)
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.EXECUTING,
            type=OrderTypes.UPDATE,
            limits=limits,
            attributes={
                "action": "renew",
                "extension_months": months,
                "old_limits": self.resource.limits,
                "old_end_date": present(self.resource.end_date).isoformat(),
                "new_end_date": quote["new_end_date"].isoformat(),
                "cost_lines": resources_utils.serialize_renewal_lines(quote["lines"]),
            },
            cost=get_renewal_cost(self.resource, months, limits),
        )
        orders_utils.process_order(order, self.user)
        self.resource.refresh_from_db()
        return quote, order

    def _totals_by_term(self, quote):
        return {line["term"]: line["total"] for line in quote["lines"] if line["total"]}


class PrepaidLimitChangeScenarioTest(PrepaidScenarioMixin, test.APITestCase):
    @freeze_time("2026-11-25")
    def test_t1_increase_with_extension(self):
        # 15 TB to 25 Nov 2027, ordered 20 TB and 12 more months.
        self._make_resource(15, datetime.date(2027, 11, 25))

        quote, order = self._renew(12, 20)

        self.assertEqual(
            self._totals_by_term(quote),
            {
                # 5 x 2.56 x the 12 months to 25 Nov 2027
                RenewalTerms.CURRENT: Decimal("153.60"),
                # 20 x 2.56 x 12
                RenewalTerms.EXTENSION: Decimal("614.40"),
            },
        )
        self.assertEqual(order.cost, Decimal("768.00"))
        self.assertEqual(self._invoiced(), Decimal("768.00"))
        self.assertEqual(self.resource.end_date, datetime.date(2028, 11, 25))

    @freeze_time("2026-11-25")
    def test_t2_increase_only(self):
        self._make_resource(15, datetime.date(2027, 11, 25))

        quote = self._change_limit(20)

        # 5 x 2.56 x 12 months
        self.assertEqual(quote["remaining_days"], 365)
        self.assertEqual(Decimal(quote["remaining_months_exact"]), Decimal("12"))
        self.assertEqual(Decimal(quote["total"]), Decimal("153.60"))
        self.assertEqual(self._invoiced(), Decimal("153.60"))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2027, 11, 25))

    @freeze_time("2026-11-25")
    def test_t3_extension_only(self):
        self._make_resource(15, datetime.date(2027, 11, 25))

        quote, order = self._renew(12, 15)

        # 15 x 2.56 x 12
        self.assertEqual(
            self._totals_by_term(quote), {RenewalTerms.EXTENSION: Decimal("460.80")}
        )
        self.assertEqual(self._invoiced(), Decimal("460.80"))
        self.assertEqual(self.resource.end_date, datetime.date(2028, 11, 25))

    @freeze_time("2026-11-25")
    def test_t4_decrease_with_extension_gives_no_credit(self):
        self._make_resource(20, datetime.date(2027, 11, 25))

        quote, order = self._renew(12, 15)

        # 15 x 2.56 x 12; the 5 TB dropped from the paid term is not credited.
        self.assertEqual(
            self._totals_by_term(quote), {RenewalTerms.EXTENSION: Decimal("460.80")}
        )
        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))
        self.assertEqual(self._invoiced(), Decimal("460.80"))
        self.assertEqual(self.resource.end_date, datetime.date(2028, 11, 25))

    @freeze_time("2026-11-25")
    def test_t5_decrease_with_extension_stretches_the_paid_term(self):
        self._make_resource(20, datetime.date(2027, 11, 25))
        self.offering.plugin_options = {
            "renewal_limit_decrease_policy": "stretch_paid_term"
        }
        self.offering.save()

        quote, order = self._renew(12, 15)

        # 365 days paid at 20 TB last 365 x 20 / 15 = 486.7 -> 487 days at 15 TB.
        self.assertEqual(quote["paid_up_end_date"], datetime.date(2028, 3, 26))
        self.assertEqual(
            self._totals_by_term(quote), {RenewalTerms.EXTENSION: Decimal("460.80")}
        )
        self.assertEqual(self._invoiced(), Decimal("460.80"))
        self.assertEqual(self.resource.end_date, datetime.date(2029, 3, 26))

    @freeze_time("2026-11-26")
    def test_t6_volume_increase_counts_the_partial_month_by_its_days(self):
        self._make_resource(50, datetime.date(2027, 7, 3))

        quote = self._change_limit(200)

        # 26 Nov 2026 to 3 Jul 2027: 7 months back from 3 Jul, and 7 of the 30
        # days of 3 Nov - 3 Dec. 150 x 2.56 x 7 7/30.
        self.assertEqual(quote["remaining_days"], 219)
        self.assertEqual(quote["lines"][0]["days"], 219)
        self.assertEqual(
            Decimal(quote["lines"][0]["months_exact"]), Decimal("7.2333333333")
        )
        self.assertEqual(Decimal(quote["total"]), Decimal("2777.60"))
        self.assertEqual(self._invoiced(), Decimal("2777.60"))

    @freeze_time("2026-11-26")
    def test_t6_volume_increase_gets_the_volume_discount_of_the_new_allocation(self):
        self._make_resource(
            50, datetime.date(2027, 7, 3), discount_formula="30 if usage >= 100 else 0"
        )

        quote = self._change_limit(200)

        # 150 x 2.56 x 7 7/30 = 2777.60, less 30% for a 200 TB allocation
        # = 1944.32.
        line = quote["lines"][0]
        self.assertEqual(Decimal(line["total"]), Decimal("2777.60"))
        self.assertEqual(Decimal(line["discount_percent"]), Decimal("30"))
        self.assertEqual(Decimal(line["discount_total"]), Decimal("833.28"))
        self.assertEqual(Decimal(quote["total"]), Decimal("1944.32"))
        self.assertEqual(self._invoiced(), Decimal("1944.32"))

    @freeze_time("2026-11-26")
    def test_t7_increase_one_day_later_costs_a_day_of_the_month_less(self):
        self._make_resource(15, datetime.date(2027, 11, 25))

        quote = self._change_limit(20)

        # 11 months back from 25 Nov 2027, and 29 of the 30 days of
        # 25 Nov - 25 Dec: 5 x 2.56 x 11 29/30 = 153.173..., rounded up.
        self.assertEqual(quote["remaining_days"], 364)
        self.assertEqual(Decimal(quote["total"]), Decimal("153.18"))
        self.assertEqual(self._invoiced(), Decimal("153.18"))

    @freeze_time("2026-11-25")
    def test_t8_increase_with_a_three_year_extension(self):
        self._make_resource(5, datetime.date(2028, 10, 23))

        quote, order = self._renew(36, 20)

        self.assertEqual(
            self._totals_by_term(quote),
            {
                # 22 months back from 23 Oct 2028, and 28 of the 30 days of
                # 23 Nov - 23 Dec: 15 x 2.56 x 22 28/30
                RenewalTerms.CURRENT: Decimal("880.64"),
                # Bought time, in months: 20 x 2.56 x 36
                RenewalTerms.EXTENSION: Decimal("1843.20"),
            },
        )
        current = next(
            line for line in quote["lines"] if line["term"] == RenewalTerms.CURRENT
        )
        self.assertEqual(current["days"], 698)
        self.assertEqual(order.cost, Decimal("2723.84"))
        self.assertEqual(self._invoiced(), Decimal("2723.84"))
        self.assertEqual(self.resource.end_date, datetime.date(2031, 10, 23))

    @freeze_time("2026-11-25")
    def test_renewal_estimate_shows_the_days_left_of_the_current_term(self):
        self._make_resource(5, datetime.date(2028, 10, 23))
        self.client.force_authenticate(self.user)

        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 36, "limits": {"storage": 20}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        by_term = {line["term"]: line for line in response.data["components"]}
        current = by_term[RenewalTerms.CURRENT]
        self.assertEqual(current["days"], 698)
        self.assertEqual(current["period_description"], "698 days to 2028-10-23")
        self.assertEqual(Decimal(current["total"]), Decimal("880.64"))
        self.assertEqual(Decimal(current["months_exact"]), Decimal("22.9333333333"))
        extension = by_term[RenewalTerms.EXTENSION]
        self.assertIsNone(extension["days"])
        self.assertEqual(Decimal(extension["months_exact"]), Decimal("36"))
        self.assertEqual(extension["period_description"], "36 months")

    @freeze_time("2026-11-25")
    def test_increase_and_renewal_count_the_current_term_alike(self):
        # The same raise priced by a limit change and by a renewal.
        self._make_resource(5, datetime.date(2028, 10, 23))

        change = self.resource.get_limit_change_quote({"storage": 20})
        renewal = self.resource.get_renewal_quote(12, {"storage": 20})

        current = next(
            line for line in renewal["lines"] if line["term"] == RenewalTerms.CURRENT
        )
        self.assertEqual(change["lines"][0]["total"], current["total"])
        self.assertEqual(change["lines"][0]["quantity"], current["quantity"])

    @freeze_time("2026-11-25")
    def test_decrease_only_is_credited_for_the_days_left(self):
        self._make_resource(20, datetime.date(2027, 11, 25))

        quote = self._change_limit(15)

        # -5 x 2.56 x 12 months
        self.assertEqual(Decimal(quote["total"]), Decimal("-153.60"))
        self.assertEqual(self._invoiced(), Decimal("-153.60"))

    @freeze_time("2026-11-26")
    def test_raise_into_a_discount_tier_and_back_nets_to_nothing(self):
        # A credit is discounted at the rate its capacity was bought at, so
        # raising into a tier and lowering again neither earns nor costs money.
        self._make_resource(
            50, datetime.date(2027, 7, 3), discount_formula="30 if usage >= 100 else 0"
        )

        raised = self._change_limit(200)
        lowered = self._change_limit(50)

        self.assertEqual(Decimal(raised["total"]), Decimal("1944.32"))
        self.assertEqual(Decimal(lowered["total"]), Decimal("-1944.32"))
        self.assertEqual(self._invoiced(), Decimal("0"))

    @freeze_time("2027-07-10")
    def test_no_charge_after_the_end_date(self):
        self._make_resource(50, datetime.date(2027, 7, 3))

        quote = self._change_limit(200)

        self.assertEqual(quote["lines"], [])
        self.assertEqual(Decimal(quote["total"]), Decimal("0"))
        self.assertEqual(self._invoiced(), Decimal("0"))

    @freeze_time("2026-11-25")
    def test_decrease_only_moves_the_end_date_when_staff_chose_so(self):
        self._make_resource(20, datetime.date(2027, 11, 25))
        self.offering.plugin_options = {
            "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM
        }
        self.offering.save()

        quote = self._change_limit(15)

        # No credit; 365 days at 20 TB last 365 x 20 / 15 -> 487 days at 15 TB.
        self.assertEqual(quote["lines"], [])
        self.assertEqual(quote["new_end_date"], datetime.date(2028, 3, 26))
        self.assertEqual(self._invoiced(), Decimal("0"))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2028, 3, 26))
        self.assertIsNotNone(self.resource.end_date_updated_at)

    def _stretching(self, limit, end_date, **kwargs):
        self._make_resource(limit, end_date, **kwargs)
        self.offering.plugin_options = {
            "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM
        }
        self.offering.save()

    @freeze_time("2026-11-26")
    def test_stretch_is_counted_by_the_day(self):
        # 219 days left x 50 / 40 = 273.75 -> 274 days from today.
        self._stretching(50, datetime.date(2027, 7, 3))

        quote = self._change_limit(40)

        self.assertEqual(quote["new_end_date"], datetime.date(2027, 8, 27))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2027, 8, 27))

    @freeze_time("2027-11-24")
    def test_a_day_left_does_not_stretch_into_a_free_month(self):
        # 1 day x 100 / 99 -> 2 days: one more day, not a month.
        self._stretching(100, datetime.date(2027, 11, 25))

        quote = self._change_limit(99)

        self.assertEqual(quote["new_end_date"], datetime.date(2027, 11, 26))

    @freeze_time("2026-11-25")
    def test_a_small_decrease_still_carries_its_value_over(self):
        # 365 x 100 / 97 = 376.3 -> 377 days: 12 days later, nothing forfeited.
        self._stretching(100, datetime.date(2027, 11, 25))

        quote = self._change_limit(97)

        self.assertEqual(quote["new_end_date"], datetime.date(2027, 12, 7))

    @freeze_time("2026-11-25")
    def test_stretch_is_capped_at_the_maximum_renewal_duration(self):
        self._stretching(1000, datetime.date(2027, 11, 25))
        self.offering.components.update(max_renewal_duration=24)

        quote = self._change_limit(1)

        # 1000x the value would last ~1000 years; it moves 24 months at most.
        self.assertEqual(quote["new_end_date"], datetime.date(2029, 11, 25))

    @freeze_time("2026-11-25")
    def test_stretch_without_a_maximum_is_capped_at_fifty_years(self):
        self._stretching(10**6, datetime.date(2027, 11, 25))

        quote = self._change_limit(1)

        self.assertEqual(quote["new_end_date"], datetime.date(2077, 11, 25))

    def _close_invoices(self):
        invoices_models.Invoice.objects.filter(customer=self.offering.customer).update(
            state=invoices_models.Invoice.States.CREATED
        )

    def test_credit_is_not_discounted_when_the_charge_was_not(self):
        # Bought at list price in October; a 30% tier added in November must not
        # shrink the November credit for that capacity.
        with freeze_time("2026-10-26"):
            self._make_resource(200, datetime.date(2027, 7, 3), keep_purchase=True)
            self._close_invoices()
        with freeze_time("2026-11-26"):
            self.plan.components.update(discount_formula="30 if usage >= 100 else 0")

            quote = self._change_limit(50)

            # -150 x 2.56 x 7 7/30 months, nothing discounted to give back.
            self.assertEqual(quote["lines"][0]["days"], 219)
            self.assertEqual(Decimal(quote["total"]), Decimal("-2777.60"))
            self.assertEqual(self._invoiced_this_month(), Decimal("-2777.60"))

    def test_credit_gives_back_the_discount_the_charge_got(self):
        with freeze_time("2026-10-26"):
            self._make_resource(
                200,
                datetime.date(2027, 7, 3),
                discount_formula="30 if usage >= 100 else 0",
                keep_purchase=True,
            )
            invoice = invoices_models.Invoice.objects.get(
                customer=self.offering.customer
            )
            billing_discount.apply_aggregated_volume_discounts(invoice)
            self._close_invoices()
        with freeze_time("2026-11-26"):
            quote = self._change_limit(50)

            # -150 x 2.56 x 7 7/30 months = -2777.60, less the 30% it was
            # charged at.
            self.assertEqual(Decimal(quote["total"]), Decimal("-1944.32"))
            self.assertEqual(self._invoiced_this_month(), Decimal("-1944.32"))

    def test_credit_discount_is_rounded_as_the_invoice_rounds_it(self):
        # 12 TB for 4 of the 31 days of a month: 12 x 2.56 x 4/31 = 3.9638...,
        # 3.97 rounded up; 30% of the unrounded price is 1.189..., 1.19 -- not
        # 30% of 3.97, 1.20.
        with freeze_time("2026-10-26"):
            self._make_resource(
                200,
                datetime.date(2026, 11, 30),
                discount_formula="30 if usage >= 100 else 0",
                keep_purchase=True,
            )
            invoice = invoices_models.Invoice.objects.get(
                customer=self.offering.customer
            )
            billing_discount.apply_aggregated_volume_discounts(invoice)
            self._close_invoices()
        with freeze_time("2026-11-26"):
            quote = self._change_limit(188)

            line = quote["lines"][0]
            self.assertEqual(line["days"], 4)
            self.assertEqual(Decimal(line["total"]), Decimal("-3.97"))
            self.assertEqual(Decimal(line["discount_total"]), Decimal("-1.19"))
            self.assertEqual(Decimal(quote["total"]), Decimal("-2.78"))
            self.assertEqual(self._invoiced_this_month(), Decimal("-2.78"))

    @freeze_time("2027-01-01")
    def test_a_credit_on_the_first_day_of_a_31_day_month_is_what_was_paid(self):
        # 1 Jan to 1 Feb is one calendar month, though 31 days.
        self._make_resource(1000, datetime.date(2027, 2, 1))
        self.plan.components.update(price=Decimal("1"))

        quote = self._change_limit(0)

        self.assertEqual(quote["lines"][0]["days"], 31)
        self.assertEqual(Decimal(quote["lines"][0]["quantity"]), Decimal("-1000"))
        self.assertEqual(Decimal(quote["total"]), Decimal("-1000"))
        self.assertEqual(self._invoiced(), Decimal("-1000"))

    @freeze_time("2027-11-25")
    def test_a_raise_over_a_leap_year_is_charged_twelve_months(self):
        # 366 days to 25 Nov 2028, across 29 Feb: 12 calendar months.
        self._make_resource(15, datetime.date(2028, 11, 25))

        quote = self._change_limit(20)

        self.assertEqual(quote["remaining_days"], 366)
        # 5 x 2.56 x 12
        self.assertEqual(Decimal(quote["total"]), Decimal("153.60"))
        self.assertEqual(self._invoiced(), Decimal("153.60"))

    @freeze_time("2027-11-25")
    def test_a_credit_over_a_leap_year_is_given_twelve_months(self):
        self._make_resource(20, datetime.date(2028, 11, 25))

        quote = self._change_limit(15)

        self.assertEqual(Decimal(quote["total"]), Decimal("-153.60"))
        self.assertEqual(self._invoiced(), Decimal("-153.60"))

    @freeze_time("2027-11-25")
    def test_a_renewal_raise_over_a_leap_year_is_charged_twelve_months(self):
        self._make_resource(15, datetime.date(2028, 11, 25))

        quote = self.resource.get_renewal_quote(12, {"storage": 20})

        current = next(
            line for line in quote["lines"] if line["term"] == RenewalTerms.CURRENT
        )
        self.assertEqual(current["days"], 366)
        self.assertEqual(current["quantity"], Decimal("60"))
        self.assertEqual(current["total"], Decimal("153.60"))

    def test_renewing_with_a_raise_then_lowering_gives_nothing_back(self):
        # Renew at a raised limit, lower it again the same day: the consumer
        # pays at least what renewing at the old limit costs, and at most a
        # cent of rounding per line more. The months credited from today to
        # the new end date are those charged for the rest of the term plus the
        # extension.
        cases = [
            ("2027-06-15", datetime.date(2027, 7, 1), 1),
            ("2027-07-01", datetime.date(2027, 7, 1), 1),
            ("2028-05-31", datetime.date(2028, 12, 28), 2),
            ("2027-01-30", datetime.date(2027, 3, 31), 12),
        ]
        for today, end_date, months in cases:
            with self.subTest(today=today, months=months), freeze_time(today):
                self._make_resource(20, end_date)

                self._renew(months, 30)
                self._change_limit(20)

                # The renewal at 20 TB: 20 x 2.56 x the extension months.
                at_old_limit = Decimal("51.20") * months
                paid = self._invoiced()
                self.assertGreaterEqual(paid, at_old_limit)
                self.assertLessEqual(paid - at_old_limit, Decimal("0.02"))

    def test_a_renewal_completed_later_charges_the_rest_of_the_term_from_then(self):
        with freeze_time("2026-11-26"):
            self._make_resource(50, datetime.date(2027, 7, 3))
            limits = {"storage": 200}
            quote = self.resource.get_renewal_quote(12, limits)
            order = factories.OrderFactory(
                resource=self.resource,
                project=self.project,
                offering=self.offering,
                plan=self.plan,
                state=OrderStates.EXECUTING,
                type=OrderTypes.UPDATE,
                limits=limits,
                attributes={
                    "action": "renew",
                    "extension_months": 12,
                    "old_limits": self.resource.limits,
                    "old_end_date": present(self.resource.end_date).isoformat(),
                    "new_end_date": quote["new_end_date"].isoformat(),
                    "cost_lines": resources_utils.serialize_renewal_lines(
                        quote["lines"]
                    ),
                },
                cost=get_renewal_cost(self.resource, 12, limits),
            )
            # 150 x 2.56 x 7 7/30 for the rest of the term, 200 x 2.56 x 12.
            self.assertEqual(order.cost, Decimal("2777.60") + Decimal("6144.00"))
        with freeze_time("2026-12-02"):
            orders_utils.process_order(order, self.user)

            # 150 x 2.56 x 7 1/30 from the day it completes.
            self.assertEqual(self._invoiced(), Decimal("2700.80") + Decimal("6144"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("2700.80") + Decimal("6144"))
        current, extension = order.attributes["cost_lines"]
        self.assertEqual(current["term"], RenewalTerms.CURRENT)
        self.assertEqual(current["start"], "2026-12-02")
        self.assertEqual(current["days"], 213)
        self.assertEqual(Decimal(current["months_exact"]), Decimal("7.0333333333"))
        self.assertEqual(Decimal(current["total"]), Decimal("2700.80"))
        self.assertEqual(extension["term"], RenewalTerms.EXTENSION)
        self.assertEqual(Decimal(extension["total"]), Decimal("6144.00"))

    def test_renewing_at_a_month_end_then_lowering_gives_nothing_back(self):
        # relativedelta clamps a month end: 31 Jan + 1 month is 28 Feb. The
        # extension is charged its whole months, and a credit over the same
        # span counts it back from 28 Feb, so it never gives more than that.
        cases = [
            ("2027-01-31", datetime.date(2027, 1, 31), 1),
            ("2027-01-15", datetime.date(2027, 1, 30), 1),
            ("2027-01-15", datetime.date(2027, 1, 31), 12),
            ("2028-02-10", datetime.date(2028, 2, 29), 1),
            ("2028-02-10", datetime.date(2028, 2, 29), 12),
            ("2027-03-20", datetime.date(2027, 3, 31), 1),
            ("2027-03-20", datetime.date(2027, 3, 31), 12),
            ("2028-05-31", datetime.date(2028, 8, 31), 2),
        ]
        for today, end_date, months in cases:
            with self.subTest(today=today, months=months), freeze_time(today):
                self._make_resource(20, end_date)

                self._renew(months, 30)
                self._change_limit(20)

                at_old_limit = Decimal("51.20") * months
                self.assertGreaterEqual(self._invoiced(), at_old_limit)

    @freeze_time("2027-01-31")
    def test_a_month_end_renewal_lowered_on_day_one(self):
        self._make_resource(20, datetime.date(2027, 1, 31))

        quote, order = self._renew(1, 30)
        self.assertEqual(self.resource.end_date, datetime.date(2027, 2, 28))
        # The extension is one whole month: 30 x 2.56.
        self.assertEqual(
            self._totals_by_term(quote), {RenewalTerms.EXTENSION: Decimal("76.80")}
        )
        lowered = self._change_limit(20)

        # 31 Jan to 28 Feb counted back from 28 Feb: 28 of the 31 days of
        # 28 Jan - 28 Feb. -10 x 2.56 x 28/31 = -23.12..., rounded up.
        self.assertEqual(Decimal(lowered["total"]), Decimal("-23.13"))
        # 2.47 more than renewing at 20 TB: never in the consumer's favour.
        self.assertEqual(self._invoiced(), Decimal("53.67"))

    def test_month_end_renewals_charge_whole_months(self):
        cases = [
            ("2027-01-30", 1, datetime.date(2027, 2, 28)),
            ("2027-01-30", 12, datetime.date(2028, 1, 30)),
            ("2027-01-31", 1, datetime.date(2027, 2, 28)),
            ("2027-01-31", 12, datetime.date(2028, 1, 31)),
            ("2028-02-29", 1, datetime.date(2028, 3, 29)),
            ("2028-02-29", 12, datetime.date(2029, 2, 28)),
            ("2027-03-31", 1, datetime.date(2027, 4, 30)),
            ("2027-03-31", 12, datetime.date(2028, 3, 31)),
        ]
        for end, months, new_end in cases:
            with self.subTest(end=end, months=months), freeze_time(end):
                self._make_resource(20, datetime.date.fromisoformat(end))

                quote = self.resource.get_renewal_quote(months, {"storage": 20})

                self.assertEqual(quote["new_end_date"], new_end)
                [line] = quote["lines"]
                self.assertEqual(line["quantity"], Decimal(20 * months))
                self.assertEqual(line["total"], Decimal("51.20") * months)

    def test_a_purchase_activated_later_is_charged_and_recorded_from_then(self):
        with freeze_time("2027-01-01"):
            order = self._place_purchase(50, datetime.date(2028, 1, 1))
            # 50 x 2.56 x 12
            self.assertEqual(order.cost, Decimal("1536.00"))
        with freeze_time("2027-01-05"):
            self._activate()

        # 11 months back from 1 Jan 2028, and 27 of the 31 days of 1 Jan -
        # 1 Feb: 50 x 2.56 x 11 27/31 = 1519.48..., rounded up.
        self.assertEqual(self._invoiced(), Decimal("1519.49"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("1519.49"))

    def test_a_purchase_is_charged_to_its_end_date_whatever_length_was_stated(self):
        # The stated length only estimates an order whose term has not started;
        # the purchase is billed for the calendar months from activation to the
        # end date, and the order then shows that.
        with freeze_time("2027-01-01"):
            order = self._place_purchase(
                50, datetime.date(2030, 1, 1), prepaid_duration_months=1
            )
            # 50 x 2.56 x 1, as stated
            self.assertEqual(order.cost, Decimal("128.00"))
            self._activate()

        # 50 x 2.56 x 36
        self.assertEqual(self._invoiced(), Decimal("4608.00"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("4608.00"))

    def test_a_purchase_activated_after_its_end_date_is_charged_nothing(self):
        with freeze_time("2027-01-01"):
            order = self._place_purchase(50, datetime.date(2027, 2, 1))
            self.assertEqual(order.cost, Decimal("128.00"))
        with freeze_time("2027-02-03"):
            with self.assertLogs(
                "waldur_mastermind.invoices.billing", "WARNING"
            ) as logs:
                self._activate()

        self.assertIn("charged nothing", "\n".join(logs.output))
        self.assertEqual(self._invoiced(), Decimal("0"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("0"))

    def _quote_renewal(self, months, limits):
        """A renewal quoted now; the returned function places its order, so
        that the resource can change between the two."""
        quote = self.resource.get_renewal_quote(months, limits)
        old_limits = dict(self.resource.limits)
        old_end_date = self.resource.end_date
        cost = get_renewal_cost(self.resource, months, limits)
        return lambda: factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.EXECUTING,
            type=OrderTypes.UPDATE,
            limits=limits,
            attributes={
                "action": "renew",
                "extension_months": months,
                "old_limits": old_limits,
                "old_end_date": present(old_end_date).isoformat(),
                "new_end_date": quote["new_end_date"].isoformat(),
                "cost_lines": resources_utils.serialize_renewal_lines(quote["lines"]),
            },
            cost=cost,
        )

    @freeze_time("2026-11-26")
    def test_a_lowering_applied_before_a_renewal_is_charged_back(self):
        # 100 TB with 11 months left. A renewal at 100 TB is quoted with no
        # raise; a lowering to 10 TB applies first and credits 90 TB for the
        # term; the renewal then raises 10 -> 100, and is charged for it.
        self._make_resource(100, datetime.date(2027, 10, 26))
        place_renewal = self._quote_renewal(1, {"storage": 100})

        self._change_limit(10)
        order = place_renewal()
        self.assertEqual(order.cost, Decimal("256.00"))
        orders_utils.process_order(order, self.user)
        self.resource.refresh_from_db()

        # -90 x 2.56 x 11 + 90 x 2.56 x 11 + 100 x 2.56 x 1: no gain.
        self.assertEqual(self._invoiced(), Decimal("256.00"))
        order.refresh_from_db()
        # 90 x 2.56 x 11 for the rest of the term, 256 for the extension.
        self.assertEqual(order.cost, Decimal("2534.40") + Decimal("256.00"))
        current, extension = order.attributes["cost_lines"]
        self.assertEqual(current["term"], RenewalTerms.CURRENT)
        self.assertEqual(Decimal(current["current_limit"]), Decimal("10"))
        # The history records what was billed.
        self.assertEqual(
            self.resource.attributes["renewal_history"][-1]["cost"],
            float(order.cost),
        )

    @freeze_time("2026-11-26")
    def test_a_raise_applied_before_a_renewal_is_not_charged_twice(self):
        # 50 TB with 11 months left. A renewal raising to 200 TB is quoted for
        # 150 more; a limit change to 100 TB applies first and is charged 50
        # more; the renewal then charges only 100 -> 200.
        self._make_resource(50, datetime.date(2027, 10, 26))
        place_renewal = self._quote_renewal(1, {"storage": 200})

        self._change_limit(100)
        order = place_renewal()
        orders_utils.process_order(order, self.user)

        # 50 x 2.56 x 11 + 100 x 2.56 x 11 + 200 x 2.56 x 1.
        self.assertEqual(self._invoiced(), Decimal("4736.00"))
        order.refresh_from_db()
        # 100 x 2.56 x 11 for the rest of the term, 512 for the extension.
        self.assertEqual(order.cost, Decimal("2816.00") + Decimal("512.00"))

    def test_a_renewal_is_charged_the_rest_of_the_term_at_its_quoted_price(self):
        with freeze_time("2026-11-26"):
            self._make_resource(50, datetime.date(2027, 7, 3))
            place_renewal = self._quote_renewal(12, {"storage": 200})
            order = place_renewal()
            self.plan.components.update(price=Decimal("3.00"))
        with freeze_time("2026-12-02"):
            orders_utils.process_order(order, self.user)

            # At the quoted 2.56: 150 x 2.56 x 7 1/30, and 200 x 2.56 x 12.
            self.assertEqual(self._invoiced(), Decimal("2700.80") + Decimal("6144"))
        order.refresh_from_db()
        current = order.attributes["cost_lines"][0]
        self.assertEqual(current["term"], RenewalTerms.CURRENT)
        self.assertEqual(Decimal(current["unit_price"]), Decimal("2.56"))

    @freeze_time("2026-11-26")
    def test_a_renewal_reported_after_the_backend_moved_the_end_date(self):
        # A remote backend writes the new end date, then reports the order
        # done: the rest of the term still ends at the old end date, so the
        # extension's months are not charged twice.
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()
        self.resource.end_date = datetime.date(2028, 7, 3)
        self.resource.save()

        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=self.resource, order_type=OrderTypes.UPDATE
            )

        # 150 x 2.56 x 7 7/30 to 3 Jul 2027, and 200 x 2.56 x 12.
        self.assertEqual(self._invoiced(), Decimal("2777.60") + Decimal("6144"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("2777.60") + Decimal("6144"))

    def _apply_renewal_async(self, order, *saves):
        """A backend applies the renewal in ``saves`` -- each a dict of fields
        written in one save -- then reports it done."""
        for fields in saves:
            for name, value in fields.items():
                setattr(self.resource, name, value)
            self.resource.save()
        with self.captureOnCommitCallbacks(execute=True):
            orders_services.complete_order(
                order_or_resource=self.resource, order_type=OrderTypes.UPDATE
            )
        order.refresh_from_db()
        return order

    def _assert_renewal_billed_once(self, order):
        # 150 x 2.56 x 7 7/30 for the rest of the term, 200 x 2.56 x 12.
        self.assertEqual(self._invoiced(), Decimal("2777.60") + Decimal("6144"))
        self.assertEqual(order.cost, Decimal("2777.60") + Decimal("6144"))
        self.assertEqual(order.state, OrderStates.DONE)

    @freeze_time("2026-11-26")
    def test_a_renewal_whose_backend_writes_the_end_date_first(self):
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 200}},
        )

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_a_renewal_whose_backend_writes_the_limits_first(self):
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 200}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_a_renewal_whose_backend_writes_both_in_one_save(self):
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 200}, "end_date": datetime.date(2028, 7, 3)},
        )

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_a_renewal_reported_done_by_the_backend(self):
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(order)

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_a_renewal_processed_at_once(self):
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        orders_utils.process_order(order, self.user)
        order.refresh_from_db()

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_limits_lowered_and_raised_again_after_a_renewal_raise_net_nothing(self):
        # A backend applies the renewal's raise, then lowers and raises the
        # limits again before reporting it done: the lowering is credited and
        # the raise after it charged back, so the round trip nets nothing.
        self._make_resource(50, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 200}},
            {"limits": {"storage": 50}},
            {"limits": {"storage": 200}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        self._assert_renewal_billed_once(order)

    @freeze_time("2026-11-26")
    def test_limits_lowered_and_raised_again_during_an_extension_net_nothing(self):
        # A renewal that only extends: the end date is written, then the limits
        # are lowered (credited to the new end date) and raised again, which
        # is charged back to the same date rather than taken for the renewal.
        self._make_resource(200, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 200})()

        order = self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 50}},
            {"limits": {"storage": 200}},
        )

        # 200 x 2.56 x 12 for the extension; the round trip nets nothing.
        self.assertEqual(self._invoiced(), Decimal("6144"))
        self.assertEqual(order.cost, Decimal("6144"))

    @freeze_time("2026-11-26")
    def test_a_renewal_whose_raise_was_already_applied_charges_no_rest_of_term(self):
        # The limits reached the renewal's before it ran, by a change that was
        # billed: the renewal adds only its extension.
        self._make_resource(50, datetime.date(2027, 7, 3))
        place_renewal = self._quote_renewal(12, {"storage": 200})
        raised = self._change_limit(200)
        order = place_renewal()

        orders_utils.process_order(order, self.user)
        order.refresh_from_db()

        # The raise, 2777.60, once; the extension 6144.
        self.assertEqual(Decimal(raised["total"]), Decimal("2777.60"))
        self.assertEqual(self._invoiced(), Decimal("2777.60") + Decimal("6144"))
        self.assertEqual(order.cost, Decimal("6144"))
        self.assertEqual(
            [line["term"] for line in order.attributes["cost_lines"]],
            [RenewalTerms.EXTENSION],
        )

    @freeze_time("2026-11-26")
    def test_a_renewal_quoted_before_discounts_is_billed_without_one(self):
        self._make_resource(50, datetime.date(2027, 7, 3), discount_formula=TIER)
        order = self._quote_renewal(12, {"storage": 200})()
        # Lines recorded before discounts were quoted carry none.
        for line in order.attributes["cost_lines"]:
            for key in ("discount_percent", "discount_total", "discount_deferred"):
                line.pop(key)
        order.cost = Decimal("2777.60") + Decimal("6144")
        order.save()
        quoted = [dict(line) for line in order.attributes["cost_lines"]]

        orders_utils.process_order(order, self.user)
        order.refresh_from_db()

        self.assertEqual(order.attributes["cost_lines"], quoted)
        self.assertEqual(order.cost, Decimal("2777.60") + Decimal("6144"))
        self.assertEqual(self._invoiced(), order.cost)

    @freeze_time("2027-01-01")
    def test_a_purchase_with_a_component_factor_is_recorded_as_billed(self):
        with mock.patch.object(
            models.Offering,
            "component_factors",
            new_callable=mock.PropertyMock,
            return_value={"storage": 3},
        ):
            order = self._place_purchase(10, datetime.date(2027, 7, 15))
            self._activate()

        # 10 / 3 x 6 14/31 months = 21.5053763441 units x 2.56, rounded up.
        self.assertEqual(self._invoiced(), Decimal("55.06"))
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("55.06"))

    @freeze_time("2027-01-01")
    def test_a_purchase_with_a_stated_length_and_no_end_date(self):
        # Charged for the length stated, not a single month.
        self._make_resource(
            10, None, keep_purchase=True, attributes={"prepaid_duration_months": 3}
        )

        # 10 x 2.56 x 3
        self.assertEqual(self._invoiced(), Decimal("76.80"))

    def test_a_renewal_raise_applied_a_month_before_completion_keeps_its_discount(
        self,
    ):
        # The limits are written on 30 Nov, the renewal reported done on 1 Dec:
        # the rest of the term and the extension land on different invoices,
        # and each still gets the 30% tier of the 200 TB allocation.
        with freeze_time("2026-11-30"):
            self._make_resource(50, datetime.date(2027, 7, 3), discount_formula=TIER)
            order = self._quote_renewal(12, {"storage": 200})()
            self.resource.limits = {"storage": 200}
            self.resource.save()
        with freeze_time("2026-12-01"):
            order = self._apply_renewal_async(
                order, {"end_date": datetime.date(2028, 7, 3)}
            )

        # 150 x 2.56 x 7 3/30 = 2726.40 less 30%, 200 x 2.56 x 12 less 30%.
        self.assertEqual(order.cost, Decimal("1908.48") + Decimal("4300.80"))
        self.assertEqual(self._invoiced(), order.cost)

    @freeze_time("2026-11-26")
    def test_a_stretching_renewal_raises_only_to_the_old_end_date(self):
        # A renewal to 100 TB that lowers from 200 stretches its paid-up term;
        # a lowering to 50 TB applied first is credited, and the renewal then
        # raises 50 -> 100, charged to the old end date only, never over the
        # stretched paid-up period.
        self._make_resource(200, datetime.date(2027, 7, 3))
        self.offering.plugin_options = {
            "renewal_limit_decrease_policy": "stretch_paid_term"
        }
        self.offering.save()
        place_renewal = self._quote_renewal(12, {"storage": 100})
        lowered = self._change_limit(50)
        order = place_renewal()
        self.assertGreater(
            datetime.date.fromisoformat(order.attributes["cost_lines"][0]["start"]),
            datetime.date(2027, 7, 3),
        )

        orders_utils.process_order(order, self.user)
        order.refresh_from_db()

        # -150 x 2.56 x 7 7/30 credited; 50 x 2.56 x 7 7/30 = 925.87 charged
        # back; the extension 100 x 2.56 x 12.
        self.assertEqual(Decimal(lowered["total"]), Decimal("-2777.60"))
        self.assertEqual(order.cost, Decimal("925.87") + Decimal("3072"))
        self.assertEqual(self._invoiced(), Decimal("-2777.60") + order.cost)

    @freeze_time("2026-11-26")
    def test_a_plain_raise_while_a_renewal_runs_is_recorded_on_it(self):
        # An extension-only renewal at 200 TB, placed after a lowering to 50 TB
        # was credited. Its backend writes the end date, then the limits: that
        # raise is not the renewal's own (it raises nothing over the limits it
        # was quoted from), so it is priced as a plain change -- to the old end
        # date, as the extension covers the months after it -- and the
        # renewal order shows that charge, so it costs what was billed.
        self._make_resource(200, datetime.date(2027, 7, 3))
        place_renewal = self._quote_renewal(12, {"storage": 200})
        lowered = self._change_limit(50)
        order = place_renewal()

        order = self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 200}},
        )

        # -150 x 2.56 x 7 7/30 credited, charged back to 3 Jul 2027; 6144 for
        # the extension.
        self.assertEqual(Decimal(lowered["total"]), Decimal("-2777.60"))
        self.assertEqual(order.cost, Decimal("2777.60") + Decimal("6144"))
        self.assertEqual(self._invoiced(), Decimal("6144"))
        current = order.attributes["cost_lines"][0]
        self.assertEqual(current["term"], RenewalTerms.CURRENT)
        self.assertEqual(Decimal(current["total"]), Decimal("2777.60"))

    @freeze_time("2026-11-26")
    def test_a_backend_overshooting_a_renewal_raise_is_charged_the_raise_once(self):
        # A renewal raises 10 -> 20 TB. The backend writes 30, then settles on
        # 20, and does it again: each drop is credited, so the rest of the term
        # comes to the raise of 10 TB once, as if written straight.
        self._make_resource(10, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 20})()
        fair = Decimal(order.attributes["cost_lines"][0]["total"])
        # 10 x 2.56 x 7 7/30
        self.assertEqual(fair, Decimal("185.18"))

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 30}},
            {"limits": {"storage": 20}},
            {"limits": {"storage": 30}},
            {"limits": {"storage": 20}},
            {"limits": {"storage": 30}},
            {"limits": {"storage": 20}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        # 20 x 2.56 x 12 for the extension. The raise is billed as +20 and
        # -10 TB items, each rounded up to the cent: within a cent of fair.
        invoiced = self._invoiced()
        self.assertEqual(invoiced, order.cost)
        self.assertLessEqual(
            abs(invoiced - (fair + Decimal("614.40"))), Decimal("0.01")
        )

    @freeze_time("2026-11-26")
    def test_a_save_raising_one_limit_and_lowering_another_credits_the_drop(self):
        # A renewal raises storage 10 -> 20 TB and keeps ram at 10. The backend
        # overshoots ram to 30, then writes the renewal's limits in one save:
        # storage up, ram down. The ram drop is credited, the storage raise
        # charged, and the ram round trip nets nothing.
        self._make_resource(10, datetime.date(2027, 7, 3))
        ram = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="ram",
            name="RAM",
        )
        factories.PlanComponentFactory(
            plan=self.plan, component=ram, price=Decimal("1")
        )
        models.Resource.objects.filter(pk=self.resource.pk).update(
            limits={"storage": 10, "ram": 10}
        )
        self.resource.refresh_from_db()
        order = self._quote_renewal(12, {"storage": 20, "ram": 10})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 10, "ram": 30}},
            {"limits": {"storage": 20, "ram": 10}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        ram_items = invoices_models.InvoiceItem.objects.filter(
            resource=self.resource,
            plan_component__component=ram,
            details__is_supplementary=True,
        )
        # +20 and -20 RAM x 1 x 7 7/30: the drop is credited. (The extension
        # charges ram's 10 for 12 months as usual.)
        self.assertEqual(
            sum((item.total for item in ram_items), Decimal("0")), Decimal("0")
        )
        self.assertEqual(self._invoiced(), order.cost)

    @freeze_time("2026-11-26")
    def test_a_raise_while_an_extension_runs_is_reverted_at_completion(self):
        # Extension-only renewal at 10 TB. The backend writes the end date and
        # raises to 20; completing the renewal sets its own limits, 10, again.
        # The raise and its reversal net nothing, and the extension is billed
        # at 10.
        self._make_resource(10, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 10})()

        order = self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 20}},
        )

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits, {"storage": 10})
        # 10 x 2.56 x 12
        self.assertEqual(self._invoiced(), Decimal("307.20"))
        self.assertEqual(order.cost, Decimal("307.20"))

    @freeze_time("2026-11-26")
    def test_a_raise_synced_after_a_renewal_is_charged_to_the_new_end_date(self):
        self._make_resource(10, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 10})()
        self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 20}},
        )
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits, {"storage": 10})

        raised = self._change_limit(20)

        # 10 more x 2.56 x 19 7/30 months to 3 Jul 2028, the extension's
        # months included.
        self.assertEqual(Decimal(raised["total"]), Decimal("492.38"))
        self.assertEqual(self._invoiced(), Decimal("307.20") + Decimal("492.38"))

    @freeze_time("2026-11-26")
    def test_a_lowering_while_a_renewal_runs_is_credited_under_stretch(self):
        # The offering stretches a lowered term, but the end date the running
        # renewal wrote is its own: the lowering is credited to the old end
        # date instead, so its value is not lost.
        self._make_resource(20, datetime.date(2027, 7, 3))
        self.offering.plugin_options = {
            "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM
        }
        self.offering.save()
        self._quote_renewal(12, {"storage": 20})()
        self.resource.end_date = datetime.date(2028, 7, 3)
        self.resource.save()

        self.resource.limits = {"storage": 15}
        self.resource.save()

        # -5 x 2.56 x 7 7/30
        self.assertEqual(self._invoiced(), Decimal("-92.59"))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2028, 7, 3))

    @freeze_time("2026-11-26")
    def test_a_plain_raise_recorded_on_a_renewal_keeps_its_discount(self):
        self._make_resource(
            200, datetime.date(2027, 7, 3), discount_formula="10 if usage >= 100 else 0"
        )
        place_renewal = self._quote_renewal(12, {"storage": 200})
        lowered = self._change_limit(50)
        order = place_renewal()

        order = self._apply_renewal_async(
            order,
            {"end_date": datetime.date(2028, 7, 3)},
            {"limits": {"storage": 200}},
        )

        current = order.attributes["cost_lines"][0]
        self.assertEqual(Decimal(current["discount_percent"]), Decimal("10"))
        # The re-raise 2777.60 less 10%, the extension 6144 less 10%.
        self.assertEqual(
            order.cost, Decimal("2777.60") - Decimal("277.76") + Decimal("5529.60")
        )
        self.assertEqual(self._invoiced(), Decimal(lowered["total"]) + order.cost)

    @freeze_time("2026-11-26")
    def test_a_lowering_renewal_whose_backend_writes_the_limits_first(self):
        # A renewal that only lowers, 20 -> 15 TB, gives no credit for the
        # current term, whichever save brings its limits.
        self._make_resource(20, datetime.date(2027, 7, 3))
        order = self._quote_renewal(12, {"storage": 15})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 15}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        # 15 x 2.56 x 12, nothing credited.
        self.assertEqual(self._invoiced(), Decimal("460.80"))
        self.assertEqual(order.cost, Decimal("460.80"))

    @freeze_time("2026-11-26")
    def test_a_renewal_applied_one_component_at_a_time_costs_what_was_billed(self):
        # The renewal raises storage and gpu. The backend writes storage first
        # (not yet the renewal's limits: a plain change, marked with it), then
        # gpu (the renewal's own save). The order shows both charges.
        self._make_resource(10, datetime.date(2027, 7, 3))
        gpu = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="gpu",
            name="GPU",
        )
        factories.PlanComponentFactory(
            plan=self.plan, component=gpu, price=Decimal("10")
        )
        models.Resource.objects.filter(pk=self.resource.pk).update(
            limits={"storage": 10, "gpu": 1}
        )
        self.resource.refresh_from_db()
        order = self._quote_renewal(12, {"storage": 20, "gpu": 2})()

        order = self._apply_renewal_async(
            order,
            {"limits": {"storage": 20, "gpu": 1}},
            {"limits": {"storage": 20, "gpu": 2}},
            {"end_date": datetime.date(2028, 7, 3)},
        )

        current = [
            line
            for line in order.attributes["cost_lines"]
            if line["term"] == RenewalTerms.CURRENT
        ]
        self.assertEqual(
            sorted(line["component_type"] for line in current), ["gpu", "storage"]
        )
        self.assertEqual(self._invoiced(), order.cost)

    @freeze_time("2026-11-26")
    def test_buying_small_and_raising_costs_what_buying_big_does(self):
        self._make_resource(200, datetime.date(2027, 7, 3), keep_purchase=True)
        # 200 x 2.56 x 7 7/30 = 3703.466..., rounded up.
        big = self._invoiced()

        self._make_resource(50, datetime.date(2027, 7, 3), keep_purchase=True)
        self._change_limit(200)
        small_then_raised = self._invoiced()

        self.assertEqual(big, Decimal("3703.47"))
        self.assertEqual(small_then_raised, big)

    @freeze_time("2027-11-25")
    def test_a_purchase_over_a_leap_year_is_twelve_months(self):
        self._make_resource(10, datetime.date(2028, 11, 25), keep_purchase=True)

        # 10 x 2.56 x 12
        self.assertEqual(self._invoiced(), Decimal("307.20"))

    @freeze_time("2026-11-26")
    def test_released_capacity_does_not_lift_another_resource_into_a_tier(self):
        self._make_resource(
            100,
            datetime.date(2027, 7, 3),
            discount_formula="30 if usage >= 100 else 0",
            aggregation=DiscountAggregations.PER_CUSTOMER,
        )
        self._change_limit(10)
        other = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits={"storage": 50},
            end_date=datetime.date(2027, 7, 3),
        )
        other.set_state_ok()
        other.save()

        self._invoiced()

        # 10 + 50 TB held: below the tier, so the new 50 TB gets no discount.
        self.assertFalse(
            invoices_models.InvoiceItem.objects.filter(
                resource=other, details__is_discount=True
            ).exists()
        )

    @freeze_time("2026-11-25")
    def test_decrease_with_the_default_policy_keeps_the_end_date(self):
        self._make_resource(20, datetime.date(2027, 11, 25))

        quote = self._change_limit(15)

        self.assertEqual(quote["new_end_date"], datetime.date(2027, 11, 25))
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.end_date, datetime.date(2027, 11, 25))


class LimitDecreasePolicyAccessTest(test.APITestCase):
    """Only staff choose whether a lowered prepaid limit is credited or moves
    the end date: it decides what the provider refunds."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        factories.ServiceProviderFactory(customer=self.fixture.customer)
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)

    def _set_policy(self, user, value):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_integration"),
            {"plugin_options": {"limit_decrease_policy": value}},
            format="json",
        )

    def test_provider_cannot_choose_what_a_lowered_limit_does(self):
        response = self._set_policy(
            self.fixture.owner, LimitDecreasePolicies.STRETCH_PAID_TERM
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.offering.refresh_from_db()
        self.assertNotIn("limit_decrease_policy", self.offering.plugin_options)

    def test_provider_may_resend_the_policy_staff_chose(self):
        self.offering.plugin_options = {
            "limit_decrease_policy": LimitDecreasePolicies.STRETCH_PAID_TERM
        }
        self.offering.save()
        response = self._set_policy(
            self.fixture.owner, LimitDecreasePolicies.STRETCH_PAID_TERM
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_staff_can_choose_what_a_lowered_limit_does(self):
        response = self._set_policy(
            self.fixture.staff, LimitDecreasePolicies.STRETCH_PAID_TERM
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["limit_decrease_policy"],
            LimitDecreasePolicies.STRETCH_PAID_TERM,
        )
