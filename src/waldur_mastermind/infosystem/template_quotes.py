"""Infosystem templates: price a typical infosystem on the offerings of the
portal, and start an environment from it.

A template names functions (marketplace categories) and their sizing in the
category's components, never an offering. For each function, the offerings
the organization may order of its category, and those of another category
whose components are linked to its own (a private cloud billed for the
capacity it reserves, quoting virtual machines), are candidates; an
offering covers the sizing when every sized component maps onto one of its
own: through ``OfferingComponent.parent`` (the category component it is
linked to) or, failing that, by the same component type. A limit component
takes the amount as its limit, in the unit the offering's plugin stores it
in (megabytes for a component priced per gigabyte); a fixed component needs
a plan of at least that amount, and the cheapest such plan is taken.
Usage-billed components cannot be priced ahead and are reported as such.

Each candidate is priced by the billing simulation for the organization, as
the estimate of an infosystem prices an addition.
"""

from __future__ import annotations

import copy
import dataclasses
import math
from decimal import Decimal
from typing import Any, TypedDict, cast

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext as _

from waldur_core.structure import models as structure_models
from waldur_mastermind.common.enums import Units
from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import billing_simulation
from waldur_mastermind.invoices.billing_simulation import Change
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes
from waldur_mastermind.marketplace.orders.queries import ORDERABLE_OFFERING_STATES

from . import enums, estimate, models, template_library

# Size tiers scale the sizing of every function of a template.
TIERS = {"small": Decimal("0.5"), "medium": Decimal(1), "large": Decimal(2)}
DEFAULT_TIER = "medium"


class EnvironmentProfile(TypedDict):
    count: int | None
    size: Decimal


# Environment profiles: how many of each function an environment of that
# kind runs, and how big. Production runs the template as it is; the others
# run one of each, at half the size.
PROFILES: dict[str, EnvironmentProfile] = {
    enums.EnvironmentKinds.PRODUCTION: {"count": None, "size": Decimal(1)},
    enums.EnvironmentKinds.STAGING: {"count": None, "size": Decimal("0.5")},
    enums.EnvironmentKinds.TEST: {"count": 1, "size": Decimal("0.5")},
    enums.EnvironmentKinds.DEVELOPMENT: {"count": 1, "size": Decimal("0.5")},
}

# At most this many offerings are priced for one function.
MAX_CANDIDATES = 12


class TemplateError(Exception):
    pass


# At most this many functions in a template put together in the calculator.
MAX_DRAFT_COMPONENTS = 50


@dataclasses.dataclass
class Draft:
    """A template put together in the calculator and saved nowhere: its
    functions are unsaved template components, told apart by their uuid, and
    it has no connections between them."""

    components: list[models.TemplateComponent]
    name: str = ""
    version = None


def _components(template) -> list[models.TemplateComponent]:
    if isinstance(template, Draft):
        return list(template.components)
    return list(template.components.select_related("category"))


def on_platform(components, platform) -> list[models.TemplateComponent]:
    """The functions as ``platform`` (a category) runs them: each function
    in the category of any platform moves to this one, on any of its
    offerings; the others keep their own. Without a platform, as they are."""
    if platform is None:
        return components
    platform_categories = {
        entry["category"].pk for entry in template_library.platforms()
    }
    moved = []
    for component in components:
        if (
            component.category_id in platform_categories
            and component.category_id != platform.pk
        ):
            # An unsaved copy: the template keeps its own category, and the
            # copy keeps the uuid choices and exclusions name it by.
            component = copy.copy(component)
            component.category = platform
            component.offering_type = ""
        moved.append(component)
    return moved


def _dependencies(template) -> list:
    if isinstance(template, Draft):
        return []
    return list(template.dependencies.all())


