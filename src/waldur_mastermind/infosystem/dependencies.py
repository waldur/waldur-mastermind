"""Dependencies between the components of an infosystem.

**Cycles.** Edges of type depends_on give a start order, so the confirmed
ones may not form a cycle. Detected edges that nobody has confirmed yet, and
dismissed ones, do not count: they are suggestions.

**Detection from security-group rules.** For each OpenStack instance behind a
component (a marketplace resource whose scope is a ``waldur_openstack``
Instance), each port is read with its security groups (the port's own, or the
instance's when the port's are not synced). An ingress rule of a group held
by a port of B that admits traffic

- from a remote security group held by a port of A, or
- from a CIDR that contains an internal (fixed) IP of A,

on port P suggests the edge A → B : P, when three more things hold.

1. *A network path.* A port of A reaches the port of B: both are on the same
   subnet or network, or their subnets are joined by one router (the
   router's interface ports, or ``SubNet.router`` while the subnet is
   connected). For a CIDR rule the address inside the range must be the one
   on that path, so the same private range reused in another tenant, or on a
   network the target cannot reach, is not matched. A remote-group rule is
   tenant-scoped already (the remote group is a group of the same tenant),
   and still needs the path: without one it becomes a low-confidence hint
   "no shared network or router". Floating IPs are never matched, so a rule
   that only makes sense from outside (an address beyond the tenant's
   networks) gives nothing. ``detail.via`` names the network, subnet or
   router of the path.
2. *Egress.* When A's groups hold egress rules, one of them must admit the
   traffic to B (B's group, or a range holding B's address on the path, on
   that port and protocol); the default allow-all egress does. Otherwise the
   pair is a hint "egress … do not admit it". A group without any egress rule
   recorded is taken as unrestricted ("none recorded"), as Waldur may not
   have pulled them. ``detail.rules[].egress`` names the rule, or "default".
3. *Port security.* A port with port security disabled is filtered by no
   group, so rules say nothing about it: it gives no edge either way and is
   listed under ``unfiltered_ports``.

The rule must name a TCP or UDP port (or a narrow range, given by its first
port). A rule open to every address (a /0 CIDR) says nothing about who talks
to whom and is skipped, as is one open to any protocol or every port, except
from another remote group: that is a possible dependency on an unknown port,
returned as a low-confidence hint with no port.

**Broad rules.** A CIDR rule that holds a whole subnet of a source, or admits
more than one source component, does not tell which of them calls the target.
Its edges are kept with ``detail.confidence = "low"`` and ranked after the
specific ones; past MAX_BROAD_SOURCES source components no edge is made, and
the rule is only summarized under ``broad_rules``. Every broad rule is listed
there, with ``summarized`` telling which case it is.

**Gaps.** Neutron firewall groups (FWaaS) are neither modelled nor pulled by
waldur_openstack, so a firewall between subnets is not seen; static routes
(``Router.routes``, ``SubNet.host_routes``), paths through two routers, and
``allowed_address_pairs`` (a virtual IP held by several ports) are not
followed either. A port with no subnet or network synced reaches only a port
with the same subnet id in its fixed IPs in the same tenant.

Kubernetes is not read: the Rancher models know which workloads a service
selects, but not which workloads call a service, so they give no edge
between components.
"""

from __future__ import annotations

import dataclasses
import ipaddress
from collections import defaultdict, deque
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace.resources.models import Resource
from waldur_openstack import models as openstack_models
from waldur_openstack.enums import SecurityGroupRuleDirections

from . import bindings, enums, log, models

# A rule opening more ports than this is a wide opening, not a service.
MAX_PORT_RANGE = 100
PORT_PROTOCOLS = ("tcp", "udp")
# Neutron stores a protocol by name or by its IANA number.
PROTOCOL_NUMBERS = {"1": "icmp", "6": "tcp", "17": "udp", "58": "ipv6-icmp"}


def protocol_name(protocol):
    """The rule's protocol by name, lower case; "" for any protocol."""
    protocol = (protocol or "").strip().lower()
    return PROTOCOL_NUMBERS.get(protocol, protocol)


