"""What could change in an infosystem, each change priced as the estimate
prices it.

Five kinds of suggestion are made from what the infosystem already states:

- ``redundancy``: a component with fewer resources than its expected minimum,
  or with a single resource, gets a copy of that resource. Where the provider
  has an offering of the same category at another site (``sites``: the
  mapped site, else the parent OpenStack offering, else the offering), the
  copy goes there (same jurisdiction first, then a site the infosystem
  already uses), on a plan of the same name or else the cheapest one;
  otherwise to the same offering.
- ``planned``: a planned component with an intended plan gets ordered.
- ``cheaper_plan``: a resource gets another plan of its offering that prices
  the same components and costs less for its limits. The plan may promise
  less, so its description travels with the suggestion.
- ``price_change``: a plan in use has a scheduled price, which takes effect
  with the next month's invoice. Informational: nothing to add.
- ``unpriced``: resources on plans with no recurring price, whose cost is
  therefore unknown. Informational.

Each actionable suggestion carries the estimate changes that make it, and its
effect on the infosystem's monthly and yearly cost, from one simulation of
those changes against one simulation of the current state. The number of
simulations is bounded: at most ``MAX_SUGGESTIONS`` suggestions are returned,
the most valuable first.

A user who sees only some projects of the organization is suggested changes
to the resources of those projects only, and nothing about components whose
connections are hidden from them.
"""

from __future__ import annotations

import dataclasses
import datetime
from decimal import Decimal
from typing import cast

from django.db.models import Prefetch
from django.utils.html import strip_tags
from django.utils.translation import gettext as _

from waldur_mastermind.common.utils import quantize_price
from waldur_mastermind.invoices import billing_simulation
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import BillingTypes, OfferingStates
from waldur_mastermind.marketplace.resources import models as resources_models

from . import enums, estimate, models, sites

REDUNDANCY = "redundancy"
PLANNED = "planned"
CHEAPER_PLAN = "cheaper_plan"
PRICE_CHANGE = "price_change"
UNPRICED = "unpriced"
KINDS = (REDUNDANCY, PLANNED, CHEAPER_PLAN, PRICE_CHANGE, UNPRICED)

# Bounds the work: one simulation per actionable suggestion, and a few more
# for candidates the simulation refuses.
MAX_SUGGESTIONS = 10
MAX_INFORMATIONAL = 3
MAX_SIMULATIONS = 14
# A component below its minimum is given at most this many copies at once.
MAX_COPIES = 3

# The order the kinds are offered in: an unmet stated expectation first, then
# savings, then a component that rests on one resource, then what was planned.
_PRIORITY = {
    (REDUNDANCY, True): 0,
    (CHEAPER_PLAN, False): 1,
    (REDUNDANCY, False): 2,
    (PLANNED, False): 3,
}

# Billing periods in a month, to compare plans of different units roughly
# before the simulation prices the chosen one exactly.
_PERIODS_PER_MONTH = {
    "month": Decimal(1),
    "half_month": Decimal(2),
    "day": Decimal(30),
    "hour": Decimal(720),
    "quarter": Decimal(1) / Decimal(3),
}


@dataclasses.dataclass
class _Candidate:
    kind: str
    key: str
    title: str
    detail: str
    requested: list[dict]
    priority: int = 0
    # Higher comes first within the priority.
    weight: Decimal = Decimal(0)
    component: models.Component | None = None
    resource: resources_models.Resource | None = None
    plan_description: str = ""
    effective_month: datetime.date | None = None
    monthly_difference: Decimal | None = None
    yearly_difference: Decimal | None = None
    plus_usage: bool = False


def _hex(value) -> str | None:
    return value.uuid.hex if value is not None else None


def _serialize_change(item: dict) -> dict:
    change = {"action": item["action"]}
    for key in ("resource", "plan", "component", "project"):
        if item.get(key) is not None:
            change[key] = item[key].uuid.hex
    if item.get("limits"):
        change["limits"] = item["limits"]
    if item.get("name"):
        change["name"] = item["name"]
    return change


def _serialize(candidate: _Candidate) -> dict:
    return {
        "kind": candidate.kind,
        "key": candidate.key,
        "title": candidate.title,
        "detail": candidate.detail,
        "component_uuid": _hex(candidate.component),
        "resource_uuid": _hex(candidate.resource),
        "changes": [_serialize_change(item) for item in candidate.requested],
        "monthly_difference": candidate.monthly_difference,
        "yearly_difference": candidate.yearly_difference,
        "effective_month": candidate.effective_month,
        "plan_description": candidate.plan_description,
        "plus_usage": candidate.plus_usage,
    }


