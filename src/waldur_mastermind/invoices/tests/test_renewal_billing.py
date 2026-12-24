"""Renewing a prepaid resource bills it as quoted: a raised limit for the rest of
the current term, and the extension at the new limits."""

import datetime
from decimal import Decimal

from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.billing import MarketplaceBillingService
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    DiscountAggregations,
    LimitPeriods,
    OfferingStates,
    OrderStates,
    OrderTypes,
    RenewalTerms,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.utils import get_renewal_cost


class PrepaidRenewalMixin:
    """A prepaid storage allocation of 50 at 4.5 a month, paid until 2024-04-15,
    and the helpers to renew it."""

    def setUp(self):
        self.user = structure_factories.UserFactory(is_staff=True)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE
        )
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="storage",
            name="Storage",
        )
        self.plan = factories.PlanFactory(
            offering=self.offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        factories.PlanComponentFactory(
            plan=self.plan, component=self.component, price=Decimal("4.5")
        )
        self.project = present(self.offering.customer).projects.create(
            name="test-project"
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=self.project,
            limits={"storage": 50},
            end_date=datetime.date(2024, 4, 15),
        )
        self.resource.set_state_ok()
        self.resource.save()

    def _renewal_order(
        self, months, limits=None, state=OrderStates.EXECUTING, with_lines=True
    ):
        new_end_date = datetime.date(2024, 4, 15) + datetime.timedelta(days=31 * months)
        limits = limits or self.resource.limits
        # As the renew action records them; orders placed before it did have none.
        lines = (
            {
                "cost_lines": resources_utils.serialize_renewal_lines(
                    self.resource.get_renewal_quote(months, limits)["lines"]
                )
            }
            if with_lines
            else {}
        )
        return factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=state,
            type=OrderTypes.UPDATE,
            limits=limits,
            attributes={
                "action": "renew",
                "extension_months": months,
                "old_limits": self.resource.limits,
                # As the renew action records it: the end date being extended.
                "old_end_date": present(self.resource.end_date).isoformat(),
                "new_end_date": new_end_date.isoformat(),
                "unit_prices": {"storage": "4.5"},
                **lines,
            },
            cost=get_renewal_cost(self.resource, months, limits),
        )

    def _invoiced_total(self):
        return sum(
            item.total
            for item in invoices_models.InvoiceItem.objects.filter(
                resource=self.resource
            )
        )

    def _renewal_items(self, order):
        return invoices_models.InvoiceItem.objects.filter(
            resource=self.resource, details__renewal_order_uuid=order.uuid.hex
        )

    def _supplementary_items(self):
        return [
            item
            for item in invoices_models.InvoiceItem.objects.filter(
                resource=self.resource
            )
            if item.details.get("is_supplementary")
        ]