# A broad rule admitting more source components than this is only summarized.
MAX_BROAD_SOURCES = 5
ROUTER_INTERFACE_OWNERS = (
    "network:router_interface",
    "network:router_interface_distributed",
    "network:ha_router_replicated_interface",
)


def counts_for_cycles(type_, confirmed, dismissed) -> bool:
    return (
        type_ == enums.DependencyTypes.DEPENDS_ON and bool(confirmed) and not dismissed
    )


def find_cycle(environment_id, from_component, to_component, exclude_pk=None):
    """The components of the cycle that the edge from → to would close, as
    [from, to, …, from], or None. Only the confirmed depends_on edges that
    are not dismissed count."""
    edges = models.Dependency.objects.filter(
        environment_id=environment_id,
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
    environment_id, from_component, to_component, type_, confirmed, dismissed, pk=None
):
    """Raise a ValidationError naming the cycle the edge would close."""
    if not counts_for_cycles(type_, confirmed, dismissed):
        return
    cycle = find_cycle(environment_id, from_component, to_component, pk)
    if cycle:
        raise serializers.ValidationError(
            {
                "non_field_errors": [
                    _("This dependency would close a cycle: %s.") % " → ".join(cycle)
                ],
                "cycle": cycle,
            }
        )


HIGH = "high"
LOW = "low"
BROAD_REASON = "rule admits the whole subnet/range"
UNREACHABLE_REASON = "no shared network or router"
EGRESS_REASON = "the egress rules of the source do not admit it"
ANY_PORT_REASON = "rule admits any port from the group"
# The reasons above are kept as they are written, in a dependency's stored
# detail too; these are what the portal shows for them, in its language.
REASON_TEXT = {
    BROAD_REASON: gettext_lazy("rule admits the whole subnet/range"),
    UNREACHABLE_REASON: gettext_lazy("no shared network or router"),
    EGRESS_REASON: gettext_lazy("the egress rules of the source do not admit it"),
    ANY_PORT_REASON: gettext_lazy("rule admits any port from the group"),
}


def reason_text(reason):
    """A detection ``reason`` in the active language; any other value as it
    is."""
    return str(REASON_TEXT[reason]) if reason in REASON_TEXT else reason


def detail_text(detail):
    """A dependency's detection ``detail`` as the portal shows it: its
    reason in the active language."""
    if isinstance(detail, dict) and "reason" in detail:
        return {**detail, "reason": reason_text(detail["reason"])}
    return detail


@dataclasses.dataclass
class DetectedEdge:
    from_key: object
    to_key: object
    port: int
    # None when the edge is open on both TCP and UDP.
    protocol: str | None
    rules: list = dataclasses.field(default_factory=list)
    # True once a rule that is not broad supports the edge.
    specific: bool = False
    via: dict | None = None

    @property
    def confidence(self):
        return HIGH if self.specific else LOW

    @property
    def detail(self):
        detail = {
            "source": "security_groups",
            "confidence": self.confidence,
            "rules": self.rules,
            "via": self.via,
        }
        if not self.specific:
            detail["reason"] = BROAD_REASON
        return detail


@dataclasses.dataclass
class Detection:
    """Edges worth storing as suggestions, and what is worth saying but not
    storing: low-confidence hints (port unknown, no network path, egress
    closed), broad rules, and ports that security groups do not filter."""

    edges: list = dataclasses.field(default_factory=list)
    hints: list = dataclasses.field(default_factory=list)
    broad_rules: list = dataclasses.field(default_factory=list)
    unfiltered_ports: list = dataclasses.field(default_factory=list)

    def report(self, name=lambda key: key):
        """The hints, broad rules and unfiltered ports, with each key given
        by its name."""
        return {
            "hints": [
                {
                    **hint,
                    "from_component": name(hint["from_component"]),
                    "to_component": name(hint["to_component"]),
                    "reason": reason_text(hint["reason"]),
                }
                for hint in self.hints
            ],
            "broad_rules": [
                {**rule, "to_component": name(rule["to_component"])}
                for rule in self.broad_rules
            ],
            "unfiltered_ports": [
                {**port, "component": name(port["component"])}
                for port in self.unfiltered_ports
            ],
        }