def _description(plan) -> str:
    return " ".join(strip_tags(plan.description or "").split())


def _unit_prices(plan, month) -> dict:
    """The price of each component of the plan in ``month``, by type."""
    return {
        plan_component.component.type: estimate._unit_price(plan_component, month)
        for plan_component in plan.components.all()
        if plan_component.component is not None
    }


def _priced_types(plan, month) -> frozenset:
    return frozenset(
        type_ for type_, price in _unit_prices(plan, month).items() if price
    )


def _rough_monthly(plan, limits, month) -> Decimal:
    """What the plan would cost a month for ``limits``, from its prices alone:
    enough to rank plans, while the simulation prices the one picked."""
    resolved = billing_mode.resolve_plan(plan)
    total = Decimal(0)
    for plan_component in plan.components.all():
        component = plan_component.component
        if component is None:
            continue
        effective = resolved.get(component.type)
        billing_type = effective.billing_type if effective else component.billing_type
        price = estimate._unit_price(plan_component, month)
        if billing_type == BillingTypes.FIXED:
            total += price * (plan_component.amount or 1)
        elif billing_type == BillingTypes.LIMIT:
            total += price * Decimal(str((limits or {}).get(component.type) or 0))
    return total * _PERIODS_PER_MONTH.get(plan.unit, Decimal(1))


def _limits_for(plan, limits) -> dict:
    """``limits`` as an order on ``plan`` takes them: its limit components
    only, as whole numbers."""
    accepted = billing_mode.resolve_plan(plan).limit_components
    result = {}
    for key, value in (limits or {}).items():
        if key not in accepted:
            continue
        try:
            result[key] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def _orderable_plans(offering, customer):
    return [
        plan
        for plan in offering.plans.filter(archived=False)
        .prefetch_related("components__component")
        .order_by("name", "pk")
        if estimate.plan_visible(plan, customer)
    ]


def copy_targets(environment, resource, month=None) -> list[dict]:
    """Where a copy of ``resource`` could go: offerings of its provider and
    category the organization may order from, with the plan a copy would
    take. Other sites come first (the resource's own jurisdiction first, then
    the sites the infosystem already uses), the resource's own offering last."""
    month = month or billing_simulation.default_month()
    customer = environment.customer
    offering = resource.offering
    own_site = sites.site_of(offering)
    used_offerings = catalog_models.Offering.objects.filter(
        pk__in=[r.offering_id for r in estimate.bound_resources(environment).values()]
    ).select_related(*sites.RELATED)
    used_sites = {sites.site_of(item) for item in used_offerings}
    siblings = [
        item
        for item in catalog_models.Offering.objects.filter(
            customer_id=offering.customer_id,
            category_id=offering.category_id,
            state=OfferingStates.ACTIVE,
        )
        .exclude(pk=offering.pk)
        .select_related(*sites.RELATED)
        # Another offering of the same site is no other site.
        if sites.site_of(item) != own_site
    ]
    visible = set(
        catalog_models.Offering.objects.filter(pk__in=[o.pk for o in siblings])
        .filter_for_customer(customer.uuid.hex)
        .values_list("pk", flat=True)
    )
    offerings = [offering] + [o for o in siblings if o.pk in visible]

    def rank(item):
        site = sites.site_of(item)
        if item.pk == offering.pk:
            return (1, 0, 0, "")
        return (
            0,
            0 if site.jurisdiction == own_site.jurisdiction else 1,
            0 if site in used_sites else 1,
            site.name,
        )

    targets = []
    for item in sorted(offerings, key=rank):
        plans = _orderable_plans(item, customer)
        if not plans:
            continue
        same_name = [
            plan
            for plan in plans
            if resource.plan is not None and plan.name == resource.plan.name
        ]
        if item.pk == offering.pk and resource.plan in plans:
            default = resource.plan
        elif same_name:
            default = same_name[0]
        else:
            default = min(
                plans,
                key=lambda plan: (
                    _rough_monthly(plan, resource.limits, month),
                    plan.name,
                ),
            )
        site = sites.site_of(item)
        targets.append(
            {
                "offering": item,
                "site": site.name,
                "jurisdiction": site.jurisdiction,
                "same_site": item.pk == offering.pk or site == own_site,
                "plans": plans,
                "default_plan": default,
            }
        )
    return targets


def serialize_copy_target(target: dict) -> dict:
    return {
        "offering_uuid": target["offering"].uuid.hex,
        "offering_name": target["offering"].name,
        "site": target["site"],
        "jurisdiction": target["jurisdiction"],
        "same_site": target["same_site"],
        "default_plan_uuid": target["default_plan"].uuid.hex,
        "plans": [
            {
                "uuid": plan.uuid.hex,
                "name": plan.name,
                "description": _description(plan),
            }
            for plan in target["plans"]
        ],
    }


