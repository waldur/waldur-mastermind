"""Revenue and cost figures from invoice items, for the reports in
``waldur_mastermind.reporting``.

Each figure sums ``unit_price * quantity`` over the invoice items of the
invoices created in the period asked for.
"""

from datetime import date
from decimal import Decimal
from typing import Any

from django.db.models import F, FloatField, Sum
from django.db.models.functions import Ceil

from waldur_core.structure.models import Customer
from waldur_mastermind.marketplace.catalog.models import Offering

from . import models


def total_cost_of_active_resources_per_offering(start: date, end: date):
    """Rows of ``resource__offering__uuid``, ``resource__offering__name`` and
    ``cost``, most expensive offering first. Each item is rounded up to the
    cent before it is summed."""
    return (
        models.InvoiceItem.objects.filter(
            invoice__created__gte=start,
            invoice__created__lte=end,
        )
        .exclude(resource__offering__isnull=True)
        .values("resource__offering__uuid", "resource__offering__name")
        .annotate(
            cost=Sum(
                (Ceil(F("quantity") * F("unit_price") * 100) / 100),
                output_field=FloatField(),
            )
        )
        .order_by("-cost")
    )


def provider_top_customers_by_revenue(
    customer: Customer, start_date: date, limit: int = 10
) -> list[dict[str, Any]]:
    """The organizations billed most for the offerings of ``customer``, the
    service provider's organization: ``customer_uuid``, ``customer_name`` and
    ``revenue``, highest first."""
    return list(
        models.InvoiceItem.objects.filter(
            invoice__created__gte=start_date,
            resource__offering__customer=customer,
        )
        .values(
            customer_uuid=F("invoice__customer__uuid"),
            customer_name=F("invoice__customer__name"),
        )
        .annotate(revenue=Sum(F("unit_price") * F("quantity")))
        .order_by("-revenue")[:limit]
    )


def offering_revenue_since(offering: Offering, start_date: date) -> Decimal | int:
    """What the offering's resources have been billed since ``start_date``."""
    return (
        models.InvoiceItem.objects.filter(
            invoice__created__gte=start_date,
            resource__offering=offering,
        )
        .aggregate(total=Sum(F("unit_price") * F("quantity")))
        .get("total")
        or 0
    )