@dataclasses.dataclass
class _Address:
    ip: object
    # A SubNet pk, or (tenant pk, backend id) for a subnet Waldur has not
    # synced, or None when the port does not say.
    subnet: object
    subnet_name: str


@dataclasses.dataclass
class _Port:
    key: object
    instance_name: str
    name: str
    tenant_id: int
    network_id: int | None
    network_name: str
    groups: set
    addresses: list


def _rule_port(rule):
    if rule.protocol not in PORT_PROTOCOLS or rule.from_port is None:
        return None
    to_port = rule.to_port if rule.to_port is not None else rule.from_port
    if rule.from_port < 1 or to_port - rule.from_port > MAX_PORT_RANGE:
        return None
    return rule.from_port


def _of_ethertype(rule, addresses):
    """The addresses of the IP version the rule admits: an IPv6 rule lets
    nothing in over IPv4."""
    if not rule.ethertype:
        return addresses
    return [a for a in addresses if f"IPv{a.ip.version}" == rule.ethertype]


def _admits_any_port(rule):
    """Any protocol, or every port of TCP or UDP."""
    if not rule.protocol:
        return True
    return rule.protocol in PORT_PROTOCOLS and _rule_port(rule) is None


def _cidr(cidr):
    try:
        return ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return None


def _network(cidr):
    """The rule's range, unless it is every address."""
    network = _cidr(cidr)
    return network if network is not None and network.prefixlen else None


def _rule_row(rule):
    row = {
        "id": rule.backend_id or str(rule.pk),
        "security_group": rule.security_group.name,
        "protocol": rule.protocol,
        "from_port": rule.from_port,
        "to_port": rule.to_port,
    }
    if rule.remote_group_id:
        row["remote_group"] = rule.remote_group.name
    elif rule.cidr:
        row["cidr"] = rule.cidr
    return row


def _is_allow_all_egress(rule):
    return (
        not rule.protocol
        and not rule.remote_group_id
        and (rule.from_port is None or rule.from_port < 1)
        and (not rule.cidr or not (_cidr(rule.cidr) and _cidr(rule.cidr).prefixlen))
    )


