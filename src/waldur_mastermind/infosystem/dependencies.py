"""Dependencies between the components of an infosystem.

**Cycles.** Edges of type depends_on give a start order, so the confirmed
ones may not form a cycle. Detected edges that nobody has confirmed yet, and
dismissed ones, do not count: they are suggestions.

**Detection from security-group rules.** For each OpenStack instance behind a
component (a marketplace resource whose scope is a ``waldur_openstack``
Instance), the security groups of the instance and of its ports are read. An
ingress rule of a group held by instance B that admits traffic

- from a remote security group held by instance A, or
- from a CIDR that contains an internal (fixed) IP of instance A,

on port P suggests the edge A → B : P. The rule must name a TCP or UDP port
(or a narrow range, given by its first port); rules open to any port, to any
protocol, or to every address (a /0 CIDR) say nothing about who talks to
whom and are skipped. Egress rules are not read: most groups allow all egress.

Kubernetes is not read: the Rancher models know which workloads a service
selects, but not which workloads call a service, so they give no edge
between components.
"""

from __future__ import annotations

import dataclasses
import ipaddress
from collections import defaultdict, deque

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_openstack import models as openstack_models

from . import enums, models

# A rule opening more ports than this is a wide opening, not a service.
MAX_PORT_RANGE = 100
PORT_PROTOCOLS = ("tcp", "udp")


def counts_for_cycles(type_, confirmed, dismissed) -> bool:
    return (
        type_ == enums.DependencyTypes.DEPENDS_ON and bool(confirmed) and not dismissed
    )


def find_cycle(infosystem_id, from_component, to_component, exclude_pk=None):
    """The components of the cycle that the edge from → to would close, as
    [from, to, …, from], or None. Only the confirmed depends_on edges that
    are not dismissed count."""
    edges = models.Dependency.objects.filter(
        infosystem_id=infosystem_id,
        type=enums.DependencyTypes.DEPENDS_ON,
        confirmed=True,
        dismissed=False,
    )
    if exclude_pk is not None:
        edges = edges.exclude(pk=exclude_pk)
    successors = defaultdict(set)
    for source, target in edges.values_list("from_component_id", "to_component_id"):
        successors[source].add(target)
    # A path to → … → from closes the cycle.
    start, goal = to_component.pk, from_component.pk
    previous = {start: None}
    queue = deque([start])
    while queue:
        node = queue.popleft()
        if node == goal:
            break
        for target in sorted(successors[node]):
            if target not in previous:
                previous[target] = node
                queue.append(target)
    if goal not in previous:
        return None
    path = []
    node = goal
    while node is not None:
        path.append(node)
        node = previous[node]
    path.reverse()  # to → … → from
    names = dict(models.Component.objects.filter(pk__in=path).values_list("pk", "name"))
    return [from_component.name] + [names[pk] for pk in path]


def assert_acyclic(
    infosystem_id, from_component, to_component, type_, confirmed, dismissed, pk=None
):
    """Raise a ValidationError naming the cycle the edge would close."""
    if not counts_for_cycles(type_, confirmed, dismissed):
        return
    cycle = find_cycle(infosystem_id, from_component, to_component, pk)
    if cycle:
        raise serializers.ValidationError(
            {
                "non_field_errors": [
                    _("This dependency would close a cycle: %s.") % " → ".join(cycle)
                ],
                "cycle": cycle,
            }
        )


@dataclasses.dataclass
class DetectedEdge:
    from_key: object
    to_key: object
    port: int
    protocol: str
    rules: list = dataclasses.field(default_factory=list)

    @property
    def detail(self):
        return {"source": "security_groups", "rules": self.rules}


def _rule_port(rule):
    if rule.protocol not in PORT_PROTOCOLS or rule.from_port is None:
        return None
    to_port = rule.to_port if rule.to_port is not None else rule.from_port
    if rule.from_port < 1 or to_port - rule.from_port > MAX_PORT_RANGE:
        return None
    return rule.from_port


def _network(cidr):
    try:
        network = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None
    return network if network.prefixlen else None


