"""What can be said about an infosystem's resilience.

Which resources stand behind each component, whether their number is what
was expected, which sites the system spans (only OpenStack tenants count as
sites, see ``sites.spanned_site``), and the availability of the service,
calculated from the promises of the offerings along its service path, with
the single points of failure on that path (see ``availability``).

A user with a role only in some projects of the organization is told about
a component only when everything it connects to lies in those projects
(``filters.ComponentDetails``). Any other component is named, with its kind
and role, and ``details_hidden``: no count, drift, single point of failure,
holders or declared values, and its resources' sites and offerings are left
out of the infosystem's sites, single points of failure and missing promises,
and its availability is unknown.

A reference stands for the component it refers to, in another infosystem of
the organization: its resources, sites, single point of failure, declared
values and missing promises are that component's, so its availability is no
better than the owner's. A reference whose component was deleted is broken;
it is named in ``broken_references`` and counts toward nothing.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.db.models import Prefetch

from . import availability as availability_module
from . import bindings as bindings_module
from . import enums, filters, models
from . import sites as sites_module

# What to select_related on an offering, prefixed with its path, so that
# resolving its site and promises reads nothing more.
PROMISE_RELATED = (
    "customer",
    "infosystem_promise",
    "parent__customer",
    "parent__infosystem_promise",
)

NONE_BOUND = "none_bound"
BELOW_MIN = "below_min"
ABOVE_MAX = "above_max"
MIXED_PLANS = "mixed_plans"
NOT_OBSERVED = "not_observed"


def _component(
    component: models.Component,
    sites: dict,
    holders: dict,
    projects: set | None,
    visibility: filters.InfosystemEnvironmentVisibility,
) -> dict:
    def shown(resource) -> bool:
        return projects is None or (
            resource is not None and resource.project_id in projects
        )

    # A reference is described by the component it refers to.
    owner = bindings_module.resource_owner(component)
    live = bindings_module.effective_live_bindings(component)
    count = len(live)
    drift = []
    if owner is not None and owner.kind == enums.ComponentKinds.BOUND:
        if count == 0:
            drift.append(NONE_BOUND)
        if component.expected_min is not None and count < component.expected_min:
            drift.append(BELOW_MIN)
        if component.expected_max is not None and count > component.expected_max:
            drift.append(ABOVE_MAX)
        plans = {b.resource.plan_id for b in live if b.resource and not b.scope_name}
        if len(plans) > 1:
            drift.append(MIXED_PLANS)
    if any(binding.scope_name for binding in live):
        # Nothing reports the objects inside a resource, so their number is
        # not known: say so rather than call it fine.
        drift.append(NOT_OBSERVED)

    for binding in live:
        resource = binding.resource
        if resource is None:
            continue
        if resource.offering_id and not sites_module.is_openstack(resource.offering):
            # Only OpenStack tenants span sites: another offering is none.
            continue
        site = sites_module.spanned_site(resource.offering)
        sites.setdefault(site, set()).add(component.name)
    held_elsewhere = []
    for resource in getattr(component, "candidate_resources", []):
        holder = holders.get(resource.pk)
        if holder is None or holder["component_id"] == component.id:
            continue
        if not shown(resource):
            continue
        held_elsewhere.append(
            {
                "resource_uuid": resource.uuid.hex,
                "resource_name": resource.name,
                "component_name": holder["component_name"],
                "environment_name": holder["environment_name"],
            }
        )

    return {
        "uuid": component.uuid.hex,
        "name": component.name,
        "role": component.role,
        "kind": component.kind,
        "details_hidden": False,
        "live_bindings": [
            {
                "uuid": binding.uuid.hex,
                "resource_uuid": binding.resource_uuid,
                "resource_name": binding.resource.name
                if binding.resource
                else binding.resource_name,
                "scope_kind": binding.scope_kind,
                "scope_name": binding.scope_name,
                "origin": binding.origin,
            }
            for binding in live
            if shown(binding.resource)
        ],
        "count": count,
        "expected_min": component.expected_min,
        "expected_max": component.expected_max,
        "drift": drift,
        # Set once the service path is known.
        "single_point_of_failure": False,
        "held_elsewhere": held_elsewhere,
        "declared": (owner.declared if owner else None) or {},
        **_reference(component, visibility),
    }


def _reference(component: models.Component, visibility) -> dict:
    """What a reference refers to; the owner is named only when the caller
    may see its infosystem."""
    owner = component.referenced
    if component.kind != enums.ComponentKinds.REFERENCE:
        return {"referenced": None, "broken": False}
    if owner is None:
        return {"referenced": None, "broken": True}
    if not visibility.shown(owner.environment):
        return {"referenced": None, "broken": False}
    return {
        "referenced": {
            "component_uuid": owner.uuid.hex,
            "component_name": owner.name,
            "environment_uuid": owner.environment.uuid.hex,
            "environment_name": owner.environment.name,
        },
        "broken": False,
    }


def _limited(component: models.Component) -> dict:
    """A component whose connections the caller may not see: named only."""
    return {
        "uuid": component.uuid.hex,
        "name": component.name,
        "role": component.role,
        "kind": component.kind,
        "details_hidden": True,
        "live_bindings": None,
        "count": None,
        "expected_min": None,
        "expected_max": None,
        "drift": None,
        "single_point_of_failure": None,
        "held_elsewhere": None,
        "declared": None,
        "referenced": None,
        "broken": None,
    }


def _holders(components, user) -> dict:
    """The live whole-resource binding of every resource the selectors pick,
    in one query. A holder's names are given only when the caller can see
    its infosystem."""
    resource_ids = {
        resource.pk
        for component in components
        for resource in component.candidate_resources
    }
    if not resource_ids:
        return {}
    held = models.Binding.objects.filter(
        resource_id__in=resource_ids,
        scope_kind="",
        scope_name="",
        unbound_at__isnull=True,
    ).select_related("component", "component__environment")
    visible = bindings_module.visible_environment_ids(
        {binding.component.environment_id for binding in held}, user
    )
    holders = {}
    for binding in held:
        shown = binding.component.environment_id in visible
        holders[binding.resource_id] = {
            "component_id": binding.component_id,
            "component_name": binding.component.name if shown else None,
            "environment_name": binding.component.environment.name if shown else None,
        }
    return holders


def _related(prefix: str) -> list[str]:
    return [
        *sites_module.related(prefix),
        *(f"{prefix}__{path}" for path in PROMISE_RELATED),
    ]


def percent(value: Decimal) -> float:
    """A percentage as a fraction, divided exactly before it becomes a
    float, so that 99.9 gives 0.999."""
    return float(value / 100)


def promise(offering) -> float | None:
    """The availability ``offering`` promises, 0..1; None without one."""
    # A missing one-to-one raises a subclass of AttributeError.
    stated = getattr(offering, "infosystem_promise", None) if offering else None
    return percent(stated.availability) if stated is not None else None


def _missing_offering(offering) -> availability_module.Offering:
    # The organization that can state the promise: the provider, which for a
    # per-tenant child offering is its parent's.
    provider = models.provider_offering(offering)
    return availability_module.Offering(
        name=offering.name,
        uuid=offering.uuid.hex,
        customer_uuid=provider.customer.uuid.hex if provider.customer_id else "",
    )


def _terms(offering) -> dict:
    """What ``offering``'s resources are calculated from: their own value,
    their site and the site's own availability, and the offerings whose
    promise is missing.

    The site's availability is the promise of the offering that defines it,
    shared by everything that runs there. A per-tenant child offering
    (instances, volumes) runs in its parent's site: the parent's promise is
    the site's, the child's own promise its resources'. An offering with no
    parent defines its site itself, so its promise is the site's and its
    resources add nothing beyond it: a tenant on the path with instances of
    it counts its cloud's promise once, not once as the site and again as a
    copy."""
    site = sites_module.site_of(offering)
    missing = []
    if offering.parent_id:
        home = offering.parent
        value = promise(offering)
        if value is None:
            missing.append(_missing_offering(offering))
    else:
        home = offering
        value = 1.0
    site_value = promise(home)
    if site_value is None:
        missing.append(_missing_offering(home))
    return {
        "value": value,
        "site_key": site.key,
        "site": site.name,
        "site_value": site_value,
        "missing": tuple(missing),
    }


def _resource(resource) -> availability_module.Resource:
    offering = resource.offering
    return availability_module.Resource(
        name=resource.name, offering=offering.name, **_terms(offering)
    )


def declared_availability(declared) -> float | None:
    """An external component's declared availability, 0..1: given as a
    fraction (0.999) or in percent (99.9); None when it states none."""
    try:
        value = Decimal(str((declared or {}).get("availability")))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    if value > 1:
        value /= 100
    return float(value) if value <= 1 else None


def _availability_input(component, hidden: bool) -> availability_module.Component:
    """What the availability is calculated from, for one component. A
    reference is described by the component it refers to, in its own role
    on this infosystem's path."""
    owner = bindings_module.resource_owner(component)
    base = {
        "name": component.name,
        "role": component.role,
        "required_count": (owner or component).required_count,
        "critical": component.critical,
        "entry_point": component.entry_point,
    }
    if hidden:
        return availability_module.Component(hidden=True, **base)
    if owner is None:
        return availability_module.Component(source=availability_module.NOTHING, **base)
    if owner.kind == enums.ComponentKinds.EXTERNAL:
        value = declared_availability(owner.declared)
        return availability_module.Component(
            source=availability_module.DECLARED
            if value is not None
            else availability_module.NOTHING,
            declared=value,
            **base,
        )
    if owner.kind == enums.ComponentKinds.PLANNED:
        if not owner.intended_plan:
            return availability_module.Component(
                source=availability_module.NOTHING, **base
            )
        offering = owner.intended_plan.offering
        return availability_module.Component(
            source=availability_module.FROM_PLAN,
            planned=availability_module.Planned(
                offering=offering.name, **_terms(offering)
            ),
            **base,
        )
    resources = {}
    for binding in bindings_module.effective_live_bindings(component):
        if binding.resource is not None:
            resources[binding.resource_id] = binding.resource
    return availability_module.Component(
        resources=[_resource(resource) for resource in resources.values()],
        **base,
    )