@freeze_time("2024-01-15")
class PrepaidRenewalBillingTest(PrepaidRenewalMixin, test.APITestCase):
    def test_renewal_is_invoiced_at_its_quote(self):
        order = self._renewal_order(12)

        orders_utils.process_order(order, self.user)

        items = self._renewal_items(order)
        self.assertEqual(items.count(), 1)
        # 50 x 4.5 x 12
        self.assertEqual(sum(item.total for item in items), Decimal("2700"))
        self.assertEqual(sum(item.total for item in items), order.cost)
        item = items.get()
        self.assertEqual(item.invoice.month, 1)
        self.assertEqual(item.details["extension_months"], 12)
        self.assertEqual(item.details["old_end_date"], "2024-04-15")

    def test_renewal_with_higher_limits_charges_the_rest_of_the_current_term(self):
        before = self._invoiced_total()
        order = self._renewal_order(12, limits={"storage": 60})

        orders_utils.process_order(order, self.user)

        items = self._renewal_items(order)
        current = items.get(details__renewal_term=RenewalTerms.CURRENT)
        extension = items.get(details__renewal_term=RenewalTerms.EXTENSION)
        # The 10 more for the 3 calendar months left of the term: 10 x 4.5 x 3.
        self.assertEqual(current.total, Decimal("135"))
        self.assertEqual(current.details["term_end"], "2024-04-15")
        # The extension at the new limits, in months: 60 x 4.5 x 12.
        self.assertEqual(extension.total, Decimal("3240"))
        self.assertEqual(order.cost, Decimal("3375"))
        self.assertEqual(sum(item.total for item in items), order.cost)
        # Nothing else: the limit-change path does not bill the raise again.
        self.assertEqual(self._invoiced_total() - before, order.cost)
        self.assertEqual(self._supplementary_items(), [])

    def test_renewal_with_lower_limits_gives_no_credit_for_the_current_term(self):
        before = self._invoiced_total()
        order = self._renewal_order(12, limits={"storage": 40})

        orders_utils.process_order(order, self.user)

        # The extension at the new limits only: 40 x 4.5 x 12. The current term
        # is prepaid, so the units dropped from it are not credited.
        self.assertEqual(order.cost, Decimal("2160"))
        self.assertEqual(self._renewal_items(order).count(), 1)
        self.assertEqual(self._invoiced_total() - before, order.cost)
        self.assertEqual(self._supplementary_items(), [])

    def test_asynchronous_renewal_with_higher_limits_is_invoiced_at_its_quote(self):
        before = self._invoiced_total()
        order = self._renewal_order(12, limits={"storage": 60})
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()

        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.UPDATE
        )

        self.assertEqual(order.cost, Decimal("3375"))
        self.assertEqual(self._invoiced_total() - before, order.cost)
        self.assertEqual(self._supplementary_items(), [])

    def test_renewal_after_the_end_date_has_no_current_term_to_charge(self):
        self.resource.end_date = datetime.date(2024, 1, 10)
        self.resource.save()
        order = self._renewal_order(12, limits={"storage": 60})

        orders_utils.process_order(order, self.user)

        # Extended from today at the new limits, with no term left to top up.
        self.assertEqual(order.cost, Decimal("3240"))
        self.assertEqual(self._renewal_items(order).count(), 1)

    def test_renewal_order_placed_before_lines_were_recorded_is_billed_as_quoted(
        self,
    ):
        # Such an order was quoted at the extension alone.
        order = self._renewal_order(12, limits={"storage": 60}, with_lines=False)
        order.cost = Decimal("3240")
        order.save()
        before = self._invoiced_total()

        orders_utils.process_order(order, self.user)

        self.assertEqual(self._invoiced_total() - before, Decimal("3240"))
        self.assertEqual(self._supplementary_items(), [])

    def test_a_renewal_placed_before_lines_were_recorded_is_billed_once(self):
        order = self._renewal_order(12, limits={"storage": 60}, with_lines=False)

        orders_utils.process_order(order, self.user)
        MarketplaceBillingService.handle_renewal(self.resource, order)

        self.assertEqual(self._renewal_items(order).count(), 1)

    def test_renewal_is_invoiced_at_the_price_it_was_quoted_at(self):
        order = self._renewal_order(12)
        plan_component = self.plan.components.get()
        plan_component.price = Decimal("5.5")
        plan_component.save()

        orders_utils.process_order(order, self.user)

        self.assertEqual(order.cost, Decimal("2700"))
        self.assertEqual(
            sum(item.total for item in self._renewal_items(order)), order.cost
        )
        self.assertEqual(self._renewal_items(order).get().unit_price, Decimal("4.5"))

    def test_renewal_order_quoted_with_no_lines_bills_nothing(self):
        order = self._renewal_order(12)
        order.attributes["cost_lines"] = []
        order.save()

        orders_utils.process_order(order, self.user)

        self.assertFalse(self._renewal_items(order).exists())

    def test_renewal_order_without_recorded_prices_uses_the_plan_price(self):
        order = self._renewal_order(12, with_lines=False)
        del order.attributes["unit_prices"]
        order.save()

        orders_utils.process_order(order, self.user)

        self.assertEqual(
            sum(item.total for item in self._renewal_items(order)), Decimal("2700")
        )

    def test_asynchronous_renewal_is_invoiced_once(self):
        order = self._renewal_order(12)
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()

        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.UPDATE
        )
        self.resource.refresh_from_db()
        order.refresh_from_db()
        MarketplaceBillingService.handle_renewal(self.resource, order)

        self.assertEqual(self._renewal_items(order).count(), 1)
        self.assertEqual(
            sum(item.total for item in self._renewal_items(order)), Decimal("2700")
        )

    def test_renewal_of_non_billable_offering_is_not_invoiced(self):
        self.offering.billable = False
        self.offering.save()
        order = self._renewal_order(12)

        orders_utils.process_order(order, self.user)

        self.assertFalse(self._renewal_items(order).exists())

    def test_limit_change_after_a_renewal_is_still_billed(self):
        # set_limits changes limits without an order; the renewal stays the
        # latest update order but did not cause this change.
        orders_utils.process_order(self._renewal_order(12), self.user)
        self.resource.refresh_from_db()

        self.resource.limits = {"storage": 60}
        self.resource.save()

        supplementary = self._supplementary_items()
        self.assertEqual(len(supplementary), 1)
        # 10 more for the months to the renewed end date, 2025-04-22: 15 back
        # from it, and 7 of the 31 days of 22 Dec - 22 Jan.
        self.assertEqual(supplementary[0].quantity, Decimal("152.2580645161"))

    def test_update_order_moving_end_date_without_renewal_bills_as_before(self):
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.EXECUTING,
            type=OrderTypes.UPDATE,
            limits={"storage": 60},
            attributes={
                "old_limits": self.resource.limits,
                "new_end_date": "2024-07-15",
            },
        )
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()

        orders_services.complete_order(
            order_or_resource=self.resource, order_type=OrderTypes.UPDATE
        )

        self.assertFalse(self._renewal_items(order).exists())
        supplementary = self._supplementary_items()
        self.assertEqual(len(supplementary), 1)
        # 10 more for the 6 calendar months to the new end date.
        self.assertEqual(supplementary[0].quantity, 60)

    def test_renewal_with_resource_projects_is_invoiced_the_same(self):
        self.offering.plugin_options = {
            "enable_resource_projects": True,
            "resource_projects_limit_policy": "aggregate",
        }
        self.offering.save()
        models.ResourceProject.objects.create(
            resource=self.resource, name="a", limits={"storage": 30}
        )
        models.ResourceProject.objects.create(
            resource=self.resource, name="b", limits={"storage": 20}
        )
        order = self._renewal_order(12)

        orders_utils.process_order(order, self.user)

        # Billed on the resource's limits; its projects only share them out.
        self.assertEqual(
            sum(item.total for item in self._renewal_items(order)), Decimal("2700")
        )
        self.assertEqual(self._supplementary_items(), [])

    def test_renewal_counts_in_provider_revenue(self):
        provider = factories.ServiceProviderFactory(customer=self.offering.customer)
        orders_utils.process_order(self._renewal_order(12), self.user)

        self.client.force_authenticate(self.user)
        response = self.client.get(
            factories.ServiceProviderFactory.get_url(provider, "revenue")
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # 675 for the original 3 months, 2700 for the renewal
        self.assertEqual(response.json()[0]["total"], 3375.0)

    def test_limit_update_outside_renewal_is_billed_as_before(self):
        self.resource.limits = {"storage": 60}
        self.resource.save()

        supplementary = self._supplementary_items()
        self.assertEqual(len(supplementary), 1)
        # 10 more for the 3 calendar months left of the term
        self.assertEqual(supplementary[0].quantity, 30)
        self.assertFalse(
            invoices_models.InvoiceItem.objects.filter(
                resource=self.resource, details__has_key="renewal_order_uuid"
            ).exists()
        )

    def test_limit_raised_from_zero_is_billed_like_any_other_raise(self):
        self.resource.limits = {"storage": 0}
        self.resource.save()
        invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()

        self.resource.limits = {"storage": 10}
        self.resource.save()

        supplementary = self._supplementary_items()
        self.assertEqual(len(supplementary), 1)
        # 10 more for the 3 calendar months left of the term, as from 50 to 60
        self.assertEqual(supplementary[0].quantity, 30)
        self.assertEqual(supplementary[0].unit_price, Decimal("4.5"))


@freeze_time("2026-11-25")
class RenewalQuoteTest(test.APITestCase):
    """15 TB at 2.56 per TB per month, paid until 25 Nov 2027, renewed on 25 Nov
    2026 for 12 months at 20 TB."""

    def setUp(self):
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
            plan=self.plan, component=component, price=Decimal("2.56")
        )
        project = present(self.offering.customer).projects.create(name="test-project")
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=project,
            limits={"storage": 15},
            end_date=datetime.date(2027, 11, 25),
        )
        self.resource.set_state_ok()
        self.resource.save()

    def test_raise_is_charged_for_the_rest_of_the_term_and_the_extension(self):
        current, extension = self.resource.get_renewal_quote(12, {"storage": 20})[
            "lines"
        ]

        # 5 TB x 2.56 x 12 months, from today to the current end date.
        self.assertEqual(current["term"], RenewalTerms.CURRENT)
        self.assertEqual(current["start"], datetime.date(2026, 11, 25))
        self.assertEqual(current["end"], datetime.date(2027, 11, 25))
        self.assertEqual(current["total"], Decimal("153.60"))
        # 20 TB x 2.56 x 12, from the current end date to the new one.
        self.assertEqual(extension["term"], RenewalTerms.EXTENSION)
        self.assertEqual(extension["start"], datetime.date(2027, 11, 25))
        self.assertEqual(extension["end"], datetime.date(2028, 11, 25))
        self.assertEqual(extension["total"], Decimal("614.40"))
        self.assertEqual(
            get_renewal_cost(self.resource, 12, {"storage": 20}), Decimal("768.00")
        )

    def test_estimate_shows_each_term_on_its_own_line(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": {"storage": 20}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        lines = {line["term"]: line for line in response.json()["components"]}
        self.assertEqual(Decimal(lines["current_term"]["total"]), Decimal("153.60"))
        self.assertEqual(lines["current_term"]["period_end"], "2027-11-25")
        self.assertEqual(Decimal(lines["current_term"]["quantity"]), Decimal("60"))
        self.assertEqual(Decimal(lines["extension"]["total"]), Decimal("614.40"))
        self.assertEqual(Decimal(lines["extension"]["quantity"]), Decimal("240"))
        self.assertEqual(Decimal(response.data["total"]), Decimal("768.00"))

    def test_estimate_without_a_raise_has_no_current_term_line(self):
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": {"storage": 10}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [line["term"] for line in response.data["components"]], ["extension"]
        )
        # 10 TB x 2.56 x 12, no credit for the 5 TB dropped from the paid term.
        self.assertEqual(Decimal(response.data["total"]), Decimal("307.20"))

    def _lower_from_20_tb(self):
        self.resource.limits = {"storage": 20}
        self.resource.save()
        self.offering.plugin_options = {
            "renewal_limit_decrease_policy": "stretch_paid_term"
        }
        self.offering.save()

    def test_lower_limit_is_not_stretched_by_default(self):
        self.resource.limits = {"storage": 20}
        self.resource.save()

        quote = self.resource.get_renewal_quote(12, {"storage": 15})

        # no_credit: the extension starts at the current end date, at 15 TB.
        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))
        self.assertEqual(quote["new_end_date"], datetime.date(2028, 11, 25))
        self.assertEqual(
            get_renewal_cost(self.resource, 12, {"storage": 15}), Decimal("460.80")
        )

    def _add_cores(self):
        """A second prepaid component: 4 cores at 10 per month, with 20 TB, on an
        offering that stretches the paid-up term."""
        self._lower_from_20_tb()
        component = factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.ONE_TIME,
            is_prepaid=True,
            limit_period=LimitPeriods.MONTH,
            type="cores",
            name="Cores",
        )
        factories.PlanComponentFactory(
            plan=self.plan, component=component, price=Decimal("10")
        )
        self.resource.limits = {"storage": 20, "cores": 4}
        self.resource.save()

    def test_lower_limit_spreads_the_paid_term_over_it(self):
        self._lower_from_20_tb()

        quote = self.resource.get_renewal_quote(12, {"storage": 15})

        # 20 TB x 365 days already paid lasts 365 x 20 / 15 = 486.7 -> 487 days
        # at 15 TB; the extension starts there.
        self.assertEqual(quote["paid_up_end_date"], datetime.date(2028, 3, 26))
        self.assertEqual(quote["new_end_date"], datetime.date(2029, 3, 26))
        (extension,) = quote["lines"]
        self.assertEqual(extension["term"], RenewalTerms.EXTENSION)
        self.assertEqual(extension["start"], datetime.date(2028, 3, 26))
        # Charged the extension only, at the new limit: 15 x 2.56 x 12.
        self.assertEqual(extension["total"], Decimal("460.80"))

    def test_lower_limit_renewal_extends_to_the_stretched_end_and_gives_no_credit(
        self,
    ):
        self._lower_from_20_tb()
        before = invoices_models.InvoiceItem.objects.filter(
            resource=self.resource
        ).count()
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12, "limits": {"storage": 15}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)
        self.assertEqual(order.attributes["paid_up_end_date"], "2028-03-26")
        self.assertEqual(order.attributes["new_end_date"], "2029-03-26")
        self.assertEqual(order.cost, Decimal("460.80"))
        order.set_state_executing()
        order.save()

        orders_utils.process_order(order, self.user)

        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits, {"storage": 15})
        self.assertEqual(self.resource.end_date, datetime.date(2029, 3, 26))
        items = invoices_models.InvoiceItem.objects.filter(resource=self.resource)
        self.assertEqual(items.count(), before + 1)
        self.assertFalse(any(item.unit_price < 0 for item in items))
        self.assertEqual(
            sum(
                item.total
                for item in items.filter(details__renewal_order_uuid=order.uuid.hex)
            ),
            Decimal("460.80"),
        )

    def test_estimate_shows_the_stretched_paid_up_end(self):
        self._lower_from_20_tb()
        self.client.force_authenticate(self.user)

        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": {"storage": 15}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        data = response.json()
        self.assertEqual(data["paid_up_end_date"], "2028-03-26")
        self.assertEqual(data["new_end_date"], "2029-03-26")
        self.assertEqual(data["components"][0]["period_start"], "2028-03-26")
        self.assertEqual(Decimal(data["total"]), Decimal("460.80"))

    def test_raise_is_not_stretched(self):
        quote = self.resource.get_renewal_quote(12, {"storage": 20})

        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))
        self.assertEqual(quote["new_end_date"], datetime.date(2028, 11, 25))

    def test_unchanged_limits_are_not_stretched(self):
        quote = self.resource.get_renewal_quote(12)

        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))

    def test_lower_limit_after_the_end_date_is_not_stretched(self):
        self._lower_from_20_tb()
        self.resource.end_date = datetime.date(2026, 11, 1)
        self.resource.save()

        quote = self.resource.get_renewal_quote(12, {"storage": 15})

        self.assertEqual(quote["paid_up_end_date"], datetime.date(2026, 11, 25))
        self.assertEqual(quote["new_end_date"], datetime.date(2027, 11, 25))

    def test_stretch_spans_components_by_value(self):
        self._add_cores()

        # Paid per month: 20 x 2.56 + 4 x 10 = 91.20; new: 15 x 2.56 + 4 x 10 =
        # 78.40. 365 x 91.20 / 78.40 = 424.6 -> 425 days.
        quote = self.resource.get_renewal_quote(12, {"storage": 15, "cores": 4})

        self.assertEqual(
            quote["paid_up_end_date"],
            datetime.date(2026, 11, 25) + datetime.timedelta(days=425),
        )

    def test_component_left_out_of_the_new_limits_keeps_its_limit(self):
        self._add_cores()

        # Only storage is sent; cores keep 4 rather than reading as 0, which
        # would stretch the paid-up period by the cores' whole value.
        quote = self.resource.get_renewal_quote(12, {"storage": 20})

        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))
        cores = next(
            line for line in quote["lines"] if line["component_type"] == "cores"
        )
        self.assertEqual(cores["new_limit"], Decimal(4))

    def test_renew_with_partial_limits_orders_the_full_limits(self):
        self._add_cores()
        self.client.force_authenticate(self.user)

        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12, "limits": {"storage": 15}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)
        self.assertEqual(order.limits, {"storage": 15, "cores": 4})

    def test_raise_and_lower_in_one_order_is_not_stretched(self):
        self._add_cores()

        quote = self.resource.get_renewal_quote(12, {"storage": 15, "cores": 8})

        # The raise is charged for the rest of the term; nothing is stretched.
        self.assertEqual(quote["paid_up_end_date"], datetime.date(2027, 11, 25))
        self.assertEqual(
            sorted((line["component_type"], line["term"]) for line in quote["lines"]),
            [
                ("cores", RenewalTerms.CURRENT),
                ("cores", RenewalTerms.EXTENSION),
                ("storage", RenewalTerms.EXTENSION),
            ],
        )


