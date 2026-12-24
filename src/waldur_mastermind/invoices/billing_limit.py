import datetime
import logging
from decimal import Decimal
from typing import Any, cast

from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Case, F, Q, When
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_mastermind.common.utils import parse_datetime
from waldur_mastermind.invoices import billing_discount
from waldur_mastermind.invoices import models as invoice_models
from waldur_mastermind.invoices.structures import (
    InvoiceDetailsDict,
    InvoiceResourceLimitPeriodDict,
)
from waldur_mastermind.invoices.utils import credit_compensation_q
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.billing_utils import (
    get_component_details,
    get_component_name,
    get_invoice_item_name,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    BillingTypes,
    LimitPeriods,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.pricing.conversion import convert_quantity
from waldur_mastermind.marketplace.pricing.periods import get_full_days
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)


def serialize_resource_limit_period(
    start: datetime.datetime, end: datetime.datetime, quantity: float
) -> InvoiceResourceLimitPeriodDict:
    billing_periods = get_full_days(start, end)
    # quantity stays as passed in — it goes back into a JSONField, where a
    # Decimal is not encodable. The total is only ever read back as a string,
    # so compute it in Decimal to keep a fractional quantity out of its binary
    # expansion: 0.1 * 3 must render as 0.3, not 0.30000000000000004.
    total = Decimal(str(quantity)) * billing_periods
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "quantity": quantity,
        "billing_periods": billing_periods,
        "total": str(total),
    }


def serialize_total_limit_period(
    start: datetime.datetime, end: datetime.datetime, quantity
) -> InvoiceResourceLimitPeriodDict:
    """The period of a total-period limit item. Such an item is a one-time
    charge for its quantity, never multiplied by days, so whatever its span
    it is one billing period whose total is the quantity."""
    if isinstance(quantity, Decimal):
        # A change item's quantity is a Decimal, which the details JSONField
        # cannot encode.
        quantity = float(quantity)
        if quantity.is_integer():
            quantity = int(quantity)
    return {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "quantity": quantity,
        "billing_periods": 1,
        "total": str(Decimal(str(quantity))),
    }


# A total-period limit item: a one-time charge or a change of it. The monthly,
# quarterly and annual paths must never adopt one: they rewrite an item's
# quantity from its limit periods, which a one-time charge does not have in
# that sense. Both conditions, because exclude() on a JSON value alone would
# also drop the items that have no such key.
TOTAL_ITEM_Q = Q(details__has_key="limit_period") & Q(
    details__limit_period=LimitPeriods.TOTAL
)


def _in_year(moment: datetime.datetime, year: int) -> datetime.datetime:
    """``moment`` in another year. A 29 February falls on the 28th in a year
    that has none, so a resource created on a leap day keeps an anniversary."""
    try:
        return moment.replace(year=year)
    except ValueError:
        return moment.replace(year=year, day=28)


def signed_limit_quantity(item: invoice_models.InvoiceItem) -> Decimal:
    """The quantity a TOTAL-period limit item adds to the billed total: negative
    for a decrease, as ``LimitPeriodProcessor._is_decrease`` tells one."""
    if LimitPeriodProcessor._is_decrease(item):
        return -item.quantity
    return item.quantity


def signed_limit_quantity_expression() -> Case:
    """``signed_limit_quantity`` as a database expression, for summing many
    items without loading them. Keep it the same rule as ``_is_decrease``: the
    recorded volume's sign when there is one, otherwise the price's."""
    key = billing_discount.DISCOUNT_USAGE_KEY
    # A JSON null reads as no volume, as it does in Python; Postgres would
    # otherwise order null below every number and count it as a decrease.
    has_volume = Q(details__has_key=key) & ~Q(**{f"details__{key}": None})
    return Case(
        When(has_volume & Q(**{f"details__{key}__lt": 0}), then=-F("quantity")),
        When(~has_volume & Q(unit_price__lt=0), then=-F("quantity")),
        default=F("quantity"),
    )