def environment_profile(profile: str, scale=None, one_of_each=None) -> dict:
    """How big an environment of kind ``profile`` runs the functions, as a
    share of production's sizing, and whether it runs one of each: the
    kind's own unless the caller sets them."""
    return {
        "scale": PROFILES[profile]["size"] if scale is None else Decimal(scale),
        "one_of_each": PROFILES[profile]["count"] == 1
        if one_of_each is None
        else bool(one_of_each),
    }


def scaled(
    component: models.TemplateComponent,
    tier: str,
    profile: str,
    scale=None,
    one_of_each=None,
):
    """The sizing and count of ``component`` in a tier and an environment."""
    environment = environment_profile(profile, scale, one_of_each)
    factor = TIERS[tier] * environment["scale"]
    sizing = {
        key: max(1, math.ceil(Decimal(str(amount)) * factor))
        for key, amount in (component.sizing or {}).items()
    }
    count = 1 if environment["one_of_each"] else component.count
    return sizing, count


@dataclasses.dataclass
class Candidate:
    offering: catalog_models.Offering
    plan: catalog_models.Plan | None = None
    limits: dict = dataclasses.field(default_factory=dict)
    unit_monthly: Decimal | None = None
    monthly: Decimal | None = None
    usage_components: list = dataclasses.field(default_factory=list)
    problem: str = ""

    @property
    def fits(self) -> bool:
        return not self.problem and self.plan is not None


def _component_map(offering, category) -> dict:
    """The offering's components by the category component type they stand
    for, else by their own type."""
    found = {}
    for component in offering.components.all():
        parent = component.parent
        if parent is not None and parent.category_id == category.id:
            found.setdefault(parent.type, component)
        found.setdefault(component.type, component)
    return found


def _offerings(component: models.TemplateComponent | _CapacityNeed, customer):
    if component.category_id is None:
        return catalog_models.Offering.objects.none()
    offerings = catalog_models.Offering.objects.filter(
        Q(category=component.category)
        | Q(components__parent__category=component.category),
        state__in=ORDERABLE_OFFERING_STATES,
    ).distinct()
    if component.offering_type:
        offerings = offerings.filter(type=component.offering_type)
    if customer is None:
        # List prices: only what every organization may order.
        offerings = offerings.filter(shared=True, organization_groups__isnull=True)
    else:
        offerings = offerings.filter_for_customer(customer.uuid.hex)
    return (
        offerings.select_related("customer")
        .prefetch_related("components__parent", "plans__components")
        .order_by("name", "pk")[:MAX_CANDIDATES]
    )


class Pricer:
    """Prices additions for one organization against one month, reusing the
    simulation of the month as it stands."""

    def __init__(self, customer, project, month=None):
        self.customer = customer
        self.project = project
        self.month = month
        self._base = None

    def base_total(self) -> Decimal:
        if self._base is None:
            self._base = billing_simulation.simulate(
                self.customer, [], self.month
            ).monthly_total
        return self._base

    def monthly(self, plan, limits, count=1) -> Decimal:
        change = Change(
            action=billing_simulation.ADD,
            plan=plan,
            limits=limits or None,
            project=self.project,
        )
        changed = billing_simulation.simulate(
            self.customer, [change] * count, self.month
        )
        return quantize_price(changed.monthly_total - self.base_total())


# A plan's price over a month, by the unit it is billed in: per-day and
# per-hour prices over an average month of a 365-day year, as the yearly
# figures of a simulation count them.
MONTHLY_FACTORS = {
    Units.PER_MONTH: Decimal(1),
    Units.PER_HALF_MONTH: Decimal(2),
    Units.PER_QUARTER: Decimal(1) / Decimal(3),
    Units.PER_DAY: Decimal(billing_simulation.DAYS_IN_YEAR) / Decimal(12),
    Units.PER_HOUR: Decimal(billing_simulation.HOURS_IN_YEAR) / Decimal(12),
}