@freeze_time("2024-01-15")
class RenewalOrderTermsTest(test.APITestCase):
    """A pending renewal's terms stay as quoted when the order is edited or approved.

    Everything goes through the API with the roles permissions.yaml grants.
    """

    def setUp(self):
        for permission in (
            PermissionEnum.APPROVE_ORDER,
            PermissionEnum.CREATE_ORDER,
            PermissionEnum.UPDATE_RESOURCE_LIMITS,
        ):
            CustomerRole.OWNER.add_permission(permission)
        ProjectRole.ADMIN.add_permission(PermissionEnum.CREATE_ORDER)
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE_LIMITS)

        self.staff = structure_factories.UserFactory(is_staff=True)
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
        )
        self.plan = factories.PlanFactory(
            offering=self.offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        factories.PlanComponentFactory(
            plan=self.plan, component=component, price=Decimal("4.5")
        )
        consumer = structure_fixtures.ProjectFixture()
        self.project_admin = consumer.admin
        self.consumer_owner = consumer.owner
        self.provider_owner = structure_factories.UserFactory()
        present(self.offering.customer).add_user(
            self.provider_owner, CustomerRole.OWNER
        )
        factories.ServiceProviderFactory(customer=self.offering.customer)
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=consumer.project,
            limits={"storage": 50},
            end_date=datetime.date(2024, 4, 15),
        )
        self.resource.set_state_ok()
        self.resource.save()

    def _renew(self):
        self.client.force_authenticate(self.project_admin)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)

    def _edit_attributes(self, order, **changes):
        order.refresh_from_db()
        self.client.force_authenticate(self.consumer_owner)
        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"attributes": dict(order.attributes, **changes)},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()

    def _approve_and_complete(self, order, provider_attributes=None):
        self.client.force_authenticate(self.consumer_owner)
        response = self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_consumer")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.provider_owner)
        payload = {"attributes": provider_attributes} if provider_attributes else {}
        response = self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_provider"),
            payload,
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.EXECUTING)
        orders_utils.process_order(order, self.staff)
        order.refresh_from_db()
        self.resource.refresh_from_db()

    def _invoiced_total(self):
        return sum(
            item.total
            for item in invoices_models.InvoiceItem.objects.filter(
                resource=self.resource
            )
        )

    def _assert_renewed_as_quoted(self, order, invoiced_before):
        self.assertEqual(order.state, OrderStates.DONE)
        # 50 x 4.5 x 12
        self.assertEqual(order.cost, Decimal("2700"))
        self.assertEqual(self._invoiced_total() - invoiced_before, order.cost)
        self.assertEqual(self.resource.end_date, datetime.date(2025, 4, 15))

    def test_renewal_is_invoiced_at_its_quote(self):
        order = self._renew()
        before = self._invoiced_total()

        self._approve_and_complete(order)

        self._assert_renewed_as_quoted(order, before)

    def test_renewal_with_higher_limits_is_invoiced_at_its_recorded_lines(self):
        self.client.force_authenticate(self.project_admin)
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12, "limits": {"storage": 60}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order = models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)
        before = self._invoiced_total()

        self._approve_and_complete(order)

        self.assertEqual(
            [line["term"] for line in order.attributes["cost_lines"]],
            [RenewalTerms.CURRENT, RenewalTerms.EXTENSION],
        )
        # 135 for the 3 months left of the term, 3240 for the extension.
        self.assertEqual(order.cost, Decimal("3375"))
        self.assertEqual(self._invoiced_total() - before, order.cost)

    def test_consumer_edit_cannot_change_the_quoted_lines(self):
        order = self._renew()
        quoted = order.attributes["cost_lines"]

        self._edit_attributes(
            order, cost_lines=[dict(quoted[0], unit_price="0", total="0")]
        )

        self.assertEqual(order.attributes["cost_lines"], quoted)

    def test_consumer_edit_keeps_the_quoted_price(self):
        order = self._renew()
        quoted = order.attributes["unit_prices"]

        self._edit_attributes(order, unit_prices={"storage": "0"})

        self.assertEqual(order.attributes["unit_prices"], quoted)
        before = self._invoiced_total()
        self._approve_and_complete(order)
        self._assert_renewed_as_quoted(order, before)

    def test_consumer_edit_with_a_malformed_price_does_not_fail_the_renewal(self):
        order = self._renew()

        self._edit_attributes(order, unit_prices={"storage": "abc"})

        before = self._invoiced_total()
        self._approve_and_complete(order)
        self._assert_renewed_as_quoted(order, before)

    def test_consumer_edit_keeps_the_extension_months(self):
        order = self._renew()

        self._edit_attributes(order, extension_months=1)

        self.assertEqual(order.attributes["extension_months"], 12)
        before = self._invoiced_total()
        self._approve_and_complete(order)
        self._assert_renewed_as_quoted(order, before)

    def test_consumer_edit_keeps_the_new_end_date(self):
        order = self._renew()

        self._edit_attributes(order, new_end_date="2030-04-15")

        before = self._invoiced_total()
        self._approve_and_complete(order)
        self._assert_renewed_as_quoted(order, before)

    def test_consumer_edit_cannot_drop_the_renewal_terms(self):
        order = self._renew()
        terms = dict(order.attributes)
        self.client.force_authenticate(self.consumer_owner)

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"attributes": {"name": terms["name"]}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(order.attributes, terms)

    def test_consumer_edit_cannot_make_a_limit_change_a_renewal(self):
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.PENDING_CONSUMER,
            type=OrderTypes.UPDATE,
            limits={"storage": 60},
            attributes={"old_limits": self.resource.limits},
        )

        self._edit_attributes(
            order,
            action="renew",
            extension_months=60,
            new_end_date="2030-04-15",
            unit_prices={"storage": "0"},
        )

        self.assertEqual(order.attributes, {"old_limits": {"storage": 50}})

    def test_consumer_edit_still_changes_other_attributes(self):
        order = self._renew()

        self._edit_attributes(order, name="renamed")

        self.assertEqual(order.attributes["name"], "renamed")
        self.assertEqual(order.attributes["action"], "renew")

    def test_consumer_cannot_change_a_renewals_limits(self):
        order = self._renew()
        self.client.force_authenticate(self.consumer_owner)

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"limits": {"storage": 60}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        self.assertEqual(order.limits, {"storage": 50})
        before = self._invoiced_total()
        self._approve_and_complete(order)
        self._assert_renewed_as_quoted(order, before)

    def test_consumer_can_resend_a_renewals_own_limits(self):
        order = self._renew()
        self.client.force_authenticate(self.consumer_owner)

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"limits": {"storage": 50}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(order.cost, Decimal("2700"))

    def test_provider_approval_keeps_the_renewal_terms(self):
        order = self._renew()
        terms = dict(order.attributes)
        before = self._invoiced_total()

        self._approve_and_complete(
            order,
            provider_attributes={
                "unit_prices": {"storage": "100"},
                "extension_months": 60,
                "new_end_date": "2030-04-15",
            },
        )

        self.assertEqual(order.attributes, terms)
        self._assert_renewed_as_quoted(order, before)

    def test_provider_approval_cannot_make_a_limit_change_a_renewal(self):
        order = factories.OrderFactory(
            resource=self.resource,
            project=self.resource.project,
            offering=self.offering,
            plan=self.plan,
            state=OrderStates.PENDING_PROVIDER,
            type=OrderTypes.UPDATE,
            limits={"storage": 60},
            attributes={"old_limits": self.resource.limits},
        )
        self.client.force_authenticate(self.provider_owner)

        response = self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_provider"),
            {
                "attributes": {
                    "action": "renew",
                    "extension_months": 60,
                    "new_end_date": "2030-04-15",
                }
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()
        self.assertEqual(order.attributes, {"old_limits": {"storage": 50}})


@freeze_time("2026-11-25")
class RenewalDerivedLimitsTest(test.APITestCase):
    """A renewal is priced at the limits the server applies, derived ones included.

    Backup is the sum of data, both prepaid; 10 of each are paid until
    25 Nov 2027.
    """

    def setUp(self):
        self.user = structure_factories.UserFactory(is_staff=True)
        self.offering = factories.OfferingFactory(
            type=BASIC_OFFERING,
            state=OfferingStates.ACTIVE,
            options={
                "order": ["backup"],
                "options": {
                    "backup": {
                        "type": "component_sum",
                        "label": "Backup",
                        "component_sum_config": {
                            "target_component": "backup",
                            "components": ["data"],
                        },
                    }
                },
            },
        )
        self.plan = factories.PlanFactory(
            offering=self.offering,
            unit=models.Plan.Units.PER_MONTH,
            unit_price=Decimal("0"),
        )
        for component_type, price in (("data", "1"), ("backup", "10")):
            component = factories.OfferingComponentFactory(
                offering=self.offering,
                billing_type=BillingTypes.ONE_TIME,
                is_prepaid=True,
                limit_period=LimitPeriods.MONTH,
                type=component_type,
                name=component_type,
            )
            factories.PlanComponentFactory(
                plan=self.plan, component=component, price=Decimal(price)
            )
        project = present(self.offering.customer).projects.create(name="test-project")
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            plan=self.plan,
            project=project,
            limits={"data": 10, "backup": 10},
            end_date=datetime.date(2027, 11, 25),
        )
        self.resource.set_state_ok()
        self.resource.save()
        self.client.force_authenticate(self.user)

    def _renew(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12, "limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)

    def _renew_without_limits(self):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.Order.objects.get(resource=self.resource, type=OrderTypes.UPDATE)

    def _estimate(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return Decimal(response.data["total"])

    def _priced_limits(self, order, term):
        return {
            line["component_type"]: Decimal(line["new_limit"])
            for line in order.attributes["cost_lines"]
            if line["term"] == term
        }

    def test_a_derived_limit_sent_lower_is_priced_at_the_derived_value(self):
        order = self._renew({"backup": 1})

        self.assertEqual(order.limits, {"data": 10, "backup": 10})
        self.assertEqual(
            self._priced_limits(order, RenewalTerms.EXTENSION),
            {"data": Decimal("10"), "backup": Decimal("10")},
        )
        # (10 x 1 + 10 x 10) x 12
        self.assertEqual(order.cost, Decimal("1320"))
        self.assertEqual(order.attributes["paid_up_end_date"], "2027-11-25")

    def test_a_derived_limit_sent_lower_cannot_stretch_the_paid_term(self):
        self.offering.plugin_options = {
            "renewal_limit_decrease_policy": "stretch_paid_term"
        }
        self.offering.save()

        order = self._renew({"backup": 1})

        self.assertEqual(order.attributes["paid_up_end_date"], "2027-11-25")
        self.assertEqual(order.attributes["new_end_date"], "2028-11-25")

    def test_a_raise_that_changes_a_sum_charges_the_sum_too(self):
        order = self._renew({"data": 20})

        self.assertEqual(order.limits, {"data": 20, "backup": 20})
        self.assertEqual(
            self._priced_limits(order, RenewalTerms.CURRENT),
            {"data": Decimal("20"), "backup": Decimal("20")},
        )
        # Current term: 10 x 1 x 12 + 10 x 10 x 12; extension: (20 + 200) x 12.
        self.assertEqual(order.cost, Decimal("1320") + Decimal("2640"))

    def test_estimate_prices_the_derived_limits(self):
        self.assertEqual(self._estimate({"backup": 1}), Decimal("1320"))
        self.assertEqual(self._estimate({"data": 20}), Decimal("3960"))

    def test_estimate_lines_carry_the_derived_limits(self):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": {"backup": 1}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {
                line["component_type"]: line["new_limit"]
                for line in response.data["components"]
            },
            {"data": 10, "backup": 10},
        )

    def test_a_renewal_without_limits_is_priced_at_the_rederived_limits(self):
        # Stored before the sum option existed, so out of step with it.
        self.resource.limits = {"data": 10, "backup": 1}
        self.resource.save()

        order = self._renew_without_limits()

        self.assertEqual(order.limits, {"data": 10, "backup": 10})
        self.assertEqual(
            self._priced_limits(order, RenewalTerms.EXTENSION),
            {"data": Decimal("10"), "backup": Decimal("10")},
        )
        # Backup rises from the 1 paid for to 10: 9 x 10 x 12 for the rest of
        # the term, plus the extension at (10 x 1 + 10 x 10) x 12.
        self.assertEqual(order.cost, Decimal("1080") + Decimal("1320"))

    def test_a_formula_derived_limit_sent_lower_is_priced_at_the_formula(self):
        self.offering.options = {
            "order": ["size"],
            "options": {
                "size": {
                    "type": "component_formula",
                    "label": "Size",
                    "component_formula_config": {
                        "targets": [
                            {"component_type": "backup", "formula": "input * 2"}
                        ]
                    },
                }
            },
        }
        self.offering.save()
        self.resource.attributes = {"size": 5}
        self.resource.save()

        order = self._renew({"backup": 1})

        self.assertEqual(order.limits, {"data": 10, "backup": 10})
        self.assertEqual(order.cost, Decimal("1320"))


