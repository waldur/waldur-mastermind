"""What can be said about an infosystem when its offerings promise nothing.

In today's catalogues no offering states an availability, RTO or RPO, so the
analysis is structural: which resources stand behind each component, whether
their number is what was expected, which components have a single point of
failure, and which sites the system spans. Availability is reported as
unknown, naming the offerings whose promise is missing.

A user with a role only in some projects of the organization is told about
a component only when everything it connects to lies in those projects
(``filters.ComponentDetails``). Any other component is named, with its kind
and role, and ``details_hidden``: no count, drift, single point of failure,
holders or declared values, and its resources' sites and offerings are left
out of the infosystem's sites, single points of failure and missing promises.
"""

from __future__ import annotations

from django.db.models import Prefetch

from . import bindings as bindings_module
from . import enums, filters, models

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
) -> dict:
    def shown(resource) -> bool:
        return projects is None or (
            resource is not None and resource.project_id in projects
        )

    live = component.live_bindings
    count = len(live)
    resources = {binding.resource_id for binding in live if binding.resource_id}
    drift = []
    if component.kind == enums.ComponentKinds.BOUND:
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
    single_point = component.kind == enums.ComponentKinds.BOUND and len(resources) <= 1

    for binding in live:
        resource = binding.resource
        if resource is None:
            continue
        offerings[resource.offering_id] = resource.offering.name
        site = getattr(resource.offering, "infosystem_site", None)
        sites.setdefault(site.site if site else None, set()).add(component.name)
    if component.kind == enums.ComponentKinds.PLANNED and component.intended_plan:
        offering = component.intended_plan.offering
        offerings[offering.id] = offering.name

    held_elsewhere = []
    for resource in component.candidate_resources:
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
        "declared": component.declared or {},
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
        "resource__offering__infosystem_site", "resource__plan"
    )
    components = list(
        infosystem.components.select_related("infosystem", "intended_plan__offering")
        .prefetch_related(Prefetch("bindings", queryset=live, to_attr="live_bindings"))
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
    # Only shown components add to the sites and offerings: a limited one's
    # resources may lie in projects the caller cannot see.
    results = [
        _component(component, sites, offerings, holders, projects)
        if component.pk in shown_ids
        else _limited(component)
        for component in components
    ]
    known_sites = sorted(site for site in sites if site)
    return {
        "components": results,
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