class _Topology:
    """Which ports can reach which: the same subnet, the same network, or
    subnets joined by one router (its interface ports, or the subnet's
    router while it is connected)."""

    def __init__(self, ports):
        raw_ids = {
            fixed_ip.get("subnet_id")
            for port in ports
            for fixed_ip in port.fixed_ips or []
            if isinstance(fixed_ip, dict) and fixed_ip.get("subnet_id")
        }
        subnet_pks = {port.subnet_id for port in ports if port.subnet_id}
        subnets = openstack_models.SubNet.objects.filter(
            Q(backend_id__in=raw_ids) | Q(pk__in=subnet_pks)
        ).select_related("network", "router")
        self.subnets = {subnet.pk: subnet for subnet in subnets}
        self.by_backend_id = defaultdict(list)
        for subnet in subnets:
            self.by_backend_id[subnet.backend_id].append(subnet)

        self.routers = defaultdict(set)  # subnet pk → router pks
        self.router_names = {}
        for subnet in subnets:
            if subnet.router_id and subnet.is_connected:
                self.routers[subnet.pk].add(subnet.router_id)
                router = cast("openstack_models.Router", subnet.router)
                self.router_names[subnet.router_id] = router.name
        interfaces = list(
            openstack_models.Port.objects.filter(
                network_id__in={subnet.network_id for subnet in subnets},
                device_owner__in=ROUTER_INTERFACE_OWNERS,
            ).prefetch_related("routers")
        )
        by_device = {
            router.backend_id: router
            for router in openstack_models.Router.objects.filter(
                backend_id__in={p.device_id for p in interfaces if p.device_id}
            )
        }
        for interface in interfaces:
            routers = list(interface.routers.all())
            if interface.device_id in by_device:
                routers.append(by_device[interface.device_id])
            for address in self.addresses(interface):
                if isinstance(address.subnet, int):
                    for router in routers:
                        self.routers[address.subnet].add(router.pk)
                        self.router_names[router.pk] = router.name

    def _subnet(self, port, raw_id):
        candidates = self.by_backend_id.get(raw_id, [])
        for subnet in candidates:
            if subnet.network_id == port.network_id:
                return subnet
        for subnet in candidates:
            if subnet.tenant_id == port.tenant_id:
                return subnet
        if len(candidates) == 1:
            return candidates[0]
        return None

    def addresses(self, port):
        result = []
        for fixed_ip in port.fixed_ips or []:
            try:
                ip = ipaddress.ip_address(fixed_ip["ip_address"])
            except (KeyError, TypeError, ValueError):
                continue
            raw_id = fixed_ip.get("subnet_id")
            subnet = self._subnet(port, raw_id) if raw_id else None
            if subnet is None and not raw_id and port.subnet_id in self.subnets:
                subnet = self.subnets[port.subnet_id]
            if subnet is not None:
                result.append(_Address(ip, subnet.pk, subnet.name))
            elif raw_id:
                # Not synced: the same id in the same tenant is the same
                # subnet, nothing more can be said.
                result.append(_Address(ip, (port.tenant_id, raw_id), raw_id))
            else:
                result.append(_Address(ip, None, ""))
        return result

    def network_of(self, port, address):
        if isinstance(address.subnet, int):
            return self.subnets[address.subnet].network_id
        return port.network_id

    def covers_subnet(self, network, address):
        """Whether the range holds the address's whole subnet."""
        if not isinstance(address.subnet, int):
            return False
        subnet = _cidr(self.subnets[address.subnet].cidr or "")
        return (
            subnet is not None
            and subnet.version == network.version
            and network.supernet_of(subnet)
        )

    def reach(self, source, target, source_addresses=None):
        """(via, the target's address) of the first path from one of the
        source's addresses to the target, or (None, None)."""
        if source_addresses is None:
            source_addresses = source.addresses
        for a in source_addresses:
            for b in target.addresses:
                if a.ip.version != b.ip.version:
                    continue
                if a.subnet is not None and a.subnet == b.subnet:
                    return {
                        "network": target.network_name or None,
                        "subnet": b.subnet_name,
                    }, b
        for a in source_addresses:
            for b in target.addresses:
                if a.ip.version != b.ip.version:
                    continue
                network = self.network_of(target, b)
                if network and network == self.network_of(source, a):
                    return {"network": target.network_name or None}, b
        for a in source_addresses:
            for b in target.addresses:
                if a.ip.version != b.ip.version:
                    continue
                shared = self.routers.get(a.subnet, set()) & self.routers.get(
                    b.subnet, set()
                )
                if shared:
                    router = min(shared)
                    return {
                        "router": self.router_names[router],
                        "subnet": a.subnet_name,
                        "to_subnet": b.subnet_name,
                    }, b
        return None, None


def _egress(source, target, address, port, protocol, egress_rules):
    """What lets the source send to the target's address on the port: a row
    for the egress rule, "default" for an allow-all one, "none recorded"
    when the source's groups hold no egress rule at all, or None when its
    egress rules shut the traffic out."""
    rules = [rule for group in source.groups for rule in egress_rules[group]]
    if not rules:
        return "none recorded"
    for rule in rules:
        if rule.protocol and rule.protocol != protocol:
            continue
        if (
            rule.from_port is not None
            and rule.from_port >= 1
            and port is not None
            and not (rule.from_port <= port <= (rule.to_port or rule.from_port))
        ):
            continue
        version = address.ip.version if address else None
        if rule.ethertype and version and rule.ethertype != f"IPv{version}":
            continue
        if rule.remote_group_id:
            if rule.remote_group_id in target.groups:
                return _rule_row(rule)
            continue
        if rule.cidr:
            network = _cidr(rule.cidr)
            if network is None or address is None:
                continue
            if network.prefixlen and address.ip not in network:
                continue
            if network.version != address.ip.version:
                continue
        return "default" if _is_allow_all_egress(rule) else _rule_row(rule)
    return None