class LimitPeriodProcessor:
    """
    Billing behavior varies by limit period for limit-based components:
    - MONTH: Billed monthly based on limits
    - QUARTERLY: Billed quarterly based on limits
    - ANNUAL: Billed annually based on limits
    - TOTAL: One-time billing for total limit amount
    """

    @classmethod
    def process_creation(
        cls,
        resource: resources_models.Resource,
        plan_component: catalog_models.PlanComponent,
        invoice: invoice_models.Invoice,
        start,
        end,
        order_type,
    ):
        """
        Processes the creation of invoice items for limit-based components,
        handling different limit periods.
        """
        # The callers skip plan components without an offering component.
        offering_component = cast(
            catalog_models.OfferingComponent, plan_component.component
        )
        limit_period = billing_mode.resolve_component(
            offering_component, plan_component.plan
        ).limit_period

        if limit_period == LimitPeriods.TOTAL:
            # For TOTAL, only bill on resource creation.
            if order_type == OrderTypes.CREATE:
                cls._create_invoice_item(resource, plan_component, invoice, start, end)
            return

        if limit_period == LimitPeriods.QUARTERLY and order_type == OrderTypes.CREATE:
            # A new resource is billed its whole current quarter now, on the
            # invoice of the month it is created in, as a monthly or annual
            # limit is billed its period. The monthly invoice bills the
            # quarters after it, in their first month.
            billing_start, billing_end = cls._get_billing_period(
                limit_period, start, resource
            )
            if not cls._period_item(
                resource, offering_component.type, billing_start, billing_end
            ).exists():
                cls._create_invoice_item(
                    resource, plan_component, invoice, billing_start, billing_end
                )
            return

        if not cls._should_process_billing(limit_period, start, resource):
            # Skip billing for this period (e.g., non-quarterly month for a quarterly component)
            return

        # Use the appropriate billing period instead of the default monthly one
        if limit_period in (LimitPeriods.QUARTERLY, LimitPeriods.ANNUAL):
            billing_start, billing_end = cls._get_billing_period(
                limit_period, start, resource
            )
        else:
            # For MONTH, use the period provided by the caller.
            billing_start, billing_end = start, end

        cls._create_invoice_item(
            resource,
            plan_component,
            invoice,
            billing_start,
            billing_end,
        )

    @classmethod
    def process_update(
        cls,
        resource: resources_models.Resource,
        invoice: invoice_models.Invoice,
        component_type: str,
        new_quantity: int,
        old_limit=None,
    ):
        """
        Processes the update of invoice items when resource limits change,
        dispatching to the correct handler based on the limit period.

        ``old_limit`` is the limit before the change. A zero, absent or
        unlimited (-1) limit has no invoice item, so on a plan priced per day
        raising it opens one from the day of the change rather than from the
        start of the billing period.
        """
        offering_component = resource.offering.components.get(type=component_type)
        if cls._limit_period_for(offering_component, resource) == LimitPeriods.TOTAL:
            cls._create_invoice_item_for_total_limit(
                resource,
                invoice,
                component_type,
                new_quantity,
                offering_component,
            )
        else:
            cls._create_or_update_invoice_item(
                resource, invoice, component_type, new_quantity, old_limit
            )

    @classmethod
    def bill_period(cls, resource, plan_component, invoice, date):
        """Bill a limit for the whole period that contains ``date``, whatever
        month the period starts in. Used by the billing simulation."""
        limit_period = cls._limit_period_for(plan_component.component, resource)
        start, end = cls._get_billing_period(limit_period, date, resource)
        cls._create_invoice_item(resource, plan_component, invoice, start, end)

    # -- Private methods --

    @staticmethod
    def _period_item(resource, component_type, start, end):
        """The items that bill ``resource``'s component for the period
        ``start``..``end``, on whichever invoice of the period holds them: a
        quarter's item is on the invoice of its first month, or of the month
        the resource was created in."""
        return (
            invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                details__offering_component_type=component_type,
                unit_price__gte=0,  # exclude compensation items
                start__gte=start,
                end__lte=end,
            )
            .exclude(TOTAL_ITEM_Q)
            .exclude(details__has_key="is_discount")
        )

    @staticmethod
    def _limit_period_for(offering_component, resource) -> str:
        """The limit period the resource's plan bills the component with."""
        return billing_mode.resolve_component(
            offering_component, resource.plan
        ).limit_period

    @classmethod
    def _get_billing_period(
        cls,
        limit_period: str,
        date: datetime.date,
        resource: resources_models.Resource | None = None,
    ) -> tuple[datetime.datetime, datetime.datetime]:
        """
        Get the full billing period (start, end) for a given limit period
        containing the given date.

        For ANNUAL billing, the period is based on the resource's creation
        anniversary (12-month cycle from delivery date), not the calendar year.
        """
        if limit_period == LimitPeriods.QUARTERLY:
            return core_utils.get_quarter_start(date), core_utils.get_quarter_end(date)
        if limit_period == LimitPeriods.ANNUAL and resource:
            # Anniversary-based annual billing: 12-month cycle from resource creation
            anniversary_this_year = _in_year(resource.created, date.year)
            if anniversary_this_year > date:
                start = _in_year(resource.created, date.year - 1)
            else:
                start = anniversary_this_year
            end = _in_year(resource.created, start.year + 1) - datetime.timedelta(
                seconds=1
            )
            return start, end
        # Default to monthly boundaries for MONTH and other recurring limit types.
        return core_utils.month_start(date), core_utils.month_end(date)

    @classmethod
    def _should_process_billing(
        cls,
        limit_period: str,
        date: datetime.date,
        resource: resources_models.Resource | None = None,
    ) -> bool:
        """
        Check if billing should be processed for the given date based on the limit period.

        For ANNUAL billing, billing triggers on the resource's creation anniversary month,
        not on a fixed calendar month.
        """
        if limit_period == LimitPeriods.QUARTERLY:
            # Quarterly billing should only happen in the first month of each quarter:
            # January (Q1), April (Q2), July (Q3), October (Q4)
            return date.month in [1, 4, 7, 10]
        if limit_period == LimitPeriods.ANNUAL:
            # Annual billing triggers on the resource's creation anniversary month.
            return resource is not None and date.month == resource.created.month
        # MONTH, TOTAL are processed every month.
        return True

    @classmethod
    def _create_invoice_item_for_total_limit(
        cls,
        resource: resources_models.Resource,
        invoice: invoice_models.Invoice,
        component_type: str,
        new_quantity: int,
        offering_component: catalog_models.OfferingComponent,
    ):
        """
        Create invoice item for total limit component changes.

        Handles billing for limit-based components with TOTAL limit period.
        Creates incremental charges (positive or negative) based on the
        difference between new quantity and previously billed quantities.

        Uses QUANTITY unit for billing and creates compensation items
        (negative unit_price) for limit decreases, refunded at the volume
        discount the capacity they give back was charged at. Capacity bought
        this month is given back first: that part nets against the month's
        tier volume and gets the month's percent. Capacity bought in an earlier
        month is a credit at the percent its charge got and adds no volume, so
        it never sinks the tier of this month's other charges. Newest capacity
        is given back first, under the plan component and at the unit price it
        was charged at. A charge on an earlier invoice that is still open gives
        that invoice's current estimated percent. A charge and the reversal of
        part of it get discount lines rounded separately, so the net may differ
        by a cent from one line on the net quantity. An unlimited (-1) limit
        bills nothing.

        Args:
            resource: Marketplace resource being processed
            invoice: Invoice to create item in
            component_type: Type of component being processed
            new_quantity: New total limit, as stored in resource.limits
            offering_component: Offering component configuration
        """
        if resource.state != ResourceStates.OK:
            return
        if not resource.plan:
            return
        if new_quantity is None or Decimal(str(new_quantity)) < 0:
            # Unlimited (-1) has no total to bill, as on creation.
            return
        # The first charge is billed on the converted limit (MB to GB for
        # OpenStack tenant RAM and storage, minutes to hours for SLURM), so the
        # already-billed total below is in converted units; the new limit must
        # be in the same units, or a change bills the raw limit against it.
        new_quantity = convert_quantity(
            new_quantity, resource.offering.type, offering_component.type
        )
        related_invoice_items = cls.billed_total_items(resource, component_type)
        if not related_invoice_items:
            # For TOTAL period components, if no previous billing exists,
            # this is likely due to missing CREATE order billing.
            # In this case, bill the full amount to recover proper billing state.
            logger.info(
                "No existing invoice items found for TOTAL period component %s "
                "on resource %s. Billing full amount (%s) to recover from missing CREATE billing.",
                component_type,
                resource.id,
                new_quantity,
            )
            total = 0  # Start from 0 since no previous billing exists
        else:
            total = sum(
                (signed_limit_quantity(item) for item in related_invoice_items),
                Decimal(0),
            )

        # resource.limits is a JSONField, so a fractional limit arrives as a
        # float, while the billed total is a Decimal summed from
        # InvoiceItem.quantity. float - Decimal raises TypeError, which
        # surfaced as a bare HTTP 500 from set_limits once the resource had
        # billing history. Coerce via str() so 0.1 becomes Decimal("0.1")
        # rather than its binary expansion.
        diff = Decimal(str(new_quantity)) - Decimal(total)
        if diff == 0:
            return

        try:
            plan_component = resource.plan.components.get(
                component__type=component_type
            )
        except ObjectDoesNotExist:
            logger.warning(
                "Skipping processing of invoice item %s because "
                "plan component is not defined.",
                component_type,
            )
            return
        start = timezone.now()
        _, end = cls._get_billing_period(
            cls._limit_period_for(offering_component, resource), start, resource
        )

        def create_item(item_plan_component, quantity, price, decrease=False, **extra):
            # The signed limit delta feeds the volume discount aggregation
            # (billing_discount), so a tier evaluates on what the month bought.
            # Its sign, not the price's, tells a decrease from a charge: on a
            # free plan both are priced 0.
            details = get_component_details(resource, item_plan_component)
            details["resource_limit_periods"] = [
                serialize_total_limit_period(start, end, quantity)
            ]
            details["limit_period"] = LimitPeriods.TOTAL
            details[billing_discount.DISCOUNT_USAGE_KEY] = float(
                -quantity if decrease else quantity
            )
            details.update(cast("InvoiceDetailsDict", extra))
            invoice_models.InvoiceItem.objects.create(
                name=f"{get_invoice_item_name(resource)} / {get_component_name(item_plan_component)}",
                resource=resource,
                plan_component=item_plan_component,
                project=resource.project,
                unit_price=-price if decrease else price,
                unit=invoice_models.InvoiceItem.Units.QUANTITY,
                quantity=quantity,
                article_code=offering_component.article_code
                or item_plan_component.plan.article_code,
                invoice=invoice,
                start=start,
                end=end,
                details=details,
                measured_unit=billing_mode.resolve_component(
                    offering_component, item_plan_component.plan
                ).measured_unit,
            )

        if diff > 0:
            create_item(plan_component, diff, plan_component.price)
            return

        # A decrease gives back the newest capacity first, each charge's part
        # under the plan component it was charged under, at the price and the
        # discount it was charged at:
        # - capacity bought this month is a reversal: it carries its negative
        #   volume, so the month's tier is evaluated on the net it bought, and
        #   is discounted at that tier's percent, as the charge it reverses is.
        #   Buying 150 and lowering to 50 within a month bills 50, without a
        #   discount below the tier;
        # - capacity bought in an earlier month, or by a charge that no longer
        #   takes part in this month's tier (its plan component is gone or it
        #   records no volume), is a credit at the percent its charge got, and
        #   adds no volume. A negative volume would sink this month's tier, for
        #   this resource's new charges and, with per-customer aggregation, for
        #   every other resource's too. On a still-open earlier invoice that
        #   percent is the invoice's current estimate.
        # Plan component, quantity, price and marker by what tells parts apart.
        parts: dict[tuple, list[Any]] = {}
        wanted_lines_cache = {}
        for charge, quantity in cls._capacity_given_back(related_invoice_items, -diff):
            if charge is None:
                item_plan_component = plan_component
                price = plan_component.price
                marker = (billing_discount.CREDIT_PERCENT_KEY, "0")
            else:
                item_plan_component = charge.plan_component or plan_component
                price = abs(charge.unit_price)
                if (
                    charge.invoice_id == invoice.id
                    and charge.plan_component_id
                    and billing_discount.DISCOUNT_USAGE_KEY in charge.details
                ):
                    marker = (billing_discount.REVERSAL_KEY, True)
                else:
                    percent = billing_discount.charge_percent(
                        charge, wanted_lines_cache
                    )
                    marker = (billing_discount.CREDIT_PERCENT_KEY, str(percent))
            key = (item_plan_component.pk, price, marker)
            if key in parts:
                parts[key][1] += quantity
            else:
                parts[key] = [item_plan_component, quantity, price, marker]
        for item_plan_component, quantity, price, (key, value) in parts.values():
            create_item(
                item_plan_component, quantity, price, decrease=True, **{key: value}
            )

    @classmethod
    def billed_total_items(cls, resource, component_type) -> list:
        """The items a total-period limit of ``component_type`` on ``resource``
        has been billed with, in billing order; ``signed_limit_quantity``
        summed over them is the already-billed total."""
        # Discount items (estimates on an open invoice, final at close) carry the same
        # offering_component_type; they are bookkeeping lines, not billed
        # quantity, so they must not participate in the already-billed total.
        # has_key (not details__is_discount=True) because exclude() on a JSON
        # value would also drop rows where the key is absent entirely.
        # Credit compensations copy the details of the item they offset, so
        # they match the component type too; a quantity-1 negative line each,
        # they read as one unit given back and put every later change one
        # unit off. They are credit, not billed quantity. `credit` alone does
        # not mark them for good: it is SET_NULL, so a deleted credit would
        # turn each of them back into a unit given back; credit_compensation_q
        # also matches the `is_compensation` mark every writer sets.
        items = (
            invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                details__offering_component_type=component_type,
            )
            .exclude(credit_compensation_q())
            .exclude(details__has_key="is_discount")
        )
        # Items billed under a monthly or daily plan before a plan switch are
        # not part of the total.
        return [
            item
            for item in items.select_related(
                "invoice", "plan_component__component", "plan_component__plan"
            ).order_by("invoice__year", "invoice__month", "id")
            if cls._is_total_item(item)
        ]

    @staticmethod
    def _is_total_item(item) -> bool:
        """Whether a main item bills a total-period limit: one this processor
        wrote, or one whose plan bills the component as a total-period limit.
        Usage billed under a plan of a per-plan component is not."""
        if item.details.get("limit_period") == LimitPeriods.TOTAL:
            return True
        if item.plan_component is None or item.plan_component.component is None:
            # Nothing left to tell by: counted, as it always was.
            return True
        effective = billing_mode.resolve_component(
            item.plan_component.component, item.plan_component.plan
        )
        return (
            effective.billing_type == BillingTypes.LIMIT
            and effective.limit_period == LimitPeriods.TOTAL
        )

    @staticmethod
    def _is_decrease(item) -> bool:
        """Whether a total-period item gives capacity back. Its volume tells,
        as a free plan prices a charge and a decrease alike; an item that
        records none falls back to the sign of its price."""
        volume = item.details.get(billing_discount.DISCOUNT_USAGE_KEY)
        if volume is not None:
            return volume < 0
        return item.unit_price < 0

    @classmethod
    def _capacity_given_back(cls, items, decrease):
        """The charges a decrease of ``decrease`` gives back, newest first, as
        ``(charge, quantity)`` pairs. ``items`` are the total-period items in
        billing order; earlier decreases are replayed the same way, so each
        charge is given back once. ``charge`` is None for any remainder no
        charge covers."""
        lots = []
        for item in items:
            if not cls._is_decrease(item):
                lots.append([item, Decimal(item.quantity)])
                continue
            remaining = Decimal(item.quantity)
            while remaining > 0 and lots:
                taken = min(remaining, lots[-1][1])
                lots[-1][1] -= taken
                remaining -= taken
                if not lots[-1][1]:
                    lots.pop()
        given_back = []
        while decrease > 0 and lots:
            charge, available = lots.pop()
            taken = min(decrease, available)
            given_back.append((charge, taken))
            decrease -= taken
        if decrease > 0:
            given_back.append((None, decrease))
        return given_back

    @classmethod
    @transaction.atomic
    def _create_or_update_invoice_item(
        cls,
        resource: resources_models.Resource,
        invoice: invoice_models.Invoice,
        component_type,
        quantity,
        old_limit=None,
    ):
        """
        Create or update invoice item for limit-based components.

        Determines whether to create a new invoice item or update an existing
        one based on whether an item already exists for the component type.
        Used when resource limits change during billing periods.

        Args:
            source: Marketplace resource being processed
            invoice: Invoice to create/update item in
            component_type: Type of component being processed
            quantity: Limit quantity for the component
        """
        if not resource.plan:
            logger.warning(
                "Skipping processing of invoice item %s because "
                "billing is not enabled for resource.",
                component_type,
            )
            return
        if (
            invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                details__offering_component_type=component_type,
                invoice=invoice,
            )
            .exclude(TOTAL_ITEM_Q)
            .exists()
        ):
            cls._update_invoice_item(resource, component_type, invoice, quantity)
        else:
            now = timezone.now()
            try:
                plan_component = resource.plan.components.get(
                    component__type=component_type
                )
                # Get the offering component to determine appropriate period end
                offering_component = plan_component.component

                start, end = cls._get_billing_period(
                    cls._limit_period_for(offering_component, resource), now, resource
                )

            except ObjectDoesNotExist:
                logger.warning(
                    "Skipping processing of invoice item %s because "
                    "plan component is not defined.",
                    component_type,
                )
                return
            else:
                # For quarterly/annual components, the invoice item may live on
                # an earlier invoice of the billing period: its first month's
                # (e.g., January for Q1), or the month a quarterly resource was
                # created in. Update it there.
                if cls._limit_period_for(offering_component, resource) in (
                    LimitPeriods.QUARTERLY,
                    LimitPeriods.ANNUAL,
                ):
                    period_item = (
                        cls._period_item(resource, component_type, start, end)
                        .filter(invoice__customer=resource.project.customer)
                        .exclude(invoice=invoice)
                        .select_related("invoice")
                        .order_by("-invoice__year", "-invoice__month")
                        .first()
                    )
                    if period_item:
                        cls._update_invoice_item(
                            resource, component_type, period_item.invoice, quantity
                        )
                        return

                # Nothing was billed while the limit was zero, absent or
                # unlimited: charge from the day it was set, the same day an
                # existing item's increase takes effect in _update_invoice_item.
                # Other units charge a started period in full and weight later
                # changes by the item's span, so their item keeps the period.
                if (
                    (not old_limit or old_limit == -1)
                    and plan_component.plan.unit
                    == invoice_models.InvoiceItem.Units.PER_DAY
                ):
                    start = max(
                        start, now.replace(hour=0, minute=0, second=0, microsecond=0)
                    )
                cls._create_invoice_item(resource, plan_component, invoice, start, end)

    @classmethod
    def _update_invoice_item(
        cls,
        resource: resources_models.Resource,
        component_type: str,
        invoice: invoice_models.Invoice,
        new_quantity,
    ):
        """
        Update existing invoice item when resource limits change.

        Updates invoice items for limit-based components when resource limits
        are modified. Creates time-based billing periods to handle limit changes
        during the billing period with appropriate prorating.

        Args:
            source: Marketplace resource being updated
            component_type: Type of component being updated
            invoice: Invoice containing the item to update
            new_quantity: New limit quantity
        """
        if not resource.plan:
            return

        invoice_item = (
            invoice_models.InvoiceItem.objects.filter(
                resource=resource,
                details__offering_component_type=component_type,
                details__plan_uuid=str(resource.plan.uuid),
                invoice=invoice,
                unit_price__gte=0,  # exclude compensation items
            )
            .exclude(TOTAL_ITEM_Q)
            .get()
        )
        resource_limit_periods = invoice_item.details["resource_limit_periods"]
        old_period = resource_limit_periods.pop()
        # Stays JSON-native rather than Decimal: the value is written straight
        # back into details["resource_limit_periods"] by
        # serialize_resource_limit_period, and a Decimal is not JSON encodable.
        old_quantity = float(old_period["quantity"])
        if old_quantity.is_integer():
            old_quantity = int(old_quantity)
        old_start = parse_datetime(old_period["start"])
        today = timezone.now()
        new_quantity = convert_quantity(
            new_quantity, resource.offering.type, component_type
        )
        if old_quantity == new_quantity:
            # Skip update if limit is the same
            return
        if old_quantity > new_quantity:
            old_end = today.replace(hour=23, minute=59, second=59)
            new_start = old_end + datetime.timedelta(seconds=1)
        else:
            new_start = today.replace(hour=0, minute=0, second=0)
            old_end = new_start - datetime.timedelta(seconds=1)
        old_period = serialize_resource_limit_period(old_start, old_end, old_quantity)
        # Get the offering component to determine appropriate period end
        offering_component = resource.offering.components.get(type=component_type)
        _, period_end = cls._get_billing_period(
            cls._limit_period_for(offering_component, resource),
            timezone.now(),
            resource,
        )

        new_period = serialize_resource_limit_period(
            new_start, period_end, new_quantity
        )
        resource_limit_periods.extend([old_period, new_period])
        plan_component = resource.plan.components.get(component__type=component_type)

        unit = plan_component.plan.unit
        if unit == invoice_models.InvoiceItem.Units.PER_DAY:
            # For PER_DAY, _get_total_quantity correctly returns value * days,
            # so summing sub-periods naturally preserves proration.
            invoice_item.quantity = sum(
                cls._get_total_quantity(
                    unit,
                    period["quantity"],
                    parse_datetime(period["start"]),
                    parse_datetime(period["end"]),
                )
                for period in resource_limit_periods
            )
        else:
            # For non-day units (PER_MONTH, PER_QUARTER, etc.),
            # _get_total_quantity returns the raw value regardless of period
            # length. Summing raw values across sub-periods would add old + new
            # limits together instead of prorating. We must weight each
            # sub-period's quantity by its fraction of the total billing period.
            total_days = get_full_days(invoice_item.start, invoice_item.end)
            if total_days > 0:
                invoice_item.quantity = sum(
                    period["quantity"]
                    * get_full_days(
                        parse_datetime(period["start"]),
                        parse_datetime(period["end"]),
                    )
                    / total_days
                    for period in resource_limit_periods
                )
            else:
                invoice_item.quantity = 0

        # Keep the volume-discount basis in sync with the limit change. The
        # basis is the period-weighted average limit: each sub-period's limit
        # weighted by its share of the billing period, matching what the
        # customer is actually charged for (see billing_discount). Only refresh
        # items that already participate in discounting; when the period length
        # is zero the previous basis is kept, mirroring the quantity fallback.
        if billing_discount.DISCOUNT_USAGE_KEY in invoice_item.details:
            total_days = get_full_days(invoice_item.start, invoice_item.end)
            if total_days > 0:
                weighted_limit = sum(
                    period["quantity"]
                    * get_full_days(
                        parse_datetime(period["start"]),
                        parse_datetime(period["end"]),
                    )
                    / total_days
                    for period in resource_limit_periods
                )
                invoice_item.details[billing_discount.DISCOUNT_USAGE_KEY] = float(
                    weighted_limit
                )

        invoice_item.save(update_fields=["details", "quantity"])

    @classmethod
    def _create_invoice_item(
        cls,
        source: resources_models.Resource,
        plan_component: catalog_models.PlanComponent,
        invoice: invoice_models.Invoice,
        start,
        end,
    ):
        """
        Create invoice item for limit-based components with separate discount item.

        Creates invoice items for components with LIMIT billing type based on
        resource limits. Handles different limit periods (MONTH, QUARTERLY, ANNUAL, TOTAL)
        and calculates appropriate quantities and units.

        For TOTAL limit period, uses QUANTITY unit instead of plan unit.
        Includes resource limit periods in details for tracking.

        Args:
            source: Marketplace resource being billed
            plan_component: Plan component to create item for
            invoice: Invoice to add item to
            start: Billing period start date
            end: Billing period end date
        """
        offering_component = plan_component.component
        if not offering_component:
            logger.warning(
                "Skipping invoice item creation for resource %s because "
                "offering component is not set.",
                source,
            )
            return

        effective = billing_mode.resolve_component(
            offering_component, plan_component.plan
        )
        is_total_limit = (
            effective.billing_type == BillingTypes.LIMIT
            and effective.limit_period == LimitPeriods.TOTAL
        )

        # Additional safeguard: TOTAL period components should only be billed once
        # This prevents the bug where TOTAL components get billed multiple times
        if is_total_limit:
            # Check if this component has already been billed for this resource
            existing_items = invoice_models.InvoiceItem.objects.filter(
                resource=source,
                details__offering_component_type=offering_component.type,
            )
            if existing_items.exists():
                logger.warning(
                    "Prevented duplicate billing: TOTAL period component %s on resource %s "
                    "already has existing invoice items. TOTAL components should only be billed once.",
                    offering_component.type,
                    source.id,
                )
                return
        limit = source.limits.get(offering_component.type, 0)
        if not limit or limit == -1:
            return
        details = get_component_details(source, plan_component)
        quantity = convert_quantity(
            limit, source.offering.type, offering_component.type
        )
        serialize_period = (
            serialize_total_limit_period
            if is_total_limit
            else serialize_resource_limit_period
        )
        details["resource_limit_periods"] = [serialize_period(start, end, quantity)]

        unit = plan_component.plan.unit
        if is_total_limit:
            # TOTAL is a one-time charge: the converted limit, no day multiplication
            total_quantity = quantity
            unit = invoice_models.InvoiceItem.Units.QUANTITY
            details["limit_period"] = LimitPeriods.TOTAL
        else:
            total_quantity = cls._get_total_quantity(
                plan_component.plan.unit, quantity, start, end
            )

        # A plan switch closes this plan's item; switching back within the same
        # month must continue that item rather than open a second one, or the
        # customer is charged the monthly fee twice.
        if not is_total_limit and cls._reopen_closed_item(
            source, plan_component, invoice, start, end, quantity
        ):
            return

        # Record the volume that feeds the org-aggregated volume discount: the
        # raw component quantity (the limit), while the discount later applies
        # to the actual line charge (price x duration-multiplied total_quantity).
        # The discount lines are built by billing_discount.
        details[billing_discount.DISCOUNT_USAGE_KEY] = float(quantity)

        invoice_models.InvoiceItem.objects.create(
            name=f"{get_invoice_item_name(source)} / {get_component_name(plan_component)}",
            resource=source,
            plan_component=plan_component,
            project=source.project,
            unit_price=plan_component.price,
            unit=unit,
            quantity=total_quantity,
            article_code=offering_component.article_code
            # The callers bill resources on a plan.
            or cast(catalog_models.Plan, source.plan).article_code,
            invoice=invoice,
            start=start,
            end=end,
            details=details,
            measured_unit=billing_mode.resolve_component(
                offering_component, plan_component.plan
            ).measured_unit,
        )

    @classmethod
    def _reopen_closed_item(
        cls,
        source: resources_models.Resource,
        plan_component: catalog_models.PlanComponent,
        invoice: invoice_models.Invoice,
        start,
        end,
        quantity,
    ) -> bool:
        """Continue an item of the same plan and component closed earlier this month.

        Appends a new limit period from ``start`` and recomputes the quantity
        with the item's own unit rule. Returns False when there is nothing to
        continue, so the caller creates a fresh item.
        """
        # The caller has checked that the plan component has one.
        offering_component = cast(
            catalog_models.OfferingComponent, plan_component.component
        )
        item = (
            invoice_models.InvoiceItem.objects.filter(
                resource=source,
                invoice=invoice,
                details__plan_uuid=plan_component.plan.uuid.hex,
                details__offering_component_type=offering_component.type,
                details__has_key="resource_limit_periods",
                unit_price__gte=0,
                end__lt=start,
            )
            .exclude(TOTAL_ITEM_Q)
            .order_by("-end")
            .first()
        )
        if item is None:
            return False
        periods = item.details["resource_limit_periods"]
        periods.append(serialize_resource_limit_period(start, end, quantity))
        item.details["resource_limit_periods"] = periods
        item.end = end
        item.quantity = item.quantity_from_limit_periods()
        item.save(update_fields=["details", "end", "quantity"])
        logger.info(
            "Reopened invoice item %s for resource %s after a plan switch back.",
            item.pk,
            source.uuid,
        )
        return True

    @classmethod
    def _get_total_quantity(cls, unit, value, start, end):
        """
        Calculate total quantity for billing period based on unit type.

        For per-day billing, multiplies value by number of days in period.
        For other units, returns value as-is.

        Args:
            unit: Billing unit type (PER_DAY, etc.)
            value: Base value to calculate from
            start: Period start date
            end: Period end date

        Returns:
            Total quantity for the billing period
        """
        if unit == invoice_models.InvoiceItem.Units.PER_DAY:
            return value * get_full_days(start, end)
        return value
