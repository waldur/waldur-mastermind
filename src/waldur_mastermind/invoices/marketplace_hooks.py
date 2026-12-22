"""Hooks registered by ``waldur_mastermind.invoices`` into ``waldur_mastermind.marketplace``.

Keeping these registrations in ``invoices`` allows ``waldur_mastermind.marketplace``
to remain independent of ``waldur_mastermind.invoices``.
"""

import datetime
import logging
from decimal import Decimal
from typing import Any

from dateutil.relativedelta import relativedelta
from django.db.models import (
    ExpressionWrapper,
    F,
    IntegerField,
    OuterRef,
    Q,
    Sum,
)
from django.db.models.functions import Coalesce
from rest_framework import serializers as drf_serializers

from waldur_core.core import contributions, filter_contributions
from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace import dependents as marketplace_dependents
from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.catalog import (
    api_extensions as catalog_api_extensions,
)
from waldur_mastermind.marketplace.enums import LimitPeriods
from waldur_mastermind.marketplace.resources import (
    provider_consumer_serializers as resources_provider_consumer_serializers,
)
from waldur_mastermind.marketplace.resources.utils import MoveResourceException

from . import billing, billing_discount, models, serializers, utils
from .billing_limit import signed_limit_quantity_expression

logger = logging.getLogger(__name__)


def _handle_resource_renewal(resource, order) -> None:
    billing.MarketplaceBillingService.handle_renewal(resource, order)


def _move_resource_invoice_items(resource, old_project, target_project) -> None:
    touched_invoice_ids = set()
    for invoice_item in models.InvoiceItem.objects.filter(
        resource=resource,
        invoice__state__in=models.Invoice.States.MUTABLE_STATES,
        project=old_project,
    ):
        start_invoice = invoice_item.invoice

        target_invoice, _ = billing.MarketplaceBillingService.get_or_create_invoice(
            target_project.customer,
            date=datetime.date(
                year=start_invoice.year, month=start_invoice.month, day=1
            ),
        )

        if target_invoice.state not in models.Invoice.States.MUTABLE_STATES:
            raise MoveResourceException(
                "Resource moving is not possible, "
                "because invoice items moving is not possible."
            )

        invoice_item.project = target_project
        invoice_item.project_uuid = target_project.uuid.hex
        invoice_item.project_name = target_project.name
        invoice_item.invoice = target_invoice
        invoice_item.save(
            update_fields=["project", "project_uuid", "project_name", "invoice"]
        )

        start_invoice.update_cache()
        target_invoice.update_cache()
        touched_invoice_ids.update((start_invoice.pk, target_invoice.pk))

    # The resource's estimated discount lines moved with it, still at the old
    # customer's rate, and the lines it leaves behind were computed with its
    # volume included: both customers' open invoices are off until rebuilt.
    if touched_invoice_ids:
        billing_discount.refresh_open_invoices(
            models.Invoice.objects.filter(pk__in=touched_invoice_ids)
        )


def _has_recent_invoice_items(resource, since) -> bool:
    return models.InvoiceItem.objects.filter(
        invoice__created__gt=since, resource=resource
    ).exists()


def _has_mutable_invoice_for_period(customer, year: int, month: int) -> bool:
    invoice = models.Invoice.objects.filter(
        customer=customer,
        year=year,
        month=month,
    ).first()
    return bool(invoice) and invoice.state in models.Invoice.States.MUTABLE_STATES


def _allocation_items(component):
    """The invoice items of ``component`` that bill its limit.

    Volume-discount lines carry the same plan component, with quantity 1 each;
    they are bookkeeping, not allocation. Credit compensations carry no plan
    component today, and are excluded in case one does.
    """
    return (
        models.InvoiceItem.objects.filter(plan_component__component=component)
        .exclude(utils.credit_compensation_q())
        # has_key, not details__is_discount=True: excluding on a JSON value
        # would also drop the items that have no such key.
        .exclude(details__has_key="is_discount")
    )


