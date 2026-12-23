"""Suggest components for an infosystem from the resources it could use.

Resources of the organization (or of the infosystem's project) that no
infosystem holds yet are grouped by offering and by name stem, the name
without a trailing number: etax-web-1, etax-web-2 and etax-web-3 on one
offering become one suggested component "etax-web" with the selector
``{"type": "resource", "offering_uuid": …, "name_glob": "etax-web-*"}`` and an
expected count of three. A suggested selector is checked to match exactly its
group, so accepting it binds what was shown and nothing else. Resources
another infosystem holds are listed apart, with the holder; ``can_reference``
says when the user may add a reference to the holding component instead.

**Roles.** The role is guessed from the resources' own name first (bastion,
web, db), then, for OpenStack instances, from the ingress rules of their
security groups (80 or 443 open to anyone: web; only 22 or 3389 open to
anyone: access; a database, cache or queue port: that role; any other port:
application), and last from the offering, whose name says little about what
runs on it.

**Volumes.** A volume attached to an instance is part of that instance's
component, as its disk: it is not suggested on its own, and a DR capture
reaches it through the instance. Only unattached volumes are suggested.

**Containers.** An OpenStack tenant or a Rancher cluster holds the
components rather than being one: it is listed under ``containers`` and not
suggested. It can still be bound to a component by hand.

**Names.** Organization-wide, the same stem found in several projects
(registry-web in production and in staging) is named after the project of
each group, "registry-web (Population registry (staging))", rather than
numbered. A number is added only when the project does not tell the groups
apart, or the name is taken.
"""

from __future__ import annotations

import dataclasses
import re
import uuid as uuid_lib
from collections import defaultdict
from fnmatch import fnmatchcase

from django.contrib.contenttypes.models import ContentType

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission
from waldur_mastermind.marketplace import enums as marketplace_enums
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_openstack import models as openstack_models

from . import bindings, dependencies, enums

# Offering types whose resources hold the components: infrastructure, not a
# component.
CONTAINER_OFFERING_TYPES = (
    marketplace_enums.OPENSTACK_TENANT_OFFERING,
    marketplace_enums.RANCHER_OFFERING,
)

STEM = re.compile(r"[-_.]?\d+$")
GLOB_SPECIAL = re.compile(r"([*?\[])")

ROLE_HINTS = (
    (enums.ComponentRoles.ACCESS, r"bastion|jump|\bvpn\b|gateway"),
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
    (enums.ComponentRoles.WEB, r"\bweb\b|www|nginx|apache|httpd|frontend"),
    (
        enums.ComponentRoles.APPLICATION,
        r"\bvm\b|virtual machine|instance|server|kubernetes|k8s|rancher|app",
    ),
)

# Ingress ports that tell a role, checked in this order after the web and
# access cases.
PORT_ROLES = (
    (enums.ComponentRoles.DATABASE, {5432, 3306, 1433, 1521, 27017, 9042, 5984}),
    (enums.ComponentRoles.CACHE, {6379, 11211}),
    (enums.ComponentRoles.QUEUE, {5672, 9092, 4222, 1883}),
)
WEB_PORTS = {80, 443}
ACCESS_PORTS = {22, 3389}
ANYWHERE = {"0.0.0.0/0", "::/0"}
# A rule opening more ports than this is a range, not a service.
MAX_RULE_PORTS = 16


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


def _hinted_role(*texts) -> str | None:
    text = " ".join(t for t in texts if t).lower()
    for role, pattern in ROLE_HINTS:
        if re.search(pattern, text):
            return role
    return None


def _role_from_rules(rules) -> str | None:
    """The role the ingress TCP/UDP rules of a component's instances tell,
    or None without any."""
    open_ports, ports = set(), set()
    for rule in rules:
        if (
            rule.direction != "ingress"
            or dependencies.protocol_name(rule.protocol)
            not in dependencies.PORT_PROTOCOLS
        ):
            continue
        if rule.from_port is None or rule.from_port < 1:
            continue
        last = (
            rule.to_port
            if rule.to_port and rule.to_port >= rule.from_port
            else rule.from_port
        )
        if last - rule.from_port >= MAX_RULE_PORTS:
            continue
        covered = set(range(rule.from_port, last + 1))
        ports |= covered
        if rule.cidr in ANYWHERE:
            open_ports |= covered
    if open_ports & WEB_PORTS:
        return enums.ComponentRoles.WEB
    if open_ports and open_ports <= ACCESS_PORTS:
        return enums.ComponentRoles.ACCESS
    for role, role_ports in PORT_ROLES:
        if ports & role_ports:
            return role
    if ports - ACCESS_PORTS:
        return enums.ComponentRoles.APPLICATION
    return None


def guess_role(*texts, stem="", rules=()) -> str:
    """The name first, then the security-group rules, then the offering's
    texts."""
    return (
        _hinted_role(stem)
        or _role_from_rules(rules)
        or _hinted_role(*texts)
        or enums.ComponentRoles.OTHER
    )