def detect(groups) -> Detection:
    """What the security-group rules of the OpenStack instances among the
    groups of marketplace resources say about the edges between them.

    ``groups`` maps a key (a component, or the name of a proposed one) to
    its resources. The edges come sorted by confidence, then by the keys'
    order in ``groups``, then by port."""
    instance_type = ContentType.objects.get_for_model(openstack_models.Instance)
    key_of_instance = {}
    for key, resources in groups.items():
        for resource in resources:
            if resource.content_type_id == instance_type.id and resource.object_id:
                key_of_instance[resource.object_id] = key
    result = Detection()
    if not key_of_instance:
        return result

    instances = list(
        openstack_models.Instance.objects.filter(
            pk__in=key_of_instance
        ).prefetch_related(
            "security_groups", "ports__security_groups", "ports__network"
        )
    )
    topology = _Topology([port for i in instances for port in i.ports.all()])
    ports = []
    for instance in instances:
        key = key_of_instance[instance.pk]
        instance_groups = {group.pk for group in instance.security_groups.all()}
        for port in instance.ports.all():
            addresses = topology.addresses(port)
            if not port.port_security_enabled:
                result.unfiltered_ports.append(
                    {
                        "component": key,
                        "instance": instance.name,
                        "port": port.name or port.backend_id or "",
                        "ips": [str(address.ip) for address in addresses],
                    }
                )
                continue
            ports.append(
                _Port(
                    key=key,
                    instance_name=instance.name,
                    name=port.name or port.backend_id or "",
                    tenant_id=port.tenant_id,
                    network_id=port.network_id,
                    network_name=port.network.name if port.network else "",
                    # A port's own groups are what OpenStack applies; the
                    # instance's stand in when the port's are not synced.
                    groups={g.pk for g in port.security_groups.all()}
                    or instance_groups,
                    addresses=addresses,
                )
            )

    held_by = defaultdict(list)  # security group pk → ports
    for port in ports:
        for group in port.groups:
            held_by[group].append(port)
    egress_rules = defaultdict(list)
    ingress_rules = []
    for rule in (
        openstack_models.SecurityGroupRule.objects.filter(security_group_id__in=held_by)
        .select_related("security_group", "remote_group")
        .order_by("pk")
    ):
        # Read only, never saved: the rules compare protocols by name.
        rule.protocol = protocol_name(rule.protocol)
        if rule.direction == SecurityGroupRuleDirections.EGRESS:
            egress_rules[rule.security_group_id].append(rule)
        else:
            ingress_rules.append(rule)

    order = {key: index for index, key in enumerate(groups)}
    edges = {}
    hints = {}

    def hint(source, target, port, protocol, reason, rule, via=None):
        hints.setdefault(
            (order[source], order[target], port or 0, reason),
            {
                "from_component": source,
                "to_component": target,
                "port": port,
                "protocol": protocol or None,
                "confidence": LOW,
                "reason": reason,
                "rule": _rule_row(rule),
                "via": via,
            },
        )

    for rule in ingress_rules:
        targets = held_by[rule.security_group_id]
        port = _rule_port(rule)
        if port is None:
            # Any protocol or every port tells nothing, unless it names
            # another group: then the group's holders talk to these on
            # something.
            if (
                rule.remote_group_id
                and rule.remote_group_id != rule.security_group_id
                and _admits_any_port(rule)
            ):
                for target in targets:
                    for source in held_by.get(rule.remote_group_id, []):
                        if source.key == target.key:
                            continue
                        admitted = _of_ethertype(rule, source.addresses)
                        if not admitted:
                            continue
                        via, _address = topology.reach(source, target, admitted)
                        if via is not None:
                            hint(
                                source.key,
                                target.key,
                                None,
                                rule.protocol,
                                ANY_PORT_REASON,
                                rule,
                                via,
                            )
            continue

        matches = defaultdict(list)  # target key → (source, via, egress)
        broad_of = {}
        if rule.remote_group_id:
            # A remote group is a group of the rule's own tenant, so its
            # holders are too.
            for target in targets:
                for source in held_by.get(rule.remote_group_id, []):
                    if source.key == target.key:
                        continue
                    admitted = _of_ethertype(rule, source.addresses)
                    if not admitted:
                        continue
                    via, address = topology.reach(source, target, admitted)
                    if via is None:
                        hint(
                            source.key,
                            target.key,
                            port,
                            rule.protocol,
                            UNREACHABLE_REASON,
                            rule,
                        )
                        continue
                    egress = _egress(
                        source, target, address, port, rule.protocol, egress_rules
                    )
                    if egress is None:
                        hint(
                            source.key,
                            target.key,
                            port,
                            rule.protocol,
                            EGRESS_REASON,
                            rule,
                            via,
                        )
                        continue
                    matches[target.key].append((source, via, egress))
        elif rule.cidr:
            network = _network(rule.cidr)
            if network is None:
                continue
            for target in targets:
                covers = False
                for source in ports:
                    if source.key == target.key:
                        continue
                    inside = [
                        a
                        for a in source.addresses
                        if a.ip.version == network.version and a.ip in network
                    ]
                    if not inside:
                        continue
                    # The address must be on a subnet the target reaches:
                    # the same range in another tenant is another host.
                    via, address = topology.reach(source, target, inside)
                    if via is None:
                        continue
                    covers = covers or any(
                        topology.covers_subnet(network, a) for a in inside
                    )
                    egress = _egress(
                        source, target, address, port, rule.protocol, egress_rules
                    )
                    if egress is None:
                        hint(
                            source.key,
                            target.key,
                            port,
                            rule.protocol,
                            EGRESS_REASON,
                            rule,
                            via,
                        )
                        continue
                    matches[target.key].append((source, via, egress))
                sources = {source.key for source, _via, _egress in matches[target.key]}
                if covers or len(sources) > 1:
                    broad_of[target.key] = len(sources)
        else:
            continue

        for target_key, found in matches.items():
            broad = target_key in broad_of
            if broad:
                summarized = broad_of[target_key] > MAX_BROAD_SOURCES
                result.broad_rules.append(
                    {
                        "to_component": target_key,
                        "port": port,
                        "protocol": rule.protocol,
                        "cidr": rule.cidr,
                        "security_group": rule.security_group.name,
                        "sources_count": broad_of[target_key],
                        "summarized": summarized,
                    }
                )
                if summarized:
                    continue
            for source, via, egress in found:
                edge = edges.setdefault(
                    (order[source.key], order[target_key], port),
                    DetectedEdge(source.key, target_key, port, rule.protocol),
                )
                # One dependency per port: open on both TCP and UDP, it is
                # on either.
                if edge.protocol != rule.protocol:
                    edge.protocol = None
                if edge.via is None or (not broad and not edge.specific):
                    edge.via = via
                edge.specific = edge.specific or not broad
                row = {**_rule_row(rule), "via": via, "egress": egress}
                if row not in edge.rules:
                    edge.rules.append(row)

    result.edges = sorted(
        edges.values(),
        key=lambda e: (not e.specific, order[e.from_key], order[e.to_key], e.port),
    )
    # A hint is moot where an edge says the same: on its port, or on any
    # port for a hint that names none.
    pairs = {(source, target) for source, target, _port in edges}
    result.hints = [
        h
        for (source, target, port, _reason), h in sorted(hints.items())
        if (source, target, h["port"]) not in edges
        and (h["port"] is not None or (source, target) not in pairs)
    ]
    return result