class ListPricer:
    """List prices, for no organization: the marketplace's own estimate of a
    plan at the limits ordered, over a month. No discount, credit or price
    agreed with one organization applies, and only plans every organization
    may order are priced."""

    customer = None
    project = None

    def monthly(self, plan, limits, count=1) -> Decimal:
        factor = MONTHLY_FACTORS.get(plan.unit)
        if factor is None:
            raise billing_simulation.SimulationError(
                _("The plan is billed by quantity, which has no monthly price.")
            )
        # The estimate starts from the plan's own unit price, which nothing
        # keeps in step with its fixed components; the invoice bills the
        # components, so they replace it.
        estimate = (
            Decimal(str(plan.get_estimate(limits or None)))
            - Decimal(str(plan.unit_price or 0))
            + Decimal(str(plan.fixed_price or 0))
        )
        return quantize_price(estimate * factor * count)


class EstimatePricer(ListPricer):
    """The plan's own estimate at the limits ordered, for an organization:
    only the plans it may order are priced, but no discount, credit or price
    agreed with it applies. A plan is priced in microseconds where the
    simulation of the organization's month takes a second, which is what a
    forecast of many environments over many years can afford."""

    def __init__(self, customer, project):
        self.customer = customer
        self.project = project


def _pricer(customer, project, month=None, exact=False):
    """The plans' own estimates, for an organization only the plans it may
    order; with ``exact``, its month simulated with its discounts and
    credit."""
    if customer is None:
        return ListPricer()
    if exact:
        return Pricer(customer, project, month)
    return EstimatePricer(customer, project)


def _plan_visible(plan, pricer) -> bool:
    if pricer.customer is None:
        return not plan.organization_groups.exists()
    return estimate.plan_visible(plan, pricer.customer, pricer.project)


def candidate(offering, component, sizing, pricer: Pricer | ListPricer) -> Candidate:
    """How ``offering`` provides ``component`` at ``sizing``: the cheapest
    plan that covers it, with the limits to order, or why it does not."""
    result = Candidate(offering=offering)
    by_type = _component_map(offering, component.category)
    limits = {}
    fixed = {}
    # Every sized component must be priced by the plan, or the plan says
    # nothing about what it costs.
    priced = {}
    factors = offering.component_factors
    for key, amount in sizing.items():
        offering_component = by_type.get(key)
        if offering_component is None:
            result.problem = _("Has no component for %(key)s.") % {"key": key}
            return result
        priced[offering_component.pk] = key
        if offering_component.billing_type == BillingTypes.LIMIT:
            limits[offering_component.type] = amount * factors.get(
                offering_component.type, 1
            )
        elif offering_component.billing_type == BillingTypes.FIXED:
            fixed[offering_component.pk] = amount
        elif offering_component.billing_type == BillingTypes.USAGE:
            result.usage_components.append(offering_component.type)
    result.limits = limits
    best = None
    for plan in offering.plans.all():
        if plan.archived:
            continue
        amounts = {c.component_id: c.amount for c in plan.components.all()}
        unpriced = [key for pk, key in priced.items() if pk not in amounts]
        if unpriced:
            result.problem = result.problem or _(
                "The plan has no price for %(keys)s."
            ) % {"keys": ", ".join(sorted(unpriced))}
            continue
        if any(amounts.get(pk, 0) < amount for pk, amount in fixed.items()):
            continue
        if not _plan_visible(plan, pricer):
            continue
        problem = estimate._order_problem(billing_simulation.ADD, None, plan, limits)
        if problem:
            result.problem = problem
            continue
        try:
            price = pricer.monthly(plan, limits)
        except billing_simulation.SimulationError as e:
            result.problem = str(e)
            continue
        if best is None or price < best[1]:
            best = (plan, price)
    if best is None:
        result.problem = result.problem or _("No plan covers the sizing.")
        return result
    result.problem = ""
    result.plan, result.unit_monthly = best
    return result