class _Context:
    """What every kind needs: the components, the bound resources the
    caller sees, and the current month's simulation."""

    def __init__(self, environment, month, projects, hidden_components):
        self.environment = environment
        self.month = month
        self.projects = projects
        live = models.Binding.objects.filter(models.live_bindings()).select_related(
            *sites.related("resource__offering"),
            "resource__plan",
            "resource__project",
        )
        self.components = [
            component
            for component in environment.components.select_related(
                "environment", "intended_plan__offering"
            )
            .prefetch_related(
                Prefetch("bindings", queryset=live, to_attr="live_bindings")
            )
            .order_by("name", "pk")
            if component.pk not in hidden_components
        ]
        self.bound = estimate.bound_resources(environment)
        components_of = {}
        for component in self.components:
            for binding in component.live_bindings:
                if binding.resource_id in self.bound:
                    components_of.setdefault(binding.resource_id, component)
        # A resource bound only to hidden components is not the caller's to
        # see changes of.
        self.component_of = {
            pk: component
            for pk, component in components_of.items()
            if self.shown(self.bound[pk])
        }
        self.resources = sorted(
            (self.bound[pk] for pk in self.component_of),
            key=lambda resource: (resource.name, resource.pk),
        )
        self.scope = {resource.uuid.hex for resource in self.resources}
        if projects is None:
            self.scope = {resource.uuid.hex for resource in self.bound.values()}
        self.baseline = billing_simulation.simulate(environment.customer, [], month)
        self.monthly_cost = {}
        for line in self.baseline.recurring:
            self.monthly_cost[line.resource_uuid] = (
                self.monthly_cost.get(line.resource_uuid, Decimal(0))
                + line.monthly_price
            )
        self.simulations = 0

    def shown(self, resource) -> bool:
        return self.projects is None or resource.project_id in self.projects

    def cost_of(self, resource) -> Decimal:
        return self.monthly_cost.get(resource.uuid.hex, Decimal(0))

    def addition_project(self):
        """Where an addition goes when nothing else says: the infosystem's
        project, or the project of its first resource the caller sees."""
        if self.environment.project_id:
            return None
        for resource in self.resources:
            return resource.project
        return None

    def valid(self, requested) -> bool:
        try:
            estimate.to_changes(self.environment, requested, self.projects)
        except estimate.EstimateError:
            return False
        return True

    def price(self, candidate: _Candidate) -> bool:
        """Fill in the candidate's effect; False when it cannot be priced."""
        if self.simulations >= MAX_SIMULATIONS:
            return False
        self.simulations += 1
        try:
            changes = estimate.to_changes(
                self.environment, candidate.requested, self.projects
            )
            changed = billing_simulation.simulate(
                self.environment.customer, changes, self.month
            )
        except (estimate.EstimateError, billing_simulation.SimulationError):
            return False
        before = [
            line for line in self.baseline.recurring if line.resource_uuid in self.scope
        ]
        scope_after = self.scope | set(changed.added)
        after = [
            line for line in changed.recurring if line.resource_uuid in scope_after
        ]
        candidate.monthly_difference = quantize_price(
            sum((line.monthly_price for line in after), Decimal(0))
        ) - quantize_price(sum((line.monthly_price for line in before), Decimal(0)))
        added = set(changed.added)
        candidate.plus_usage = any(
            row["resource_uuid"] in added and row["component_type"]
            for row in changed.not_estimated
        )
        candidate.yearly_difference = changed.yearly_of(
            after
        ) - self.baseline.yearly_of(before)
        return True


def _copy_change(resource, plan, project, name) -> dict:
    item = {
        "action": billing_simulation.ADD,
        "plan": plan,
        "project": project,
        "name": name,
    }
    limits = _limits_for(plan, resource.limits)
    if limits:
        item["limits"] = limits
    return item


def _redundancy(context: _Context) -> list[_Candidate]:
    candidates = []
    for component in context.components:
        if component.kind != enums.ComponentKinds.BOUND:
            continue
        live = component.live_bindings
        count = len(live)
        held = {binding.resource_id for binding in live if binding.resource_id}
        below = component.expected_min is not None and count < component.expected_min
        single = len(held) == 1
        if not (below or single):
            continue
        if component.expected_max is not None and count >= component.expected_max:
            continue
        sources = [
            binding.resource
            for binding in live
            if binding.resource_id in context.bound
            and not binding.scope_name
            and binding.resource.plan is not None
        ]
        if not sources or not all(context.shown(resource) for resource in sources):
            continue
        source = sorted(sources, key=lambda r: (r.name, r.pk))[0]
        copies = max(1, min(component.expected_min - count, MAX_COPIES)) if below else 1
        candidate = _redundancy_candidate(context, component, source, copies, below)
        if candidate is not None:
            candidate.weight = context.cost_of(source)
            candidates.append(candidate)
    return candidates


