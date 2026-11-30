"""What a prepaid allocation is charged when its limit changes or it is renewed,
end to end: the figure the consumer is quoted and the invoice it gets.

Storage at 2.56 per TB per month (30.72 per TB per year). Time left on the
current term is counted in months, a partial month as a whole one, the way the
purchase and the extension are:

- a raised limit pays the difference x 2.56 x the months to the current end;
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

from freezegun import freeze_time
from rest_framework import status, test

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
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories


class PrepaidScenarioMixin:
    def _make_resource(
        self,
        limit,
        end_date,
        discount_formula="",
        aggregation=DiscountAggregations.PER_RESOURCE,
        keep_purchase=False,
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
        self.project = self.offering.customer.projects.create(name="test-project")
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits={"storage": limit},
            end_date=end_date,
        )
        self.resource.set_state_ok()
        self.resource.save()
        if not keep_purchase:
            # The purchase is charged elsewhere; each scenario counts only its own.
            invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()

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
                "old_end_date": self.resource.end_date.isoformat(),
                "new_end_date": quote["new_end_date"].isoformat(),
                "cost_lines": resources_utils.serialize_renewal_lines(quote["lines"]),
            },
            cost=self.resource.get_renewal_cost(months, limits),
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
                # 5 x 2.56 x 12 months to 25 Nov 2027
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
        self.assertEqual(quote["remaining_months"], 12)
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
    def test_t6_volume_increase_counts_the_partial_month(self):
        self._make_resource(50, datetime.date(2027, 7, 3))

        quote = self._change_limit(200)

        # 26 Nov 2026 to 3 Jul 2027 is 7 months and 7 days: 8 months.
        # 150 x 2.56 x 8
        self.assertEqual(quote["remaining_months"], 8)
        self.assertEqual(Decimal(quote["total"]), Decimal("3072.00"))
        self.assertEqual(self._invoiced(), Decimal("3072.00"))

    @freeze_time("2026-11-26")
    def test_t6_volume_increase_gets_the_volume_discount_of_the_new_allocation(self):
        self._make_resource(
            50, datetime.date(2027, 7, 3), discount_formula="30 if usage >= 100 else 0"
        )

        quote = self._change_limit(200)

        # 150 x 2.56 x 8 = 3072, less 30% for a 200 TB allocation = 2150.40.
        line = quote["lines"][0]
        self.assertEqual(Decimal(line["total"]), Decimal("3072.00"))
        self.assertEqual(Decimal(line["discount_percent"]), Decimal("30"))
        self.assertEqual(Decimal(line["discount_total"]), Decimal("921.60"))
        self.assertEqual(Decimal(quote["total"]), Decimal("2150.40"))
        self.assertEqual(self._invoiced(), Decimal("2150.40"))

    @freeze_time("2026-11-26")
    def test_t7_increase_one_day_later_costs_the_same(self):
        self._make_resource(15, datetime.date(2027, 11, 25))

        quote = self._change_limit(20)

        # 11 months and 30 days left: 12 months, 5 x 2.56 x 12.
        self.assertEqual(quote["remaining_months"], 12)
        self.assertEqual(Decimal(quote["total"]), Decimal("153.60"))
        self.assertEqual(self._invoiced(), Decimal("153.60"))

    @freeze_time("2026-11-25")
    def test_t8_increase_with_a_three_year_extension(self):
        self._make_resource(5, datetime.date(2028, 10, 23))

        quote, order = self._renew(36, 20)

        self.assertEqual(
            self._totals_by_term(quote),
            {
                # 22 months and 28 days left: 23 months, 15 x 2.56 x 23
                RenewalTerms.CURRENT: Decimal("883.20"),
                # 20 x 2.56 x 36
                RenewalTerms.EXTENSION: Decimal("1843.20"),
            },
        )
        self.assertEqual(order.cost, Decimal("2726.40"))
        self.assertEqual(self._invoiced(), Decimal("2726.40"))
        self.assertEqual(self.resource.end_date, datetime.date(2031, 10, 23))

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
    def test_decrease_only_is_credited_for_the_months_left(self):
        self._make_resource(20, datetime.date(2027, 11, 25))

        quote = self._change_limit(15)

        # -5 x 2.56 x 12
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

        self.assertEqual(Decimal(raised["total"]), Decimal("2150.40"))
        self.assertEqual(Decimal(lowered["total"]), Decimal("-2150.40"))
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

            # -150 x 2.56 x 8, nothing discounted to give back.
            self.assertEqual(Decimal(quote["total"]), Decimal("-3072.00"))
            self.assertEqual(self._invoiced_this_month(), Decimal("-3072.00"))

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

            # -150 x 2.56 x 8 = -3072, less the 30% it was charged at.
            self.assertEqual(Decimal(quote["total"]), Decimal("-2150.40"))
            self.assertEqual(self._invoiced_this_month(), Decimal("-2150.40"))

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