@freeze_time("2024-01-15")
class RenewalVolumeDiscountTest(PrepaidRenewalMixin, test.APITestCase):
    """A renewal takes part in the plan component's volume discount the way the
    first charge does, thresholded on the allocation rather than on its months."""

    def setUp(self):
        super().setUp()
        self.plan_component = self.plan.components.get()
        self.plan_component.discount_formula = "10 if usage >= 100 else 0"
        self.plan_component.save()
        # The allocation's first charge stays on this month's invoice: it is the
        # same allocation as the renewal, so it must not add to its volume.

    def _discount_lines(self, order):
        invoice = self._renewal_items(order).first().invoice
        billing_discount.apply_aggregated_volume_discounts(invoice)
        renewal_items = {item.uuid.hex: item for item in self._renewal_items(order)}
        return {
            renewal_items[line.details["discount_of_item"]]: line
            for line in invoice.items.filter(details__is_discount=True)
            if line.details["discount_of_item"] in renewal_items
        }

    def test_renewal_at_or_above_the_threshold_is_discounted(self):
        self.resource.limits = {"storage": 120}
        self.resource.save()
        order = self._renewal_order(12)

        orders_utils.process_order(order, self.user)

        lines = self._discount_lines(order)
        extension = self._renewal_items(order).get()
        # 10% of 120 x 4.5 x 12.
        self.assertEqual(lines[extension].total, Decimal("-648"))
        self.assertEqual(lines[extension].details["aggregated_usage"], 120.0)

    def test_raise_across_the_threshold_discounts_both_terms(self):
        order = self._renewal_order(12, limits={"storage": 120})

        orders_utils.process_order(order, self.user)

        lines = self._discount_lines(order)
        items = self._renewal_items(order)
        current = items.get(details__renewal_term=RenewalTerms.CURRENT)
        extension = items.get(details__renewal_term=RenewalTerms.EXTENSION)
        # The raise adds no volume of its own: the tier is the new allocation.
        self.assertEqual(lines[extension].details["aggregated_usage"], 120.0)
        self.assertEqual(lines[extension].total, -extension.total / 10)
        self.assertEqual(lines[current].details["aggregated_usage"], 120.0)
        self.assertEqual(lines[current].total, -quantize_price(current.total / 10))

    def test_months_do_not_count_towards_the_threshold(self):
        # 50 for 12 months bills a quantity of 600, still a 50 allocation.
        order = self._renewal_order(12)

        orders_utils.process_order(order, self.user)

        self.assertEqual(self._discount_lines(order), {})
        self.assertEqual(
            self._renewal_items(order)
            .get()
            .details[billing_discount.DISCOUNT_USAGE_KEY],
            50.0,
        )

    def test_plan_component_without_a_formula_is_not_discounted(self):
        self.plan_component.discount_formula = ""
        self.plan_component.save()
        order = self._renewal_order(12, limits={"storage": 120})

        orders_utils.process_order(order, self.user)

        self.assertEqual(self._discount_lines(order), {})

    def test_renewal_order_placed_before_lines_were_recorded_is_billed_as_quoted(
        self,
    ):
        order = self._renewal_order(12, limits={"storage": 120}, with_lines=False)

        orders_utils.process_order(order, self.user)

        extension = self._renewal_items(order).get()
        self.assertNotIn(billing_discount.DISCOUNT_USAGE_KEY, extension.details)
        self.assertEqual(self._discount_lines(order), {})

    def test_renewal_order_quoted_before_discounts_is_billed_as_quoted(self):
        order = self._renewal_order(12, limits={"storage": 120})
        # As the order recorded its lines before discounts were quoted.
        for line in order.attributes["cost_lines"]:
            for key in ("discount_percent", "discount_total", "discount_deferred"):
                line.pop(key)
        order.save()

        orders_utils.process_order(order, self.user)

        self.assertEqual(self._discount_lines(order), {})

    def test_two_renewals_in_a_month_count_the_allocation_once(self):
        # Two 1-month renewals of 60 in one month are still a 60 allocation.
        self.resource.limits = {"storage": 60}
        self.resource.save()
        first = self._renewal_order(1)
        orders_utils.process_order(first, self.user)
        self.resource.refresh_from_db()
        second = self._renewal_order(1)
        orders_utils.process_order(second, self.user)

        self.assertEqual(self._discount_lines(first), {})
        self.assertEqual(self._discount_lines(second), {})