def _get_historical_allocated_for_component(
    component, year: int, month: int
) -> Decimal:
    target_date = datetime.date(year, month, 1)

    # Rule A: TOTAL Limits (Incremental billing)
    # Each change is billed as a delta; a decrease is a positive quantity with
    # a negated price, so the cumulative sum takes the sign the billing code
    # gives it, not the stored quantity's.
    if component.limit_period == LimitPeriods.TOTAL:
        totals = (
            _allocation_items(component)
            .filter(
                # All years before the target year, OR earlier/same month in the target year
                Q(invoice__year__lt=year)
                | Q(invoice__year=year, invoice__month__lte=month)
            )
            .aggregate(total=Sum(signed_limit_quantity_expression()))
        )
        return Decimal(str(totals["total"] or 0))

    # Rule B: QUARTERLY or ANNUAL Limits
    # Invoice items are only generated in the first month of the cycle.
    # To find the limit for an off-cycle month, we look back through the cycle window.
    if component.limit_period in (LimitPeriods.QUARTERLY, LimitPeriods.ANNUAL):
        months_back = 3 if component.limit_period == LimitPeriods.QUARTERLY else 12
        cycle_start = target_date - relativedelta(months=months_back - 1)

        # Fetch items from the start of the cycle year onwards to ensure we catch the invoice
        items = (
            _allocation_items(component)
            .filter(
                invoice__year__gte=cycle_start.year,
            )
            .select_related("invoice")
        )

        # We need to map {resource_id: latest_quantity}
        # because a resource limit might have been updated during the cycle.
        latest_allocations: dict[int | None, dict[str, Any]] = {}
        for item in items:
            item_date = datetime.date(item.invoice.year, item.invoice.month, 1)

            # Only consider items that fall in the lookback window exactly preceding the target month
            if cycle_start <= item_date <= target_date:
                resource_id = item.resource_id
                if resource_id not in latest_allocations:
                    latest_allocations[resource_id] = {
                        "date": item_date,
                        "qty": item.quantity,
                    }
                elif item_date > latest_allocations[resource_id]["date"]:
                    latest_allocations[resource_id] = {
                        "date": item_date,
                        "qty": item.quantity,
                    }

        total_allocated = sum(data["qty"] for data in latest_allocations.values())
        return Decimal(str(total_allocated or 0))

    # Rule C: MONTH Limits (or unhandled fallback)
    # Items are billed strictly every single month. We just sum the exact target month.
    items_agg = (
        _allocation_items(component)
        .filter(
            invoice__year=year,
            invoice__month=month,
        )
        .aggregate(total=Sum("quantity"))
    )
    return Decimal(str(items_agg["total"] or 0))


def _get_billed_resource_ids_for_months(months: list[tuple[int, int]]) -> set[int]:
    if not months:
        return set()
    period_q = Q()
    for year, month in months:
        period_q |= Q(invoice__year=year, invoice__month=month)
    # Items of a deleted resource keep ``resource`` as NULL; they cannot make
    # any resource current. Only the fields ``price`` reads are loaded.
    items = (
        models.InvoiceItem.objects.filter(period_q)
        .filter(resource__isnull=False)
        .only("resource_id", "unit_price", "quantity")
    )
    return {
        item.resource_id
        for item in items
        if item.price and item.resource_id is not None
    }


def _offering_cost_subquery(year: int, month: int):
    items = (
        models.InvoiceItem.objects.filter(
            resource__offering=OuterRef("pk"),
            invoice__year=year,
            invoice__month=month,
        )
        .order_by()
        .annotate(
            price=ExpressionWrapper(
                F("quantity") * F("unit_price"), output_field=IntegerField()
            )
        )
        .values("resource__offering")
    )
    return items.annotate(total=Sum("price", output_field=IntegerField())).values(
        "total"
    )