def quote(
    template: models.InfosystemTemplate | Draft,
    customer,
    project,
    tier=DEFAULT_TIER,
    profile=enums.EnvironmentKinds.PRODUCTION,
    choices=None,
    scale=None,
    one_of_each=None,
    platform=None,
) -> dict:
    """Every function of ``template`` with the offerings that can provide
    it, priced, and the one chosen: the offering named in ``choices`` (by
    template component uuid) if it fits, else the cheapest. By the plans' own
    estimates, for a ``customer`` only the plans it may order; without one,
    at the list prices of what every organization may order. ``scale`` and
    ``one_of_each`` replace the environment kind's own sizing and count;
    ``platform``, a category, is where the compute functions run."""
    if tier not in TIERS:
        raise TemplateError(_("Unknown size."))
    if profile not in PROFILES:
        raise TemplateError(_("Unknown environment."))
    choices = choices or {}
    pricer = _pricer(customer, project)
    rows = []
    total = Decimal(0)
    complete = True
    for component in on_platform(_components(template), platform):
        sizing, count = scaled(component, tier, profile, scale, one_of_each)
        candidates = [
            candidate(offering, component, sizing, pricer)
            for offering in _offerings(component, customer)
        ]
        for item in candidates:
            if item.fits:
                item.monthly = quantize_price(item.unit_monthly * count)
        fitting = sorted(
            (c for c in candidates if c.fits),
            key=lambda c: (c.monthly, c.offering.name),
        )
        chosen = None
        wanted = choices.get(component.uuid.hex)
        if wanted:
            chosen = next((c for c in fitting if c.offering.uuid.hex == wanted), None)
        chosen = chosen or (fitting[0] if fitting else None)
        if chosen is None:
            complete = False
        else:
            # Set above on every candidate that fits.
            total += cast(Decimal, chosen.monthly)
        rows.append(
            {
                "component": component,
                "sizing": sizing,
                "count": count,
                "candidates": fitting + [c for c in candidates if not c.fits],
                "chosen": chosen,
                "cheapest": fitting[0] if fitting else None,
            }
        )
    return {
        "template": template,
        "tier": tier,
        "profile": profile,
        **environment_profile(profile, scale, one_of_each),
        "components": rows,
        "monthly": quantize_price(total),
        "yearly": quantize_price(total * 12),
        "complete": complete,
    }


# How many sizings one capacity quote may price: every environment of a
# forecast in every year of it.
MAX_CAPACITY_SIZINGS = 200
# How many of them an exact quote may price: each one simulates the
# organization's month for every plan of every offering.
MAX_EXACT_SIZINGS = 10


@dataclasses.dataclass
class _CapacityNeed:
    """A sizing asked for in a category, priced as a template function would
    be: what candidate() needs of a template component."""

    category: catalog_models.Category
    offering_type: str = ""

    @property
    def category_id(self):
        return self.category.id