def _ips(port):
    for fixed_ip in port.fixed_ips or []:
        try:
            yield ipaddress.ip_address(fixed_ip["ip_address"])
        except (KeyError, TypeError, ValueError):
            continue


def detect(groups) -> list[DetectedEdge]:
    """Edges between groups of marketplace resources, from the security-group
    rules of the OpenStack instances among them.

    ``groups`` maps a key (a component, or the name of a proposed one) to
    its resources. The edges come sorted by the keys' order in ``groups``,
    then by port."""
    instance_type = ContentType.objects.get_for_model(openstack_models.Instance)
    key_of_instance = {}
    for key, resources in groups.items():
        for resource in resources:
            if resource.content_type_id == instance_type.id and resource.object_id:
                key_of_instance[resource.object_id] = key
    if not key_of_instance:
        return []

    instances = openstack_models.Instance.objects.filter(
        pk__in=key_of_instance
    ).prefetch_related("security_groups", "ports__security_groups")
    holders = defaultdict(set)  # security group id → keys
    addresses = []  # (ip, key)
    for instance in instances:
        key = key_of_instance[instance.pk]
        for group in instance.security_groups.all():
            holders[group.pk].add(key)
        for port in instance.ports.all():
            for group in port.security_groups.all():
                holders[group.pk].add(key)
            addresses.extend((ip, key) for ip in _ips(port))

    order = {key: index for index, key in enumerate(groups)}
    edges = {}
    rules = (
        openstack_models.SecurityGroupRule.objects.filter(
            security_group_id__in=holders,
            direction=openstack_models.SecurityGroupRule.INGRESS,
        )
        .select_related("security_group", "remote_group")
        .order_by("pk")
    )
    for rule in rules:
        port = _rule_port(rule)
        if port is None:
            continue
        if rule.remote_group_id:
            sources = holders.get(rule.remote_group_id, set())
            match = {"remote_group": rule.remote_group.name}
        elif rule.cidr:
            network = _network(rule.cidr)
            if network is None:
                continue
            sources = {
                key
                for ip, key in addresses
                if ip.version == network.version and ip in network
            }
            match = {"cidr": rule.cidr}
        else:
            continue
        for target in holders[rule.security_group_id]:
            for source in sources:
                if source == target:
                    continue
                edge = edges.setdefault(
                    (order[source], order[target], port),
                    DetectedEdge(source, target, port, rule.protocol),
                )
                edge.rules.append(
                    {
                        "id": rule.backend_id or str(rule.pk),
                        "security_group": rule.security_group.name,
                        "protocol": rule.protocol,
                        "from_port": rule.from_port,
                        "to_port": rule.to_port,
                        **match,
                    }
                )
    return [edges[key] for key in sorted(edges)]


def bound_groups(infosystem):
    """Each component of the infosystem with the resources it is bound to
    now, in the order of the components."""
    groups = {}
    components = infosystem.components.order_by("name", "pk")
    for component in components:
        groups[component] = [
            binding.resource
            for binding in component.bindings.filter(
                unbound_at__isnull=True, resource__isnull=False
            ).select_related("resource")
        ]
    return groups


def detect_for_infosystem(infosystem) -> list[models.Dependency]:
    """Store the edges detected between the infosystem's components as
    unconfirmed suggestions. An edge already there, confirmed, changed or
    dismissed by a user, is left as it is."""
    found = detect(bound_groups(infosystem))
    created = []
    with transaction.atomic():
        models.Infosystem.objects.select_for_update().get(pk=infosystem.pk)
        existing = set(
            models.Dependency.objects.filter(infosystem=infosystem).values_list(
                "from_component_id", "to_component_id", "port"
            )
        )
        for edge in found:
            if (edge.from_key.pk, edge.to_key.pk, edge.port) in existing:
                continue
            try:
                with transaction.atomic():
                    created.append(
                        models.Dependency.objects.create(
                            infosystem=infosystem,
                            from_component=edge.from_key,
                            to_component=edge.to_key,
                            port=edge.port,
                            protocol=edge.protocol or None,
                            origin=enums.DependencyOrigins.DETECTED,
                            confirmed=False,
                            detail=edge.detail,
                        )
                    )
            except IntegrityError:
                continue
    return created