def _offering_extra_field_requested(ctx, field_name: str) -> bool:
    request = ctx.request
    if request is None:
        return False
    view = ctx.get("view")
    if getattr(view, "detail", False):
        return True
    ordering = request.query_params.get("o", "").split(",")
    return (
        field_name in ordering
        or f"-{field_name}" in ordering
        or field_name in request.query_params.getlist("field")
    )


def _load_offering_costs_for_month(offerings, year: int, month: int) -> dict[int, int]:
    totals = dict(
        models.InvoiceItem.objects.filter(
            resource__offering_id__in=[offering.pk for offering in offerings],
            invoice__year=year,
            invoice__month=month,
        )
        .order_by()
        .annotate(
            price=ExpressionWrapper(
                F("quantity") * F("unit_price"), output_field=IntegerField()
            )
        )
        .values_list("resource__offering_id")
        .annotate(total=Sum("price", output_field=IntegerField()))
    )
    return {offering.pk: totals.get(offering.pk, 0) or 0 for offering in offerings}


def _load_offering_total_cost(offerings, ctx):
    if not _offering_extra_field_requested(ctx, "total_cost"):
        return {}
    if offerings and all(hasattr(o, "total_cost") for o in offerings):
        return {o.pk: o.total_cost for o in offerings}
    last_month = core_utils.get_last_month()
    return _load_offering_costs_for_month(offerings, last_month.year, last_month.month)


def _load_offering_total_cost_estimated(offerings, ctx):
    if not _offering_extra_field_requested(ctx, "total_cost_estimated"):
        return {}
    if offerings and all(hasattr(o, "total_cost_estimated") for o in offerings):
        return {o.pk: o.total_cost_estimated for o in offerings}
    current_month = datetime.date.today()
    return _load_offering_costs_for_month(
        offerings, current_month.year, current_month.month
    )


OFFERING_TOTAL_COST = contributions.Contribution(
    key="invoices.offering_total_cost",
    load=_load_offering_total_cost,
    fields={
        "total_cost": contributions.Projection(
            drf_serializers.IntegerField(read_only=True, allow_null=True),
            default=None,
        ),
    },
)

OFFERING_TOTAL_COST_ESTIMATED = contributions.Contribution(
    key="invoices.offering_total_cost_estimated",
    load=_load_offering_total_cost_estimated,
    fields={
        "total_cost_estimated": contributions.Projection(
            drf_serializers.IntegerField(read_only=True, allow_null=True),
            default=None,
        ),
    },
)


def _annotate_offering_total_cost(queryset, ctx):
    if ctx.user is None or ctx.user.is_anonymous:
        return None
    last_month = core_utils.get_last_month()
    return queryset.annotate(
        total_cost=Coalesce(
            _offering_cost_subquery(last_month.year, last_month.month), 0
        )
    )


def _annotate_offering_total_cost_estimated(queryset, ctx):
    if ctx.user is None or ctx.user.is_anonymous:
        return None
    current_month = datetime.date.today()
    return queryset.annotate(
        total_cost_estimated=Coalesce(
            _offering_cost_subquery(current_month.year, current_month.month), 0
        )
    )


OFFERING_INVOICE_COST_ORDERINGS = filter_contributions.FilterContribution(
    key="invoices.offering_costs",
    orderings={
        "total_cost": filter_contributions.OrderContribution(
            annotate=_annotate_offering_total_cost,
            label="Total cost",
        ),
        "total_cost_estimated": filter_contributions.OrderContribution(
            annotate=_annotate_offering_total_cost_estimated,
            label="Total cost estimated",
        ),
    },
)


def _get_offering_invoice_items(offering, active_customers, start, end):
    return models.InvoiceItem.objects.filter(
        resource__offering=offering,
        invoice__customer__in=active_customers,
        invoice__created__gte=start,
        invoice__created__lte=end,
    )


def _exclude_credit_compensation(invoice_items):
    return invoice_items.exclude(utils.credit_compensation_q())


