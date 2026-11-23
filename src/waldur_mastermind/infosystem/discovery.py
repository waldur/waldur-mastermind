"""Suggest components for an infosystem from the resources it could use.

Resources of the organization (or of the infosystem's project) that no
infosystem holds yet are grouped by offering and by name stem, the name
without a trailing number: etax-web-1, etax-web-2 and etax-web-3 on one
offering become one suggested component "etax-web" with the selector
``{"type": "resource", "offering_uuid": …, "name_glob": "etax-web-*"}`` and an
expected count of three. A suggested selector is checked to match exactly its
group, so accepting it binds what was shown and nothing else. The role is
guessed from the offering. Resources another infosystem holds are listed
apart, with the holder.
"""

from __future__ import annotations

import dataclasses
import re
import uuid as uuid_lib
from collections import defaultdict
from fnmatch import fnmatchcase

from waldur_mastermind.marketplace import models as marketplace_models

from . import bindings, enums

STEM = re.compile(r"[-_.]?\d+$")
GLOB_SPECIAL = re.compile(r"([*?\[])")

ROLE_HINTS = (
    (
        enums.ComponentRoles.DATABASE,
        r"postgres|mysql|maria|mongo|sql|database|\bdb\b|andmebaas",
    ),
    (enums.ComponentRoles.CACHE, r"redis|memcache|cache"),
    (enums.ComponentRoles.QUEUE, r"rabbit|kafka|queue|\bmq\b"),
    (enums.ComponentRoles.LOAD_BALANCER, r"load ?balanc|\blb\b|haproxy|ingress"),
    (
        enums.ComponentRoles.MONITORING,
        r"monitor|zabbix|prometheus|grafana|logstack|\blog",
    ),
    (
        enums.ComponentRoles.APPLICATION,
        r"\bvm\b|virtual machine|instance|server|kubernetes|k8s|rancher|app",
    ),
)


@dataclasses.dataclass
class Suggestion:
    name: str
    role: str
    selector: dict
    expected_min: int
    expected_max: int
    offering_uuid: str
    offering_name: str
    resources: list


def guess_role(*texts) -> str:
    text = " ".join(t for t in texts if t).lower()
    for role, pattern in ROLE_HINTS:
        if re.search(pattern, text):
            return role
    return enums.ComponentRoles.OTHER


def _resource_row(resource):
    return {
        "uuid": resource.uuid.hex,
        "name": resource.name,
        "state": resource.get_state_display(),
        "project_name": resource.project.name,
        "plan_name": resource.plan.name if resource.plan else "",
    }


def _literal(text: str) -> str:
    """The pattern that matches the text itself, brackets and stars too."""
    return GLOB_SPECIAL.sub(r"[\1]", text)


def discover(customer, project=None, user=None, taken_names=(), resource_uuids=None):
    """Suggestions for the unheld resources, and the resources another
    infosystem holds; the holder is named only when the user may see it.
    Suggested names avoid taken_names, the infosystem's own components.

    Given resource_uuids, only those resources are grouped and listed; a
    suggested pattern is still checked against every unheld resource of the
    offering, so that it does not take one that was left out."""
    queryset = (
        marketplace_models.Resource.objects.filter(project__customer=customer)
        .exclude(state__in=bindings.UNBOUND_STATES)
        .select_related("offering", "offering__category", "plan", "project")
        .order_by("offering__name", "name", "pk")
    )
    if project is not None:
        queryset = queryset.filter(project=project)
    resources = list(queryset)

    held = {
        binding.resource_id: binding
        for binding in bindings.models.Binding.objects.filter(
            resource__in=resources, unbound_at__isnull=True
        ).select_related("component", "component__infosystem")
    }
    free = [r for r in resources if r.pk not in held]

    chosen, wanted = free, set()
    if resource_uuids is not None:
        wanted = {uuid_lib.UUID(str(uuid)).hex for uuid in resource_uuids}
        chosen = [r for r in free if r.uuid.hex in wanted]

    groups = defaultdict(list)
    for resource in chosen:
        stem = STEM.sub("", resource.name) or resource.name
        groups[(resource.offering_id, stem)].append(resource)

    by_offering = defaultdict(list)
    for resource in free:
        by_offering[resource.offering_id].append(resource)

    suggestions = []
    used_names = set(taken_names)
    for (offering_id, stem), members in groups.items():
        offering = members[0].offering
        if len(members) == 1 and members[0].name == stem:
            glob = _literal(stem)
        else:
            glob = f"{_literal(stem)}*"
        # The pattern may not pick resources of another group on the same
        # offering (etax-web* would take etax-web-test too); fall back to the
        # exact names then, as a manual list is the honest selector.
        siblings = by_offering[offering_id]
        if {r.pk for r in siblings if fnmatchcase(r.name, glob)} != {
            r.pk for r in members
        }:
            glob = None
        name = stem.strip("-_. ") or offering.name
        base, n = name, 2
        while name in used_names:
            name, n = f"{base} {n}", n + 1
        used_names.add(name)
        selector = {
            "type": enums.SelectorTypes.RESOURCE,
            "offering_uuid": offering.uuid.hex,
        }
        if project is not None:
            # The group was found in this project only: accepted into an
            # infosystem of the whole organization, the pattern must not take
            # resources of its other projects.
            selector["project_uuid"] = project.uuid.hex
        if glob:
            selector["name_glob"] = glob
        else:
            selector = {"type": enums.SelectorTypes.MANUAL}
        suggestions.append(
            Suggestion(
                name=name,
                role=guess_role(
                    offering.name,
                    offering.category.title if offering.category else "",
                    offering.type,
                    stem,
                ),
                selector=selector,
                expected_min=len(members),
                expected_max=len(members),
                offering_uuid=offering.uuid.hex,
                offering_name=offering.name,
                resources=[_resource_row(r) for r in members],
            )
        )

    visible = bindings.visible_infosystem_ids(
        {binding.component.infosystem_id for binding in held.values()}, user
    )
    held_rows = []
    for resource in resources:
        if resource_uuids is not None and resource.uuid.hex not in wanted:
            continue
        binding = held.get(resource.pk)
        if binding is None:
            continue
        infosystem = binding.component.infosystem
        shown = infosystem.pk in visible
        held_rows.append(
            {
                **_resource_row(resource),
                "component_name": binding.component.name if shown else None,
                "infosystem_name": infosystem.name if shown else None,
                "infosystem_uuid": infosystem.uuid.hex if shown else None,
            }
        )
    return {
        "suggestions": [dataclasses.asdict(s) for s in suggestions],
        "held": held_rows,
    }