def capacity_quote(
    customer,
    project,
    category: catalog_models.Category,
    sizings: list[tuple[str, dict]],
    offering=None,
    month=None,
    exact=False,
) -> dict:
    """Raw capacity priced on a category's offerings: each named sizing (an
    environment in a year of a forecast) on every offering the organization
    may order, or on ``offering`` only, with the cheapest plan that covers it.
    An all-zero sizing costs nothing and is not priced.

    By the plans' own estimates unless ``exact``: an exact quote simulates
    the organization's month, with its discounts and credit, and is for a
    few sizings on one offering."""
    if len(sizings) > MAX_CAPACITY_SIZINGS:
        raise TemplateError(
            _("At most %(count)s sizings can be priced at once.")
            % {"count": MAX_CAPACITY_SIZINGS}
        )
    if exact and len(sizings) > MAX_EXACT_SIZINGS:
        raise TemplateError(
            _("At most %(count)s sizings can be priced exactly at once.")
            % {"count": MAX_EXACT_SIZINGS}
        )
    if exact and customer is None:
        raise TemplateError(_("Exact prices are for an organization."))
    need = _CapacityNeed(category=category)
    pricer = _pricer(customer, project, month, exact)
    offerings = _offerings(need, customer)
    if offering is not None:
        offerings = [o for o in offerings if o.pk == offering.pk]
    results: list[dict[str, Any]] = []
    for item in offerings:
        rows = []
        complete = True
        # Environments that do not grow ask for the same sizing every year;
        # each billing simulation is costly, so a sizing is priced once.
        priced = {}
        for key, sizing in sizings:
            wanted = {k: v for k, v in sizing.items() if v}
            if not wanted:
                rows.append({"key": key, "candidate": None, "monthly": Decimal(0)})
                continue
            signature = tuple(sorted(wanted.items()))
            if signature not in priced:
                priced[signature] = candidate(item, need, wanted, pricer)
            found = priced[signature]
            if found.fits:
                found.monthly = found.unit_monthly
            else:
                complete = False
            rows.append({"key": key, "candidate": found, "monthly": found.monthly})
        results.append({"offering": item, "rows": rows, "complete": complete})
    # The offerings that cover everything first, cheapest first.
    results.sort(
        key=lambda r: (
            not r["complete"],
            sum((row["monthly"] or Decimal(0) for row in r["rows"]), Decimal(0)),
            r["offering"].name,
        )
    )
    return {"category": category, "offerings": results, "exact": exact}


def _unique_name(infosystem, name):
    taken = set(infosystem.environments.values_list("name", flat=True))
    if name not in taken:
        return name
    number = 2
    while f"{name} {number}" in taken:
        number += 1
    return f"{name} {number}"


@transaction.atomic
def apply(
    template: models.InfosystemTemplate | Draft,
    infosystem: models.Infosystem,
    project,
    kind=enums.EnvironmentKinds.PRODUCTION,
    tier=DEFAULT_TIER,
    choices=None,
    name="",
    scale=None,
    one_of_each=None,
    platform=None,
) -> models.InfosystemEnvironment:
    """A new environment of ``infosystem`` made of the template's functions
    as planned components, on the offerings chosen (or the cheapest), with
    the template's dependencies between them."""
    result = quote(
        template,
        infosystem.customer,
        project,
        tier,
        kind,
        choices,
        scale=scale,
        one_of_each=one_of_each,
        platform=platform,
    )
    environment = models.InfosystemEnvironment.objects.create(
        infosystem=infosystem,
        customer=infosystem.customer,
        project=project,
        kind=kind,
        name=_unique_name(infosystem, name or str(enums.environment_kind_label(kind))),
    )
    _add_components(environment, template, result)
    return environment


def _add_components(environment, template, result, only=None) -> dict:
    """Add the template's functions to ``environment`` as planned components,
    and its dependencies between them. A function whose name the environment
    already uses is not added: the dependencies attach to the component of
    that name instead. ``only``, when given, are the template component uuids
    to add."""
    existing = {c.name: c for c in environment.components.all()}
    # By uuid: the functions of a draft are not saved and have no pk.
    by_template = {}
    added, kept = [], []
    for row in result["components"]:
        component = row["component"]
        if component.name in existing:
            by_template[component.uuid.hex] = existing[component.name]
            kept.append(component.name)
            continue
        if only is not None and component.uuid.hex not in only:
            continue
        chosen = row["chosen"]
        created = models.Component.objects.create(
            environment=environment,
            name=component.name,
            description=component.description,
            role=component.role,
            kind=enums.ComponentKinds.PLANNED,
            selector={"type": enums.SelectorTypes.MANUAL},
            category=component.category,
            intended_plan=chosen.plan if chosen else None,
            planned_limits=chosen.limits if chosen else {},
            planned_count=row["count"],
            required_count=min(component.required_count, row["count"]),
            critical=component.critical,
            entry_point=component.entry_point,
        )
        by_template[component.uuid.hex] = created
        added.append(created)
    dependencies = 0
    for dependency in _dependencies(template):
        source = by_template.get(dependency.from_component.uuid.hex)
        target = by_template.get(dependency.to_component.uuid.hex)
        if source is None or target is None:
            continue
        _, made = models.Dependency.objects.get_or_create(
            from_component=source,
            to_component=target,
            port=dependency.port,
            defaults={
                "environment": environment,
                "type": dependency.type,
                "protocol": dependency.protocol or None,
                "origin": enums.DependencyOrigins.USER,
                "confirmed": True,
            },
        )
        dependencies += made
    return {"added": added, "kept": kept, "dependencies": dependencies}


