"""Find offering data that makes cost estimates wrong or impossible.

Providers enter prices, units and billing types by hand. A one-time fee with
amount 0, a monthly package that waits for a usage report or a fixed price on
the wrong plan unit each bills something other than what the provider meant.
This module lists such findings for an offering. Every check follows from how
the invoices bill a component, not from the words the provider chose.

It works on plain data in the shape ``/api/marketplace-public-offerings/``
returns, which ``from_offering`` builds from an offering.
"""

from __future__ import annotations

import dataclasses
from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation

from waldur_mastermind.marketplace.catalog import models
from waldur_mastermind.marketplace.catalog.serializers import (
    NestedPlanComponentSerializer,
)
from waldur_mastermind.marketplace.enums import BillingTypes

ERROR = "error"
WARNING = "warning"
INFO = "info"

NO_SITE = "no_site"
MONTHLY_PACKAGE_AS_USAGE = "monthly_package_as_usage"
NO_UNIT = "no_unit"
ONE_TIME_WITHOUT_AMOUNT = "one_time_without_amount"
PLAN_UNIT_MISMATCH = "plan_unit_mismatch"
FUTURE_PRICE_DIFFERS = "future_price_differs"

MONTHLY_UNITS = {"month", "monthly", "per month"}

ONE_OFF_TYPES = (BillingTypes.ONE_TIME, BillingTypes.ON_PLAN_SWITCH)


@dataclasses.dataclass(frozen=True)
class Finding:
    code: str
    severity: str
    offering_uuid: str
    offering_name: str
    message: str
    plan_name: str = ""
    component_type: str = ""

    def as_dict(self):
        return dataclasses.asdict(self)