def _redundancy_candidate(context, component, source, copies, below):
    # A copy goes to the infosystem's project, as every addition does, or
    # stays in the project of the resource it copies.
    project = None if context.environment.project_id else source.project
    for target in copy_targets(context.environment, source, context.month):
        offering = target["offering"]
        plan = target["default_plan"]
        requested = [
            _copy_change(
                source,
                plan,
                project,
                _("{name} (copy)").format(name=source.name)
                if copies == 1
                else _("{name} (copy {number})").format(
                    name=source.name, number=number + 1
                ),
            )
            for number in range(copies)
        ]
        if not context.valid(requested):
            continue
        if below:
            title = _(
                "{component} has {count} of the {minimum} resources expected"
            ).format(
                component=component.name,
                count=len(component.live_bindings),
                minimum=component.expected_min,
            )
        elif target["same_site"]:
            title = _("{component} rests on a single resource").format(
                component=component.name
            )
        else:
            title = _("{component} has no copy on another site").format(
                component=component.name
            )
        if copies > 1:
            detail = _("Add {count} copies of {resource} on {offering}").format(
                count=copies, resource=source.name, offering=offering.name
            )
        else:
            detail = _("Add a copy of {resource} on {offering}").format(
                resource=source.name, offering=offering.name
            )
        if plan.pk != getattr(source.plan, "pk", None) and plan.name != getattr(
            source.plan, "name", None
        ):
            detail += " " + _("({plan} plan)").format(plan=plan.name)
        return _Candidate(
            kind=REDUNDANCY,
            key=f"{REDUNDANCY}:{component.uuid.hex}",
            title=title,
            detail=detail,
            requested=requested,
            priority=_PRIORITY[(REDUNDANCY, below)],
            component=component,
            resource=source,
            plan_description=_description(plan) if plan.pk != source.plan_id else "",
        )
    return None


def _planned(context: _Context) -> list[_Candidate]:
    candidates = []
    project = context.addition_project()
    if not context.environment.project_id and project is None:
        return candidates
    for component in context.components:
        plan = component.intended_plan
        if component.kind != enums.ComponentKinds.PLANNED or plan is None:
            continue
        item = {
            "action": billing_simulation.ADD,
            "component": component,
            "name": component.name,
        }
        if project is not None:
            item["project"] = project
        requested = [item]
        if not context.valid(requested):
            continue
        candidates.append(
            _Candidate(
                kind=PLANNED,
                key=f"{PLANNED}:{component.uuid.hex}",
                title=_("{component} is planned but not ordered").format(
                    component=component.name
                ),
                detail=_("Order {plan} on {offering}").format(
                    plan=plan.name, offering=plan.offering.name
                ),
                requested=requested,
                priority=_PRIORITY[(PLANNED, False)],
                component=component,
                plan_description=_description(plan),
            )
        )
    return candidates


def _cheaper_plans(context: _Context) -> list[_Candidate]:
    candidates = []
    for resource in context.resources:
        plan = resource.plan
        if plan is None:
            continue
        priced = _priced_types(plan, context.month)
        if not priced:
            continue
        current = _rough_monthly(plan, resource.limits, context.month)
        cheaper = sorted(
            (
                (_rough_monthly(other, resource.limits, context.month), other)
                for other in _orderable_plans(
                    resource.offering, context.environment.customer
                )
                if other.pk != plan.pk and _priced_types(other, context.month) == priced
            ),
            key=lambda pair: (pair[0], pair[1].name),
        )
        cheaper = [other for cost, other in cheaper if cost < current]
        for other in cheaper[:1]:
            requested = [
                {
                    "action": billing_simulation.SWITCH,
                    "resource": resource,
                    "plan": other,
                }
            ]
            if not context.valid(requested):
                continue
            candidates.append(
                _Candidate(
                    kind=CHEAPER_PLAN,
                    key=f"{CHEAPER_PLAN}:{resource.uuid.hex}:{other.uuid.hex}",
                    title=_(
                        "{resource} costs less on another plan of {offering}"
                    ).format(resource=resource.name, offering=resource.offering.name),
                    detail=_("Switch {resource} from {current} to {plan}").format(
                        resource=resource.name, current=plan.name, plan=other.name
                    ),
                    requested=requested,
                    priority=_PRIORITY[(CHEAPER_PLAN, False)],
                    weight=current
                    - _rough_monthly(other, resource.limits, context.month),
                    component=context.component_of[resource.pk],
                    resource=resource,
                    plan_description=_description(other),
                )
            )
    return candidates