def rename_offering_component_in_invoice_items(
    offering, old_component_type: str, new_component_type: str
) -> None:
    """Carry a component type rename into the offering's invoice items.

    Registered with ``dependents.register_component_renamer``, so it runs
    inside the transaction that renames the component.
    """
    invoice_items = models.InvoiceItem.objects.filter(
        resource__offering=offering,
        details__offering_component_type=old_component_type,
    )
    updated = 0
    for item in invoice_items:
        item.details["offering_component_type"] = new_component_type
        item.save(update_fields=["details"])
        updated += 1
        logger.info(
            "Updated InvoiceItem %s: offering_component_type %s -> %s",
            item.uuid,
            old_component_type,
            new_component_type,
        )
    logger.info("Migration summary: Updated %s invoice items", updated)


def _get_oldest_invoice_item_year_month() -> tuple[int, int] | None:
    oldest_item = (
        models.InvoiceItem.objects.select_related("invoice")
        .order_by("invoice__year", "invoice__month")
        .first()
    )
    if oldest_item is None:
        return None
    return oldest_item.invoice.year, oldest_item.invoice.month


def _list_terminated_resource_invoice_items(
    terminated_resource_ids, year: int, month: int
):
    return models.InvoiceItem.objects.filter(
        resource_id__in=terminated_resource_ids,
        invoice__state__in=models.Invoice.States.MUTABLE_STATES,
        invoice__year=year,
        invoice__month=month,
    ).select_related("invoice", "resource")


def _delete_invoice_items_and_update_cache(items) -> tuple[int, int]:
    affected_invoice_ids = set(items.values_list("invoice_id", flat=True))
    deleted_count, _ = items.delete()
    for invoice in models.Invoice.objects.filter(id__in=affected_invoice_ids):
        invoice.update_cache()
    return deleted_count, len(affected_invoice_ids)


INVOICES_BILLING = marketplace_hooks.InvoicesBillingProvider(
    handle_resource_renewal=_handle_resource_renewal,
    move_resource_invoice_items=_move_resource_invoice_items,
    has_recent_invoice_items=_has_recent_invoice_items,
    has_mutable_invoice_for_period=_has_mutable_invoice_for_period,
    get_historical_allocated_for_component=_get_historical_allocated_for_component,
    get_billed_resource_ids_for_months=_get_billed_resource_ids_for_months,
    get_charged_discount_percent=billing_discount.charged_percent,
    get_oldest_invoice_item_year_month=_get_oldest_invoice_item_year_month,
    list_terminated_resource_invoice_items=_list_terminated_resource_invoice_items,
    delete_invoice_items_and_update_cache=_delete_invoice_items_and_update_cache,
)

INVOICES_REPORTING = marketplace_hooks.InvoicesReportingProvider(
    get_offering_invoice_items=_get_offering_invoice_items,
    exclude_credit_compensation=_exclude_credit_compensation,
)


def register_marketplace_hooks() -> None:
    """Register invoice providers and serializer fields into marketplace."""
    marketplace_hooks.invoices_billing.register(INVOICES_BILLING)
    marketplace_hooks.invoices_reporting.register(INVOICES_REPORTING)
    marketplace_dependents.register_component_renamer(
        rename_offering_component_in_invoice_items
    )
    contributions.register(
        resources_provider_consumer_serializers.MarketplaceProviderCustomerSerializer,
        serializers.CUSTOMER_PAYMENT_PROFILES,
    )
    contributions.register(
        catalog_api_extensions.ProviderOfferingDetailsSerializer,
        OFFERING_TOTAL_COST,
        OFFERING_TOTAL_COST_ESTIMATED,
        subclasses=False,
    )
    filter_contributions.register(
        catalog_api_extensions.OfferingFilter,
        OFFERING_INVOICE_COST_ORDERINGS,
        subclasses=False,
    )