@freeze_time("2024-01-15")
class RenewalVolumeDiscountQuoteTest(PrepaidRenewalMixin, test.APITestCase):
    """The consumer is quoted the volume discount the invoice will give: exactly
    when it is computed per resource, as a note when it is aggregated over the
    customer's resources."""

    def setUp(self):
        super().setUp()
        self.plan_component = self.plan.components.get()
        self.plan_component.discount_formula = "10 if usage >= 100 else 0"
        self.plan_component.discount_aggregation = DiscountAggregations.PER_RESOURCE
        self.plan_component.save()
        invoices_models.InvoiceItem.objects.filter(resource=self.resource).delete()
        self.client.force_authenticate(self.user)

    def _estimate(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "estimate_renewal"),
            {"extension_months": 12, "limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def _renew(self, limits):
        response = self.client.post(
            factories.ResourceFactory.get_url(self.resource, "renew"),
            {"extension_months": 12, "limits": limits},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return models.Order.objects.get(uuid=response.data["order_uuid"])

    def test_estimate_quotes_a_per_resource_discount(self):
        estimate = self._estimate({"storage": 120})

        lines = {line["term"]: line for line in estimate["components"]}
        extension = lines[RenewalTerms.EXTENSION]
        current = lines[RenewalTerms.CURRENT]
        # 120 x 4.5 x 12 = 6480, less 10%.
        self.assertEqual(Decimal(extension["total"]), Decimal("6480"))
        self.assertEqual(Decimal(extension["discount_percent"]), Decimal("10"))
        self.assertEqual(Decimal(extension["discount_total"]), Decimal("648"))
        # The raise for the rest of the term is discounted at the same tier.
        self.assertEqual(Decimal(current["discount_percent"]), Decimal("10"))
        self.assertGreater(Decimal(current["discount_total"]), 0)
        self.assertEqual(
            Decimal(estimate["discount_total"]),
            Decimal(extension["discount_total"]) + Decimal(current["discount_total"]),
        )
        self.assertEqual(
            Decimal(estimate["total"]),
            Decimal(estimate["subscription_total"])
            - Decimal(estimate["discount_total"]),
        )
        self.assertFalse(estimate["discount_deferred"])

    def test_below_the_threshold_nothing_is_quoted(self):
        estimate = self._estimate({"storage": 50})

        self.assertEqual(Decimal(estimate["discount_total"]), 0)
        self.assertEqual(
            Decimal(estimate["total"]), Decimal(estimate["subscription_total"])
        )
        self.assertFalse(estimate["discount_deferred"])

    def test_order_cost_matches_the_invoice(self):
        estimate = self._estimate({"storage": 120})
        order = self._renew({"storage": 120})

        self.assertEqual(order.cost, Decimal(estimate["total"]))
        orders_utils.process_order(order, self.user)
        invoice = self._renewal_items(order).first().invoice
        billing_discount.apply_aggregated_volume_discounts(invoice)

        # The renewal items at their price, and the invoice's discount lines for
        # them, come to what the order was quoted.
        self.assertEqual(self._invoiced_total(), order.cost)

    def test_per_customer_discount_is_only_flagged(self):
        self.plan_component.discount_aggregation = DiscountAggregations.PER_CUSTOMER
        self.plan_component.save()

        estimate = self._estimate({"storage": 120})
        order = self._renew({"storage": 120})

        self.assertTrue(estimate["discount_deferred"])
        self.assertEqual(Decimal(estimate["discount_total"]), 0)
        self.assertEqual(order.cost, Decimal(estimate["subscription_total"]))

    def test_renewal_in_the_month_of_purchase_is_invoiced_as_quoted(self):
        # The first charge of the 50 is on this month's invoice too.
        MarketplaceBillingService.handle_resource_creation(self.resource)
        order = self._renew({"storage": 120})

        orders_utils.process_order(order, self.user)
        invoice = self._renewal_items(order).first().invoice
        billing_discount.apply_aggregated_volume_discounts(invoice)

        renewal_items = list(self._renewal_items(order))
        discounts = invoice.items.filter(
            details__discount_of_item__in=[item.uuid.hex for item in renewal_items]
        )
        self.assertEqual(
            sum(item.total for item in renewal_items)
            + sum(line.total for line in discounts),
            order.cost,
        )
        # The allocation counted once, at 120: not 50 + 120.
        self.assertEqual(discounts.first().details["aggregated_usage"], 120.0)