def _openstack_scopes(resources) -> dict:
    """The OpenStack instance or volume behind each resource that has one,
    by resource pk, with the instances' security-group rules prefetched."""
    instance_type = ContentType.objects.get_for_model(openstack_models.Instance)
    volume_type = ContentType.objects.get_for_model(openstack_models.Volume)
    ids = {instance_type.pk: set(), volume_type.pk: set()}
    for resource in resources:
        if resource.content_type_id in ids and resource.object_id:
            ids[resource.content_type_id].add(resource.object_id)
    found = {
        instance_type.pk: {
            instance.pk: instance
            for instance in openstack_models.Instance.objects.filter(
                pk__in=ids[instance_type.pk]
            ).prefetch_related("security_groups__rules")
        },
        volume_type.pk: {
            volume.pk: volume
            for volume in openstack_models.Volume.objects.filter(
                pk__in=ids[volume_type.pk]
            ).only("pk", "instance_id")
        },
    }
    scopes = {}
    for resource in resources:
        scope = found.get(resource.content_type_id, {}).get(resource.object_id)
        if scope is not None:
            scopes[resource.pk] = scope
    return scopes


def _rules_of(members, scopes):
    for resource in members:
        scope = scopes.get(resource.pk)
        if isinstance(scope, openstack_models.Instance):
            for group in scope.security_groups.all():
                yield from group.rules.all()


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


def discover(
    customer,
    project=None,
    user=None,
    taken_names=(),
    resource_uuids=None,
    environment=None,
):
    """Suggestions for the unheld resources, and the resources another
    infosystem holds; the holder is named only when the user may see it.
    Suggested names avoid taken_names, the infosystem's own components.
    ``infosystem`` is the one being extended, whose own components are not
    offered for a reference.

    Given resource_uuids, only those resources are grouped and listed; a
    suggested pattern is still checked against every unheld resource of the
    offering, so that it does not take one that was left out."""
    queryset = (
        resources_models.Resource.objects.filter(project__customer=customer)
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
        ).select_related(
            "component", "component__environment", "component__environment__customer"
        )
    }
    free = [r for r in resources if r.pk not in held]
    containers = [r for r in free if r.offering.type in CONTAINER_OFFERING_TYPES]
    free = [r for r in free if r.offering.type not in CONTAINER_OFFERING_TYPES]
    scopes = _openstack_scopes(free)
    # A volume attached to an instance is that instance's disk.
    free = [
        r
        for r in free
        if not (
            isinstance(scopes.get(r.pk), openstack_models.Volume)
            and scopes[r.pk].instance_id
        )
    ]

    chosen, wanted = free, set()
    if resource_uuids is not None:
        wanted = {uuid_lib.UUID(str(uuid)).hex for uuid in resource_uuids}
        chosen = [r for r in free if r.uuid.hex in wanted]
        containers = [r for r in containers if r.uuid.hex in wanted]

    groups = defaultdict(list)
    for resource in chosen:
        stem = STEM.sub("", resource.name) or resource.name
        groups[(resource.offering_id, stem)].append(resource)

    by_offering = defaultdict(list)
    for resource in free:
        by_offering[resource.offering_id].append(resource)

    # Organization-wide, a stem found in several projects is named after the
    # project of each group.
    projects_of_stem = defaultdict(set)
    for (_offering_id, stem), members in groups.items():
        projects_of_stem[stem].update(r.project_id for r in members)

    suggestions = []
    used_names: set[str] = set(taken_names)
    suggested_in = {}  # suggested name → the project of its group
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
        projects = {r.project_id for r in members}
        if project is None and len(projects) == 1:
            labelled = f"{name} ({members[0].project.name})"
            # The project tells the groups apart only from a group of another
            # project, or from a name taken by the infosystem.
            clash = name in used_names and suggested_in.get(name) not in projects
            if len(projects_of_stem[stem]) > 1 or (
                clash and labelled not in used_names
            ):
                name = labelled
        base, n = name, 2
        while name in used_names:
            name, n = f"{base} {n}", n + 1
        used_names.add(name)
        suggested_in[name] = members[0].project_id if len(projects) == 1 else None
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
                    stem=stem,
                    rules=list(_rules_of(members, scopes)),
                ),
                selector=selector,
                expected_min=len(members),
                expected_max=len(members),
                offering_uuid=offering.uuid.hex,
                offering_name=offering.name,
                resources=[_resource_row(r) for r in members],
            )
        )

    visible = bindings.visible_environment_ids(
        {binding.component.environment_id for binding in held.values()}, user
    )
    may_update = {}

    def can_reference(holder_environment) -> bool:
        # A reference goes to another infosystem of the organization that
        # the user may change; the holder binds, so it is not a reference.
        if user is None or holder_environment.customer_id != customer.pk:
            return False
        if environment is not None and holder_environment.pk == environment.pk:
            return False
        if holder_environment.customer_id not in may_update:
            may_update[holder_environment.customer_id] = has_permission(
                user, PermissionEnum.UPDATE_INFOSYSTEM, holder_environment.customer
            )
        return may_update[holder_environment.customer_id]

    held_rows = []
    for resource in resources:
        if resource_uuids is not None and resource.uuid.hex not in wanted:
            continue
        binding = held.get(resource.pk)
        if binding is None:
            continue
        holder = binding.component.environment
        shown = holder.pk in visible
        held_rows.append(
            {
                **_resource_row(resource),
                "component_name": binding.component.name if shown else None,
                "environment_name": holder.name if shown else None,
                "environment_uuid": holder.uuid.hex if shown else None,
                "component_uuid": binding.component.uuid.hex if shown else None,
                "can_reference": shown
                and binding.component.kind != enums.ComponentKinds.REFERENCE
                and can_reference(holder),
            }
        )
    return {
        "suggestions": [dataclasses.asdict(s) for s in suggestions],
        "held": held_rows,
        "containers": [
            {
                **_resource_row(resource),
                "offering_uuid": resource.offering.uuid.hex,
                "offering_name": resource.offering.name,
                "offering_type": resource.offering.type,
            }
            for resource in containers
        ],
    }
