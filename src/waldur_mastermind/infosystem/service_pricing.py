"""Price the services an infosystem is ordered with besides its
infrastructure: support, consulting, key management, data exchange.

A service is an offering of a service category with one of its plans, and
the quantities the caller expects of its limit and usage components. Each
component is priced as the invoice bills it:

- a fixed component, its price times the plan's amount, every month;
- a one-time component, its price times the plan's amount, once;
- a limit component, its price times the quantity: once for a limit over
  the whole subscription (``total``), every month, quarter or year
  otherwise, spread over the months of that period;
- a usage component, its price times the quantity expected in a month.

Recurring prices follow the plan's unit, as a template's are priced. No
discount, credit or price agreed with an organization applies.
"""

from __future__ import annotations

from decimal import Decimal

from django.utils.translation import gettext as _

from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.infosystem.enums import ServiceCharges
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, LimitPeriods
from waldur_mastermind.marketplace.orders.queries import ORDERABLE_OFFERING_STATES

from . import template_library, template_quotes

# At most this many services in one calculation.
MAX_SERVICES = 20

# Months a limit's period spans: its price is billed once per period.
PERIOD_MONTHS = {
    LimitPeriods.MONTH: Decimal(1),
    LimitPeriods.QUARTERLY: Decimal(3),
    LimitPeriods.ANNUAL: Decimal(12),
}


class ServiceError(Exception):
    pass


def offerings(customer):
    """The service offerings the organization may order, or every
    organization without one, by category."""
    categories = template_library.service_categories()
    queryset = catalog_models.Offering.objects.filter(
        category__in=categories, state__in=ORDERABLE_OFFERING_STATES
    )
    if customer is None:
        queryset = queryset.filter(shared=True, organization_groups__isnull=True)
    else:
        queryset = queryset.filter_for_customer(customer.uuid.hex)
    return (
        queryset.select_related("category", "customer")
        .prefetch_related("components", "plans__components__component")
        .order_by("category__title", "name", "pk")
    )


def plans(offering, customer, project):
    """The offering's plans the organization may order."""
    pricer = (
        template_quotes.EstimatePricer(customer, project)
        if customer
        else template_quotes.ListPricer()
    )
    return [
        plan
        for plan in offering.plans.all()
        if not plan.archived and template_quotes._plan_visible(plan, pricer)
    ]


def components(plan) -> list[dict]:
    """How each component of the plan is billed, as this module prices it."""
    resolved = billing_mode.resolve_plan(plan)
    factor = template_quotes.MONTHLY_FACTORS.get(plan.unit)
    rows = []
    for plan_component in plan.components.all():
        component = plan_component.component
        effective = resolved.get(component.type)
        billing_type = effective.billing_type if effective else component.billing_type
        period = (
            effective.limit_period if effective else component.limit_period
        ) or LimitPeriods.MONTH
        price = Decimal(str(plan_component.price or 0))
        amount = Decimal(str(plan_component.amount or 0))
        row = {
            "type": component.type,
            "name": component.name,
            "measured_unit": (
                effective.measured_unit if effective else component.measured_unit
            )
            or "",
            "billing_type": billing_type,
            "limit_period": period,
            "price": price,
            "amount": amount,
            # Whether the caller says how much of it: a limit or a usage.
            "quantity": billing_type in (BillingTypes.LIMIT, BillingTypes.USAGE),
            # How the component's price is billed: every month or once.
            "charge": ServiceCharges.ONE_TIME
            if billing_type == BillingTypes.ONE_TIME
            or (billing_type == BillingTypes.LIMIT and period == LimitPeriods.TOTAL)
            else ServiceCharges.MONTHLY,
        }
        if billing_type in (BillingTypes.FIXED, BillingTypes.LIMIT) and factor is None:
            row["problem"] = _(
                "The plan is billed by quantity, which has no monthly price."
            )
        rows.append(row)
    return rows


def price(plan, quantities: dict) -> dict:
    """What the plan costs a month and once, at the quantities given."""
    factor = template_quotes.MONTHLY_FACTORS.get(plan.unit) or Decimal(1)
    factors = plan.offering.component_factors
    monthly = Decimal(0)
    one_time = Decimal(0)
    lines = []
    for row in components(plan):
        if row.get("problem"):
            raise ServiceError(row["problem"])
        quantity = Decimal(str(quantities.get(row["type"]) or 0))
        billing_type = row["billing_type"]
        cost = Decimal(0)
        if billing_type == BillingTypes.FIXED:
            cost = row["price"] * row["amount"] * factor
        elif billing_type == BillingTypes.ONE_TIME:
            cost = row["price"] * row["amount"]
        elif billing_type == BillingTypes.LIMIT:
            units = quantity / Decimal(str(factors.get(row["type"], 1)))
            if row["limit_period"] == LimitPeriods.TOTAL:
                cost = row["price"] * units
            else:
                months = PERIOD_MONTHS.get(row["limit_period"], Decimal(1))
                # A monthly limit follows the plan's unit, as the plan's
                # own estimate does; a longer period is billed once in it.
                per_month = factor if months == 1 else Decimal(1) / months
                cost = row["price"] * units * per_month
        elif billing_type == BillingTypes.USAGE:
            cost = row["price"] * quantity
        else:
            # Billed on a plan switch: not part of ordering it.
            continue
        cost = quantize_price(cost)
        if row["charge"] == ServiceCharges.ONE_TIME:
            one_time += cost
        else:
            monthly += cost
        lines.append({**row, "quantity_ordered": quantity, "cost": cost})
    return {
        "monthly": quantize_price(monthly),
        "one_time": quantize_price(one_time),
        "lines": lines,
    }


def quote(customer, project, items: list[dict]) -> dict:
    """Each service priced, and their totals. ``items`` are dicts with a
    ``key``, an ``offering``, a ``plan`` and ``quantities`` by component
    type."""
    if len(items) > MAX_SERVICES:
        raise ServiceError(
            _("At most %(count)s services can be priced at once.")
            % {"count": MAX_SERVICES}
        )
    allowed = {offering.pk for offering in offerings(customer)}
    results = []
    monthly = Decimal(0)
    one_time = Decimal(0)
    for item in items:
        offering = item["offering"]
        plan = item["plan"]
        if offering.pk not in allowed:
            raise ServiceError(
                _("%(name)s is not a service the organization may order.")
                % {"name": offering.name}
            )
        if plan.offering_id != offering.pk or plan not in plans(
            offering, customer, project
        ):
            raise ServiceError(
                _("The plan cannot be ordered with %(name)s.") % {"name": offering.name}
            )
        priced = price(plan, item.get("quantities") or {})
        monthly += priced["monthly"]
        one_time += priced["one_time"]
        results.append({**item, **priced})
    return {
        "services": results,
        "monthly": quantize_price(monthly),
        "one_time": quantize_price(one_time),
    }