def _price_changes(context: _Context) -> list[_Candidate]:
    candidates = []
    effective = billing_simulation.default_month()
    for resource in context.resources:
        plan = resource.plan
        if plan is None:
            continue
        scheduled = {
            plan_component.component.type: plan_component
            for plan_component in plan.components.select_related("component")
            if plan_component.component is not None
            and plan_component.future_price is not None
            and plan_component.future_price != plan_component.price
        }
        if not scheduled:
            continue
        deltas = []
        for line in context.baseline.recurring:
            if (
                line.resource_uuid != resource.uuid.hex
                or line.is_discount
                or line.component_type not in scheduled
            ):
                continue
            plan_component = scheduled[line.component_type]
            deltas.append(
                dataclasses.replace(
                    line,
                    price=line.quantity
                    * (plan_component.future_price - plan_component.price),
                )
            )
        names = ", ".join(sorted(pc.component.name for pc in scheduled.values()))
        monthly = quantize_price(
            sum((line.monthly_price for line in deltas), Decimal(0))
        )
        candidates.append(
            _Candidate(
                kind=PRICE_CHANGE,
                key=f"{PRICE_CHANGE}:{resource.uuid.hex}",
                title=_("The price of {plan} changes").format(plan=plan.name),
                detail=_("{resource} on {offering}: new price for {components}").format(
                    resource=resource.name,
                    offering=resource.offering.name,
                    components=names,
                ),
                requested=[],
                weight=abs(monthly),
                component=context.component_of[resource.pk],
                resource=resource,
                effective_month=effective,
                monthly_difference=monthly,
                yearly_difference=context.baseline.yearly_of(deltas),
            )
        )
    candidates.sort(key=lambda candidate: -candidate.weight)
    return candidates


def _unpriced(context: _Context) -> list[_Candidate]:
    unpriced = []
    for resource in context.resources:
        if resource.plan is None:
            continue
        components = estimate._plan_components(resource.plan, context.month)
        if not any(
            row["billing_type"] in estimate.RECURRING_TYPES and row["unit_price"]
            for row in components
        ):
            unpriced.append(resource)
    if not unpriced:
        return []
    names = ", ".join(resource.name for resource in unpriced)
    if len(unpriced) == 1:
        title = _("{resource} is on a plan with no price").format(
            resource=unpriced[0].name
        )
    else:
        title = _("{count} resources are on plans with no price").format(
            count=len(unpriced)
        )
    return [
        _Candidate(
            kind=UNPRICED,
            key=UNPRICED,
            title=title,
            detail=_(
                "Their cost is unknown, and the figures count them as free: {names}"
            ).format(names=names),
            requested=[],
            component=context.component_of[unpriced[0].pk]
            if len(unpriced) == 1
            else None,
            resource=unpriced[0] if len(unpriced) == 1 else None,
        )
    ]


def suggest(
    environment: models.InfosystemEnvironment,
    month=None,
    projects=None,
    hidden_components=frozenset(),
) -> list[dict]:
    """At most ``MAX_SUGGESTIONS`` suggestions, the most valuable first;
    ``projects`` and ``hidden_components`` narrow them as the estimate is
    narrowed."""
    month = month or billing_simulation.default_month()
    month = datetime.date(month.year, month.month, 1)
    try:
        context = _Context(environment, month, projects, hidden_components)
    except billing_simulation.SimulationError as e:
        raise estimate.EstimateError(str(e))
    informational = (_price_changes(context) + _unpriced(context))[:MAX_INFORMATIONAL]
    actionable = _redundancy(context) + _cheaper_plans(context) + _planned(context)
    actionable.sort(key=lambda candidate: (candidate.priority, -candidate.weight))
    room = MAX_SUGGESTIONS - len(informational)
    priced = []
    for candidate in actionable:
        if len(priced) >= room:
            break
        if not context.price(candidate):
            continue
        if (
            candidate.kind == CHEAPER_PLAN
            # Set by pricing the candidate.
            and cast(Decimal, candidate.monthly_difference) >= 0
        ):
            continue
        priced.append(candidate)
    # Savings by how much they save, once the simulation has said.
    priced.sort(
        key=lambda candidate: (
            candidate.priority,
            candidate.monthly_difference
            if candidate.kind == CHEAPER_PLAN
            else -candidate.weight,
        )
    )
    return [_serialize(candidate) for candidate in priced + informational]
