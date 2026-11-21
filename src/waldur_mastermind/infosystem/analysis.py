"""What can be said about an infosystem when its offerings promise nothing.

In today's catalogues no offering states an availability, RTO or RPO, so the
analysis is structural: which resources stand behind each component, whether
their number is what was expected, which components have a single point of
failure, and which sites the system spans. Availability is reported as
unknown, naming the offerings whose promise is missing.
"""

from __future__ import annotations

from . import bindings as bindings_module
from . import enums, models

NONE_BOUND = "none_bound"
BELOW_MIN = "below_min"
ABOVE_MAX = "above_max"
MIXED_PLANS = "mixed_plans"
NOT_OBSERVED = "not_observed"


def _component(component: models.Component, sites: dict, offerings: dict) -> dict:
    live = [
        binding for binding in component.bindings.all() if binding.unbound_at is None
    ]
    count = len(live)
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
    observed = not any(binding.scope_name for binding in live)
    if not observed:
        # Nothing reports the objects inside a resource, so their number is
        # not known: say so rather than call it fine.
        drift.append(NOT_OBSERVED)

    single_point = component.kind == enums.ComponentKinds.BOUND and (
        count <= 1 and (component.expected_max is None or component.expected_max <= 1)
    )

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
    if bindings_module.uses_selector(component):
        for resource in bindings_module.candidates(component):
            holder = bindings_module.holder(resource)
            if holder is not None and holder.component_id != component.id:
                held_elsewhere.append(
                    {
                        "resource_uuid": resource.uuid.hex,
                        "resource_name": resource.name,
                        "component_name": holder.component.name,
                        "infosystem_name": holder.component.infosystem.name,
                    }
                )

    return {
        "uuid": component.uuid.hex,
        "name": component.name,
        "role": component.role,
        "kind": component.kind,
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
        ],
        "count": count,
        "expected_min": component.expected_min,
        "expected_max": component.expected_max,
        "drift": drift,
        "single_point_of_failure": single_point,
        "held_elsewhere": held_elsewhere,
        "declared": component.declared or {},
    }


def analyse(infosystem: models.Infosystem) -> dict:
    sites: dict = {}
    offerings: dict = {}
    components = (
        infosystem.components.select_related("infosystem", "intended_plan__offering")
        .prefetch_related(
            "bindings__resource__offering__infosystem_site",
            "bindings__resource__plan",
        )
        .order_by("name")
    )
    results = [_component(component, sites, offerings) for component in components]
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