@transaction.atomic
def extend(
    template: models.InfosystemTemplate,
    environment: models.InfosystemEnvironment,
    tier=DEFAULT_TIER,
    choices=None,
    only=None,
) -> dict:
    """Add the template's functions to an environment that exists, sized for
    its kind: those it has no component of that name for, or of ``only``."""
    project = environment.project or (
        structure_models.Project.available_objects.filter(customer=environment.customer)
        .order_by("created")
        .first()
    )
    if project is None:
        raise TemplateError(_("The organization has no project to price in."))
    kind = (
        environment.kind
        if environment.kind in PROFILES
        else (enums.EnvironmentKinds.PRODUCTION)
    )
    result = quote(template, environment.customer, project, tier, kind, choices)
    return _add_components(environment, template, result, only)


@transaction.atomic
def clone(
    source: models.InfosystemEnvironment, kind, project=None, name=""
) -> models.InfosystemEnvironment:
    """A new environment of the same infosystem with the components and
    dependencies of ``source`` as planned ones, scaled to the profile of
    ``kind``: what running a copy of it would cost."""
    profile = PROFILES[kind]
    infosystem = source.infosystem
    environment = models.InfosystemEnvironment.objects.create(
        infosystem=infosystem,
        customer=source.customer,
        project=project or source.project,
        kind=kind,
        name=_unique_name(infosystem, name or str(enums.environment_kind_label(kind))),
        availability_target=None,
    )
    created = {}
    for component in source.components.prefetch_related(
        "bindings__resource__plan"
    ).order_by("pk"):
        if component.kind in (
            enums.ComponentKinds.EXTERNAL,
            enums.ComponentKinds.REFERENCE,
        ):
            # Shared and outside services are referred to, not copied.
            continue
        plan, limits, count = _planned_from(component)
        if profile["count"]:
            count = min(count, profile["count"])
        limits = {
            key: max(1, math.ceil(Decimal(str(value)) * profile["size"]))
            for key, value in limits.items()
            if isinstance(value, (int, float)) or str(value).isdigit()
        }
        created[component.pk] = models.Component.objects.create(
            environment=environment,
            name=component.name,
            description=component.description,
            role=component.role,
            kind=enums.ComponentKinds.PLANNED,
            selector={"type": enums.SelectorTypes.MANUAL},
            category=component.category or (plan.offering.category if plan else None),
            intended_plan=plan,
            planned_limits=limits,
            planned_count=max(1, count),
            required_count=min(component.required_count, max(1, count)),
            critical=component.critical,
            entry_point=component.entry_point,
        )
    for dependency in source.dependencies.filter(dismissed=False):
        if (
            dependency.from_component_id in created
            and dependency.to_component_id in created
        ):
            models.Dependency.objects.create(
                environment=environment,
                from_component=created[dependency.from_component_id],
                to_component=created[dependency.to_component_id],
                type=dependency.type,
                criticality=dependency.criticality,
                port=dependency.port,
                protocol=dependency.protocol,
                origin=enums.DependencyOrigins.USER,
                confirmed=True,
            )
    return environment


