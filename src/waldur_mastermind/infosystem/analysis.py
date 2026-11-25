"""What can be said about an infosystem when its offerings promise nothing.

In today's catalogues no offering states an availability, RTO or RPO, so the
analysis is structural: which resources stand behind each component, whether
their number is what was expected, which components have a single point of
failure, and which sites the system spans (only OpenStack tenants count
as sites, see ``sites.spanned_site``). Availability is reported as
unknown, naming the offerings whose promise is missing.

A user with a role only in some projects of the organization is told about
a component only when everything it connects to lies in those projects
(``filters.ComponentDetails``). Any other component is named, with its kind
and role, and ``details_hidden``: no count, drift, single point of failure,
holders or declared values, and its resources' sites and offerings are left
out of the infosystem's sites, single points of failure and missing promises.

A reference stands for the component it refers to, in another infosystem of
the organization: its resources, sites, single point of failure, declared
values and missing promises are that component's, so its availability is no
better than the owner's. A reference whose component was deleted is broken;
it is named in ``broken_references`` and counts toward nothing.
"""

from __future__ import annotations

from django.db.models import Prefetch

from . import bindings as bindings_module
from . import enums, filters, models
from . import sites as sites_module

NONE_BOUND = "none_bound"
BELOW_MIN = "below_min"
ABOVE_MAX = "above_max"
MIXED_PLANS = "mixed_plans"
NOT_OBSERVED = "not_observed"


def _component(
    component: models.Component,
    sites: dict,
    offerings: dict,
    holders: dict,
    projects: set | None,
    visibility: filters.InfosystemVisibility,
) -> dict:
    def shown(resource) -> bool:
        return projects is None or (
            resource is not None and resource.project_id in projects
        )

    # A reference is described by the component it refers to.
    owner = bindings_module.resource_owner(component)
    live = bindings_module.effective_live_bindings(component)
    count = len(live)
    resources = {binding.resource_id for binding in live if binding.resource_id}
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

    # One resource behind a component is a single point of failure, however
    # many objects inside it are bound and however many were expected.
    single_point = (
        owner is not None
        and owner.kind == enums.ComponentKinds.BOUND
        and len(resources) <= 1
    )

    for binding in live:
        resource = binding.resource
        if resource is None:
            continue
        offerings[resource.offering_id] = resource.offering.name
        if resource.offering_id and not sites_module.is_openstack(resource.offering):
            # Only OpenStack tenants span sites: another offering is none.
            continue
        site = sites_module.spanned_site(resource.offering)
        sites.setdefault(site, set()).add(component.name)
    if (
        owner is not None
        and owner.kind == enums.ComponentKinds.PLANNED
        and owner.intended_plan
    ):
        offering = owner.intended_plan.offering
        offerings[offering.id] = offering.name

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
                "infosystem_name": holder["infosystem_name"],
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
        "single_point_of_failure": single_point,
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
    if not visibility.shown(owner.infosystem):
        return {"referenced": None, "broken": False}
    return {
        "referenced": {
            "component_uuid": owner.uuid.hex,
            "component_name": owner.name,
            "infosystem_uuid": owner.infosystem.uuid.hex,
            "infosystem_name": owner.infosystem.name,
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
    ).select_related("component", "component__infosystem")
    visible = bindings_module.visible_infosystem_ids(
        {binding.component.infosystem_id for binding in held}, user
    )
    holders = {}
    for binding in held:
        shown = binding.component.infosystem_id in visible
        holders[binding.resource_id] = {
            "component_id": binding.component_id,
            "component_name": binding.component.name if shown else None,
            "infosystem_name": binding.component.infosystem.name if shown else None,
        }
    return holders


def analyse(infosystem: models.Infosystem, user=None) -> dict:
    sites: dict = {}
    offerings: dict = {}
    live = models.Binding.objects.filter(unbound_at__isnull=True).select_related(
        *sites_module.related("resource__offering"), "resource__plan"
    )
    components = list(
        infosystem.components.select_related(
            "infosystem",
            "intended_plan__offering",
            "referenced__infosystem",
            "referenced__intended_plan__offering",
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
    resources = list(bindings_module.scope_resources(infosystem))
    for component in shown:
        component.candidate_resources = bindings_module.candidates(component, resources)
    holders = _holders(shown, user)
    shown_ids = {component.pk for component in shown}
    projects = filters.resource_project_ids(user, infosystem.customer_id)
    visibility = filters.InfosystemVisibility(user)
    # Only shown components add to the sites and offerings: a limited one's
    # resources may lie in projects the caller cannot see.
    results = [
        _component(component, sites, offerings, holders, projects, visibility)
        if component.pk in shown_ids
        else _limited(component)
        for component in components
    ]
    # One name per site: two offerings of one site count once.
    known_sites = sorted(site.name for site in sites if site)
    return {
        "components": results,
        "broken_references": [c["name"] for c in results if c["broken"]],
        "sites": known_sites,
        "components_without_site": sorted(sites.get(None, set())),
        "single_points_of_failure": [
            c["name"] for c in results if c["single_point_of_failure"]
        ],
        "availability": {
            "status": "unknown",
            "reason": "No offering in use states an availability promise.",
            "missing_promises": sorted(offerings.values()),
        },
    }