def _price(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    return price if price.is_finite() else None


def _active_plans(offering):
    return [plan for plan in offering["plans"] if not plan["archived"]]


def lint(offerings: list[dict]) -> list[Finding]:
    """Findings for every offering, plus those that compare offerings of the
    same provider."""
    findings = []
    for offering in offerings:
        findings.extend(lint_offering(offering))
    findings.extend(_plan_unit_mismatches(offerings))
    return findings


def lint_offering(offering: dict) -> list[Finding]:
    findings = []

    def add(code, severity, message, plan=None, component=None):
        findings.append(
            Finding(
                code=code,
                severity=severity,
                offering_uuid=offering["uuid"],
                offering_name=offering["name"],
                message=message,
                plan_name=(plan or {}).get("name", ""),
                component_type=(component or {}).get("type", ""),
            )
        )

    if not offering["country"] and not (offering["latitude"] and offering["longitude"]):
        add(
            NO_SITE,
            WARNING,
            "No country or location, on the offering or its parent: data "
            "residency cannot be checked.",
        )

    # Component findings are reported once per component, from the first
    # active plan that carries it: the unit and billing type are the same in
    # every plan unless a plan's billing mode overrides them.
    seen_components = set()
    for plan in _active_plans(offering):
        for component in plan["components"]:
            type_ = component["type"]
            billing_type = component["billing_type"]
            unit = (component["measured_unit"] or "").strip()
            price = _price(component["price"])
            label = component["name"] or type_

            key = (type_, billing_type, unit)
            if key not in seen_components:
                seen_components.add(key)
                # A usage component bills only what is reported, so a monthly
                # package billed this way costs nothing until someone reports
                # a quantity; a fixed component bills it every month.
                if billing_type == BillingTypes.USAGE and unit.lower() in MONTHLY_UNITS:
                    add(
                        MONTHLY_PACKAGE_AS_USAGE,
                        ERROR,
                        f"{label} is measured per month but billed as usage: it "
                        "costs nothing until someone reports a quantity.",
                        plan,
                        component,
                    )
                if not unit and billing_type in (
                    BillingTypes.USAGE,
                    BillingTypes.LIMIT,
                ):
                    add(
                        NO_UNIT,
                        WARNING,
                        f"{label} has no measured unit.",
                        plan,
                        component,
                    )

            # A one-time or plan-switch component bills its price times the
            # plan's amount; a prepaid one bills the resource's limit instead.
            if (
                billing_type in ONE_OFF_TYPES
                and not component.get("is_prepaid")
                and price
                and not _price(component["amount"])
            ):
                add(
                    ONE_TIME_WITHOUT_AMOUNT,
                    ERROR,
                    f"{label} has a price but amount 0, so it bills nothing.",
                    plan,
                    component,
                )
            future = _price(component.get("future_price"))
            if future is not None and price is not None and future != price:
                add(
                    FUTURE_PRICE_DIFFERS,
                    INFO,
                    f"{label} changes from {price.normalize()} to "
                    f"{future.normalize()}.",
                    plan,
                    component,
                )
    return findings


# Two plans sharing at least this many non-zero fixed prices are taken to
# price the same thing, provided the shared prices are also at least half of
# the smaller plan's.
SHARED_PRICES = 2


def _shares_prices(prices, other_prices) -> bool:
    shared = len(prices & other_prices)
    return shared >= SHARED_PRICES and shared * 2 >= min(len(prices), len(other_prices))


def _fixed_prices(plan) -> frozenset:
    """The plan's non-zero fixed prices: the plan's unit sets the period only
    these are billed for, so only they can be on the wrong unit."""
    return frozenset(
        price
        for price in (
            _price(c["price"])
            for c in plan["components"]
            if c["billing_type"] == BillingTypes.FIXED
        )
        if price
    )


def _plan_unit_mismatches(offerings) -> list[Finding]:
    """The same fixed prices on plans of different units, across the
    offerings of one provider: one of the units is probably wrong (a per-day
    price on a monthly plan bills a thirtieth of what was meant)."""
    by_provider = defaultdict(list)
    for offering in offerings:
        for plan in _active_plans(offering):
            prices = _fixed_prices(plan)
            if len(prices) >= SHARED_PRICES:
                by_provider[offering["customer_uuid"]].append((offering, plan, prices))

    flagged = {}
    for entries in by_provider.values():
        for index, (offering, plan, prices) in enumerate(entries):
            for other, other_plan, other_prices in entries[index + 1 :]:
                if plan["unit"] == other_plan["unit"]:
                    continue
                if not _shares_prices(prices, other_prices):
                    continue
                units = sorted(
                    {plan["unit"] or "unspecified", other_plan["unit"] or "unspecified"}
                )
                for a, a_plan, b, b_plan in (
                    (offering, plan, other, other_plan),
                    (other, other_plan, offering, plan),
                ):
                    flagged.setdefault(
                        (a["uuid"], a_plan["uuid"]),
                        Finding(
                            code=PLAN_UNIT_MISMATCH,
                            severity=ERROR,
                            offering_uuid=a["uuid"],
                            offering_name=a["name"],
                            plan_name=a_plan["name"],
                            message=f"Same fixed prices as plan "
                            f"{b_plan['name']!r} of {b['name']!r}, but per "
                            f"{units[0]} on one and per {units[1]} on the other.",
                        ),
                    )
    return list(flagged.values())


def _site(offering: models.Offering) -> dict:
    """The offering's country and location, or else its parent's: an offering
    with a parent, such as a volume or tenant offering, runs where its parent
    does."""
    for source in (offering, offering.parent if offering.parent_id else None):
        if source and (source.country or (source.latitude and source.longitude)):
            return {
                "country": source.country,
                "latitude": source.latitude,
                "longitude": source.longitude,
            }
    return {
        "country": offering.country,
        "latitude": offering.latitude,
        "longitude": offering.longitude,
    }


def from_offering(offering: models.Offering) -> dict:
    """An offering in the shape the public offerings endpoint returns."""
    return {
        "uuid": offering.uuid.hex,
        "name": offering.name,
        "customer_uuid": offering.customer.uuid.hex if offering.customer else None,
        **_site(offering),
        "plans": [
            {
                "uuid": plan.uuid.hex,
                "name": plan.name,
                "unit": plan.unit,
                "archived": plan.archived,
                "components": NestedPlanComponentSerializer(
                    plan.components.all(), many=True
                ).data,
            }
            for plan in offering.plans.all()
        ],
    }


def summary(findings: list[Finding]) -> dict[str, int]:
    return dict(sorted(Counter(f.code for f in findings).items()))