def _planned_from(component):
    """The plan, limits and count a copy of ``component`` would be ordered
    with: a planned one as it plans, a bound one as its resources run."""
    if component.kind == enums.ComponentKinds.PLANNED:
        return (
            component.intended_plan,
            dict(component.planned_limits or {}),
            component.planned_count,
        )
    resources = [
        binding.resource
        for binding in component.bindings.all()
        if binding.unbound_at is None and binding.resource is not None
    ]
    if not resources:
        return component.intended_plan, {}, component.expected_min or 1
    first = resources[0]
    return first.plan, dict(first.limits or {}), len(resources)


# The phases of a cost plan, in the order an infosystem goes through them.
PLAN_PHASES = (
    enums.EnvironmentKinds.TEST,
    enums.EnvironmentKinds.STAGING,
    enums.EnvironmentKinds.PRODUCTION,
)

# At most this many environments in one cost plan.
MAX_PLAN_ENVIRONMENTS = 10


@dataclasses.dataclass
class PlanEnvironment:
    """An environment of a cost plan: its kind, and the sizing and count it
    runs the functions at when they are not the kind's own."""

    key: str
    kind: str
    name: str = ""
    scale: Decimal | None = None
    one_of_each: bool | None = None


def default_environments() -> list[PlanEnvironment]:
    return [PlanEnvironment(key=kind, kind=kind) for kind in PLAN_PHASES]


def cost_plan(
    template: models.InfosystemTemplate | Draft,
    customer,
    project,
    tier=DEFAULT_TIER,
    choices=None,
    excluded=None,
    environments: list[PlanEnvironment] | None = None,
    platform=None,
) -> dict:
    """The template priced through its environments, as the calculator shows
    it: what each costs a month. Each function keeps the offering of the
    first production environment in every other; ``excluded`` maps an
    environment's key to the template component uuids it leaves out.
    Without ``environments``, test, staging and production as their kinds
    run them."""
    excluded = excluded or {}
    environments = environments or default_environments()
    reference = next(
        (e for e in environments if e.kind == enums.EnvironmentKinds.PRODUCTION),
        None,
    )
    if reference is None:
        raise TemplateError(_("A cost plan needs a production environment."))
    quotes = {
        e.key: quote(
            template,
            customer,
            project,
            tier,
            e.kind,
            choices,
            scale=e.scale,
            one_of_each=e.one_of_each,
            platform=platform,
        )
        for e in environments
    }
    production = quotes[reference.key]
    chosen = {
        row["component"].uuid.hex: row["chosen"].offering.uuid.hex
        for row in production["components"]
        if row["chosen"] is not None
    }
    rows = []
    totals = {e.key: Decimal(0) for e in environments}
    for row in production["components"]:
        component = row["component"]
        uuid = component.uuid.hex
        cells = {}
        for e in environments:
            phase_row = next(
                r
                for r in quotes[e.key]["components"]
                if r["component"].uuid.hex == uuid
            )
            item = next(
                (
                    c
                    for c in phase_row["candidates"]
                    if c.offering.uuid.hex == chosen.get(uuid)
                ),
                None,
            )
            included = uuid not in set(excluded.get(e.key) or [])
            monthly = item.monthly if item is not None and item.fits else None
            cells[e.key] = {
                "included": included,
                "monthly": monthly,
                "problem": item.problem if item is not None else "",
                "sizing": phase_row["sizing"],
                "count": phase_row["count"],
            }
            if included and monthly is not None:
                totals[e.key] += monthly
        rows.append({"row": row, "chosen": row["chosen"], "phases": cells})
    running = sum(
        (
            totals[e.key]
            for e in environments
            if e.kind == enums.EnvironmentKinds.PRODUCTION
        ),
        Decimal(0),
    )
    return {
        "template": template,
        "tier": tier,
        "platform": platform,
        "environments": environments,
        "rows": rows,
        "totals": {key: quantize_price(total) for key, total in totals.items()},
        "production_monthly": quantize_price(running),
        "production_yearly": quantize_price(running * 12),
    }