def bound_groups(environment):
    """Each component of the infosystem with the resources it is bound to
    now, in the order of the components. A reference has the resources of
    the component it refers to, so that edges to and from a shared
    component are found."""
    groups = {}
    components = environment.components.select_related("referenced").order_by(
        "name", "pk"
    )
    for component in components:
        groups[component] = [
            binding.resource
            for binding in bindings.effective_live_bindings(component)
            if binding.resource is not None
        ]
    return groups


def detect_for_environment(environment):
    """Store the edges detected between the infosystem's components as
    unconfirmed suggestions, and return them with the detection. An edge
    already there, confirmed, changed or dismissed by a user, is left as it
    is."""
    detection = detect(bound_groups(environment))
    found = detection.edges
    created = []
    with transaction.atomic():
        models.InfosystemEnvironment.objects.select_for_update().get(pk=environment.pk)
        existing = set(
            models.Dependency.objects.filter(environment=environment).values_list(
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
                            environment=environment,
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
        for dependency in created:
            log.emit(
                environment,
                EventType.INFOSYSTEM_DEPENDENCY_DETECTED,
                "Dependency {from_component_name} → {to_component_name} has "
                "been detected in infosystem {infosystem_name}.",
                **log.dependency_context(dependency),
            )
        update_backing(environment, detection)
    return created, detection


def update_backing(environment, detection):
    """Mark the dependencies the rules once admitted and admit no longer, and
    clear the mark on those they admit again.

    A dependency is tracked when detection found it: one it suggested, or one
    a user added that detection then matched, whose ``detail`` keeps the
    rules. One a user added that no rule ever admitted is not tracked, so it
    is never flagged. Dismissed ones are left alone. Returns the dependencies
    that changed."""
    found = {
        (edge.from_key.pk, edge.to_key.pk, edge.port): edge for edge in detection.edges
    }
    now = timezone.now()
    changed = []
    tracked = models.Dependency.objects.filter(
        environment=environment, dismissed=False
    ).select_related("from_component", "to_component", "environment__infosystem")
    for dependency in tracked:
        edge = found.get(
            (dependency.from_component_id, dependency.to_component_id, dependency.port)
        )
        if edge is not None and not dependency.detail.get("rules"):
            # A user's dependency the rules now admit: tracked from here on.
            dependency.detail = {**dependency.detail, **edge.detail}
            dependency.save(update_fields=["detail"])
        is_tracked = dependency.origin == enums.DependencyOrigins.DETECTED or bool(
            dependency.detail.get("rules")
        )
        if not is_tracked:
            continue
        if edge is None and dependency.unbacked_since is None:
            dependency.unbacked_since = now
            dependency.save(update_fields=["unbacked_since"])
            changed.append(dependency)
            log.emit(
                environment,
                EventType.INFOSYSTEM_DEPENDENCY_UNBACKED,
                "No security-group rule admits dependency {from_component_name} → "
                "{to_component_name} in infosystem {infosystem_name} any more.",
                **log.dependency_context(dependency),
            )
        elif edge is not None and dependency.unbacked_since is not None:
            dependency.unbacked_since = None
            dependency.save(update_fields=["unbacked_since"])
            changed.append(dependency)
            log.emit(
                environment,
                EventType.INFOSYSTEM_DEPENDENCY_BACKED,
                "Security-group rules admit dependency {from_component_name} → "
                "{to_component_name} in infosystem {infosystem_name} again.",
                **log.dependency_context(dependency),
            )
    return changed


def environments_in_tenants(tenant_ids):
    """The environments whose components are bound to instances in these
    tenants, or refer to components that are. A rule in a tenant can admit
    any group of the tenant by reference, so a change to one may change the
    dependencies of any instance there."""
    instances = openstack_models.Instance.objects.filter(tenant_id__in=tenant_ids)
    resources = Resource.objects.filter(
        content_type=ContentType.objects.get_for_model(openstack_models.Instance),
        object_id__in=instances.values("id"),
    )
    bound = models.Component.objects.filter(
        bindings__resource__in=resources, bindings__unbound_at__isnull=True
    )
    return models.InfosystemEnvironment.objects.filter(
        Q(components__in=bound) | Q(components__referenced__in=bound)
    ).distinct()