def _edges(environment, components) -> list[availability_module.Edge]:
    """The confirmed dependencies between the components: suggestions nobody
    confirmed and dismissed ones say nothing about the service."""
    names = {component.pk: component.name for component in components}
    return [
        availability_module.Edge(
            names[source],
            names[target],
            criticality == enums.DependencyCriticalities.HARD,
        )
        for source, target, criticality in environment.dependencies.filter(
            confirmed=True, dismissed=False
        ).values_list("from_component_id", "to_component_id", "criticality")
        if source in names and target in names
    ]


def analyse(environment: models.InfosystemEnvironment, user=None) -> dict:
    sites: dict = {}
    live = models.Binding.objects.filter(models.live_bindings()).select_related(
        *_related("resource__offering"), "resource__plan"
    )
    components = list(
        environment.components.select_related(
            "environment",
            "referenced__environment",
            *_related("intended_plan__offering"),
            *_related("referenced__intended_plan__offering"),
        )
        .prefetch_related(
            Prefetch("bindings", queryset=live, to_attr="live_bindings"),
            Prefetch("referenced__bindings", queryset=live, to_attr="live_bindings"),
        )
        .order_by("name")
    )
    details = filters.ComponentDetails(user)
    shown = [
        component
        for component in components
        if details.shown(
            component,
            [
                binding.resource.project_id if binding.resource else None
                for binding in component.live_bindings
            ],
        )
    ]
    resources = list(bindings_module.scope_resources(environment))
    for component in shown:
        component.candidate_resources = bindings_module.candidates(component, resources)
    holders = _holders(shown, user)
    shown_ids = {component.pk for component in shown}
    projects = filters.resource_project_ids(user, environment.customer_id)
    visibility = filters.InfosystemEnvironmentVisibility(user)
    # Only shown components add to the sites: a limited one's resources may
    # lie in projects the caller cannot see.
    results = [
        _component(component, sites, holders, projects, visibility)
        if component.pk in shown_ids
        else _limited(component)
        for component in components
    ]
    target = environment.availability_target
    calculated = availability_module.calculate(
        [
            _availability_input(component, component.pk not in shown_ids)
            for component in components
        ],
        _edges(environment, components),
        percent(target) if target is not None else None,
    )
    single_copies = {
        item["name"]
        for item in calculated["single_points_of_failure"]
        if item["reason"] == enums.SinglePointOfFailureReasons.SINGLE_COPY
    }
    for result in results:
        if not result["details_hidden"]:
            result["single_point_of_failure"] = result["name"] in single_copies
    # One name per site: two offerings of one site count once, and two sites
    # that carry the same name are listed once too.
    known_sites = sorted({site.name for site in sites if site})
    return {
        "components": results,
        "broken_references": [c["name"] for c in results if c["broken"]],
        "sites": known_sites,
        "components_without_site": sorted(sites.get(None, set())),
        **calculated,
    }
