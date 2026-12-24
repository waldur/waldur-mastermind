"""An infosystem as a ``drim/v1beta1`` manifest.

Waldur writes the manifest from what it knows of the infosystem; a DR
service only reads it (spec §9.5). One ``type: vm`` component per OpenStack
instance bound to a component of the infosystem:

* ``requirements`` from the instance (cores, memory), ``disks`` from its
  volumes (the bootable one is the system disk), ``source`` as platform
  identity only (§6.1: Nova server and Cinder volume IDs, no backend facts);
* ``topology`` (§6.8a) from its ports: networks, addresses, and every rule of
  its security groups, ingress and egress, with ``remoteRef`` naming a peer
  group rather than a literal range wherever the source rule does;
* ``relationships`` from the confirmed dependencies between the infosystem's
  components, one per pair of instances, with a TCP ``startupGate`` probed by
  the DR service where the port is known.

The depends-on edges must form a DAG: a cycle is refused here, before anything
reaches a DR service (§6.4). ``bootOrder`` is the instance's depth in that DAG
and only breaks ties within a level.

``metadata.runbook`` and ``spec.gates`` come from the DR policy's enabled
gates (see gates.py): where a recovery, a validation or a failback stops for
people, and what each stop asks for.

Validation levels are generated: package integrity, every VM running, and per
relationship with a port both the permitted flow (``reachable``) and, from
every other VM of the infosystem, the same flow ``blocked`` (§8.2a). Level 3
comes from the DR policy, a check naming an infosystem component written once
per instance of it; without one the pre-flight report says a torn capture
would go unnoticed (§8.2).
"""

from __future__ import annotations

import copy
import math
import re
import unicodedata
from collections import defaultdict
from typing import TYPE_CHECKING, cast

from django.contrib.contenttypes.models import ContentType
from django.utils.translation import gettext as _

from waldur_openstack import models as openstack_models

from .. import enums, models
from . import durations, gates

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.resources.models import Resource

MAX_NAME = 63
GATE_TIMEOUT_SECONDS = 600
VALIDATION_TTL_SECONDS = 7200

# A manifest component's role (§5) from its infosystem component's. A
# recovery boots web and application components after the
# before-applications gates (§9.6); the backing services an infosystem names
# (caches, queues, load balancers, monitoring) are infrastructure to it.
MANIFEST_ROLES = {
    enums.ComponentRoles.WEB: "web",
    enums.ComponentRoles.APPLICATION: "application",
    enums.ComponentRoles.DATABASE: "database",
    enums.ComponentRoles.ACCESS: "access",
    enums.ComponentRoles.CACHE: "infrastructure",
    enums.ComponentRoles.QUEUE: "infrastructure",
    enums.ComponentRoles.LOAD_BALANCER: "infrastructure",
    enums.ComponentRoles.MONITORING: "infrastructure",
    enums.ComponentRoles.OTHER: "other",
}


class ManifestError(Exception):
    """The infosystem cannot be written as a manifest."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# German letters as German spells them without diacritics, before the rest
# lose theirs: "Süd" is "sued", not "s-d".
TRANSLITERATION = str.maketrans({"ä": "ae", "ö": "oe", "ü": "ue", "ß": "ss"})


def slug(text: str, fallback: str = "x") -> str:
    """A DRIM name: lowercase letters, digits and dashes, at most 63."""
    text = (text or "").lower().translate(TRANSLITERATION)
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    value = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    return (value or fallback)[:MAX_NAME].strip("-") or fallback


def _gib(mib: int) -> int:
    return max(1, math.ceil((mib or 0) / 1024))


def _ports(rule) -> str | None:
    if rule.from_port is None or rule.from_port < 1:
        return None
    last = rule.to_port if rule.to_port and rule.to_port > rule.from_port else None
    return f"{rule.from_port}-{last}" if last else str(rule.from_port)


def _rule(rule) -> dict:
    row = {
        "direction": rule.direction or "ingress",
        "protocol": rule.protocol or "any",
    }
    if rule.ethertype and rule.ethertype != "IPv4":
        row["ethertype"] = rule.ethertype
    ports = _ports(rule)
    if ports:
        row["ports"] = ports
    if rule.remote_group_id:
        row["remoteRef"] = rule.remote_group.name
    elif rule.cidr:
        row["remote"] = rule.cidr
    return row


def _instances(environment) -> list[tuple[models.Component, openstack_models.Instance]]:
    """The OpenStack instances bound to the infosystem's components now, with
    their component, in component then instance name order."""
    instance_type = ContentType.objects.get_for_model(openstack_models.Instance)
    bindings = (
        models.Binding.objects.filter(
            component__environment=environment,
            unbound_at__isnull=True,
            resource__content_type=instance_type,
        )
        .select_related("component", "resource")
        .order_by("component__name", "resource__name")
    )
    # The filter leaves only bindings that have a resource.
    by_id = {cast("Resource", b.resource).object_id: b.component for b in bindings}
    instances = {
        instance.pk: instance
        for instance in openstack_models.Instance.objects.filter(
            pk__in=by_id
        ).prefetch_related(
            "volumes__type",
            "ports__network",
            "ports__subnet",
            "ports__security_groups__rules__remote_group",
            "ports__floating_ips",
            "security_groups__rules__remote_group",
        )
    }
    return [
        (by_id[object_id], instances[object_id])
        for object_id in by_id
        if object_id in instances
    ]


def _topology(instance) -> dict:
    groups, networks, interfaces = {}, {}, []
    for index, port in enumerate(
        sorted(instance.ports.all(), key=lambda p: p.backend_id or "")
    ):
        port_groups = list(port.security_groups.all()) or list(
            instance.security_groups.all()
        )
        for group in port_groups:
            groups[group.name] = group
        network = slug(port.network.name if port.network else "", "network")
        subnet = port.subnet
        if subnet is not None:
            networks.setdefault(
                network,
                {
                    "name": network,
                    "cidr": subnet.cidr,
                    **({"gateway": subnet.gateway_ip} if subnet.gateway_ip else {}),
                    **(
                        {"dns": list(subnet.dns_nameservers)}
                        if subnet.dns_nameservers
                        else {}
                    ),
                },
            )
        interface = {
            "name": "primary" if index == 0 else f"nic{index}",
            "network": network,
            # Informational: a MAC does not travel (§6.7, §6.8a).
            **({"macAddress": port.mac_address} if port.mac_address else {}),
            "addresses": [
                {"ip": fixed["ip_address"], "subnet": network}
                for fixed in (port.fixed_ips or [])
                if fixed.get("ip_address")
            ],
            "portSecurity": bool(port.port_security_enabled),
            "securityGroups": sorted(g.name for g in port_groups),
        }
        floating = [f.address for f in port.floating_ips.all() if f.address]
        if floating:
            interface["floatingIps"] = floating
        interfaces.append(interface)
    if not interfaces and instance.security_groups.exists():
        for group in instance.security_groups.all():
            groups[group.name] = group
    return {
        "interfaces": interfaces,
        "networks": [networks[name] for name in sorted(networks)],
        "securityGroups": [
            {
                "name": name,
                "rules": [
                    _rule(rule)
                    for rule in sorted(
                        groups[name].rules.all(), key=lambda r: r.backend_id or ""
                    )
                ],
            }
            for name in sorted(groups)
        ],
    }


def ordered_volumes(instance) -> list:
    """The instance's volumes in the order of the manifest's disks: the
    bootable one first, then by device. A DR service capturing the disks
    walks this same order, so disk N is the N-th volume here."""
    return sorted(
        instance.volumes.all(), key=lambda v: (not v.bootable, v.device or "", v.pk)
    )


def _disks(instance) -> list[dict]:
    disks, data = [], 0
    for volume in ordered_volumes(instance):
        if volume.bootable and not any(d["role"] == "system" for d in disks):
            name, role = "root", "system"
        else:
            name, role = f"data-{data}", "data"
            data += 1
        disks.append({"name": name, "role": role, "sizeGiB": _gib(volume.size)})
    if not disks:
        # An instance on an ephemeral root disk: the flavor's disk.
        disks.append({"name": "root", "role": "system", "sizeGiB": _gib(instance.disk)})
    return disks


def _source(instance) -> dict:
    settings = instance.service_settings
    region = (settings.options or {}).get("region") if settings else ""
    return {
        "platform": "openstack",
        "region": region or (settings.name if settings else ""),
        "serverId": instance.backend_id,
        # In the order of ``disks``: the n-th volume is the n-th disk, which
        # is how a DR service finds what to capture.
        "volumes": [
            {
                "id": volume.backend_id,
                "disk": disk["name"],
                **({"volumeType": volume.type.name} if volume.type else {}),
                "bootable": bool(volume.bootable),
            }
            for volume, disk in zip(ordered_volumes(instance), _disks(instance))
        ],
    }


def dependency_levels(edges, names):
    """Depth of each name in the depends-on DAG (0 = depends on nothing)."""
    depth, remaining = {}, set(names)
    while remaining:
        ready = {n for n in remaining if all(t in depth for t in edges[n])}
        if not ready:
            raise ManifestError(
                [
                    _(
                        "The confirmed depends-on dependencies form a cycle among "
                        "%(names)s; a restore could not order them."
                    )
                    % {"names": ", ".join(sorted(remaining))}
                ]
            )
        for name in ready:
            depth[name] = 1 + max((depth[t] for t in edges[name]), default=-1)
        remaining -= ready
    return depth


def _component_names(vms):
    """One DRIM component per instance, named after it and unique in the
    manifest: the names by instance, and by infosystem component."""
    names, taken = {}, set()
    by_component = defaultdict(list)
    for component, instance in vms:
        base = slug(instance.name, "vm")
        name, n = base, 2
        while name in taken:
            name, n = f"{base}-{n}"[:MAX_NAME], n + 1
        taken.add(name)
        names[instance.pk] = name
        by_component[component.pk].append(name)
    return names, by_component


def _machines_of_components(vms, by_component) -> dict[str, list[str]]:
    """The manifest components of each infosystem component, by its name.
    Only components with instances bound appear: a planned or reference
    component, or one binding volumes only, has nothing in the manifest."""
    return {
        component.name: by_component[component.pk]
        for component, _instance in vms
        if by_component.get(component.pk)
    }


# A check's target: an optional URL scheme, the host, then a port and path.
TARGET = re.compile(r"^(?P<scheme>[a-z][a-z0-9+.-]*://)?(?P<host>[^:/]*)(?P<rest>.*)$")


def expand_checks(checks: list, machines: dict[str, list[str]]) -> list:
    """The application checks with every reference to an infosystem
    component (``target``, ``from``, ``runOn``) written as one check per
    manifest component of it. People write checks against the infosystem's
    components ("web"), the manifest names its instances ("web", "web-2");
    a check naming both a source and a target component becomes their
    cross product. A component's name stands for all of its machines even
    when one of them carries the same name. ``dr-service``, names of a
    machine only and names of nothing are kept as they are: pre-flight
    reports the last."""

    def expand(name):
        if name == "dr-service" or name not in machines:
            return [name]
        return machines[name]

    result = []
    for check in checks:
        if not isinstance(check, dict):
            result.append(check)
            continue
        variants = [{}]
        target = check.get("target")
        if isinstance(target, str):
            # The pattern matches any single line.
            parts = cast("re.Match[str]", TARGET.match(target))
            scheme, host, rest = (
                parts["scheme"] or "",
                parts["host"],
                parts["rest"],
            )
            variants = [
                {**v, "target": f"{scheme}{machine}{rest}"}
                for v in variants
                for machine in expand(host)
            ]
        for key in ("from", "runOn"):
            value = check.get(key)
            if isinstance(value, str):
                variants = [
                    {**v, key: machine} for v in variants for machine in expand(value)
                ]
        for variant in variants:
            expanded = {**check, **variant}
            if expanded not in result:
                result.append(expanded)
    return result


def _expand_package_checks(manifest: dict, environment) -> None:
    """Expand, in place, the application checks of a manifest captured
    before checks naming infosystem components were expanded. The machines
    a component expands to are the package's own, matched by the server
    they were captured from, so a machine created since under a captured
    name is never taken for one. A name the package already holds as a
    machine is kept: the checks of a package captured after expansion
    name only its machines, and expanding them again would widen them."""
    spec = manifest.get("spec") or {}
    package_components = spec.get("components") or []
    package_names = {c.get("name") for c in package_components}
    levels = (spec.get("validation") or {}).get("levels") or []
    application = [level for level in levels if level.get("name") == "application"]
    if not application:
        return
    # In the package's order, by the server each machine was captured from.
    by_server = {
        server: component["name"]
        for component in package_components
        if (server := (component.get("source") or {}).get("serverId"))
        and component.get("name")
    }
    order = [c.get("name") for c in package_components]
    members = defaultdict(set)
    for component, instance in _instances(environment):
        captured = by_server.get(instance.backend_id) if instance.backend_id else None
        if captured and component.name not in package_names:
            members[component.name].add(captured)
    machines = {
        name: sorted(captured, key=order.index) for name, captured in members.items()
    }
    for level in application:
        level["checks"] = expand_checks(level.get("checks") or [], machines)


def _policy(environment):
    try:
        return environment.dr_policy
    except models.DRPolicy.DoesNotExist:
        return None


def build(environment: models.InfosystemEnvironment) -> dict:
    """The manifest of the infosystem as it is now."""
    policy = _policy(environment)
    vms = _instances(environment)
    if not vms:
        raise ManifestError(
            [_("The infosystem has no OpenStack instance bound to a component.")]
        )

    names, by_component = _component_names(vms)

    dependencies = models.Dependency.objects.filter(
        environment=environment, confirmed=True, dismissed=False
    ).select_related("from_component", "to_component")
    relationships, edges = [], defaultdict(set)
    flows = []  # (from vm, to vm, port) for permitted flows
    for dependency in dependencies:
        sources = by_component.get(dependency.from_component_id, [])
        targets = by_component.get(dependency.to_component_id, [])
        depends = dependency.type == enums.DependencyTypes.DEPENDS_ON
        for source in sources:
            for target in targets:
                row = {
                    "from": source,
                    "to": target,
                    "type": "depends-on" if depends else "connects-to",
                }
                if depends and dependency.port:
                    row["startupGate"] = {
                        "check": "tcp",
                        "from": "dr-service",
                        "target": f"{target}:{dependency.port}",
                        "timeoutSeconds": GATE_TIMEOUT_SECONDS,
                    }
                if depends:
                    edges[source].add(target)
                if dependency.port:
                    flows.append((source, target, dependency.port))
                relationships.append(row)
    all_names = [names[instance.pk] for _component, instance in vms]
    for name in all_names:
        edges.setdefault(name, set())
    depth = dependency_levels(edges, all_names)

    address_mode = policy.address_mode if policy else enums.DRAddressModes.STATIC_REMAP
    addresses = {"mode": address_mode}
    if address_mode != enums.DRAddressModes.DHCP:
        addresses["fallback"] = enums.DRAddressModes.DHCP
    consistency = policy.consistency if policy else enums.DRConsistency.CRASH

    components = []
    for component, instance in vms:
        name = names[instance.pk]
        topology = _topology(instance)
        components.append(
            {
                "name": name,
                "type": "vm",
                "role": MANIFEST_ROLES.get(component.role, "other"),
                "targetRef": "vm",
                "requirements": {
                    "cpu": instance.cores or 1,
                    "memoryGiB": _gib(instance.ram),
                    "architecture": "x86_64",
                },
                "consistency": {"requested": consistency},
                "disks": _disks(instance),
                "networks": [
                    {"name": network["name"], "addresses": dict(addresses)}
                    for network in topology["networks"]
                ],
                "topology": topology,
                "source": _source(instance),
                "restore": {
                    "method": "volume-import",
                    "bootOrder": (depth[name] + 1) * 10,
                },
            }
        )

    connectivity = []
    for source, target, port in flows:
        connectivity.append(
            {
                "type": "tcp",
                "from": source,
                "target": f"{target}:{port}",
                "expect": "reachable",
            }
        )
    allowed = {(source, target, port) for source, target, port in flows}
    for target, port in sorted({(t, p) for _source, t, p in flows}):
        for other in all_names:
            if other == target or (other, target, port) in allowed:
                continue
            connectivity.append(
                {
                    "type": "tcp",
                    "from": other,
                    "target": f"{target}:{port}",
                    "expect": "blocked",
                }
            )
    levels = [
        {
            "name": "package",
            "checks": [{"type": "checksum"}, {"type": "manifest-schema"}],
        },
        {
            "name": "infrastructure",
            "checks": [{"type": "vm-running", "target": n} for n in all_names],
        },
    ]
    if connectivity:
        levels.append({"name": "connectivity", "checks": connectivity})
    if policy and policy.application_checks:
        levels.append(
            {
                "name": "application",
                "checks": expand_checks(
                    policy.application_checks,
                    _machines_of_components(vms, by_component),
                ),
            }
        )

    metadata = {
        "name": slug(environment.name, "infosystem"),
        "id": str(environment.uuid),
        "owner": f"org:{environment.customer.uuid.hex}"
        + (f"/project:{environment.project.uuid.hex}" if environment.project else ""),
    }
    labels = {}
    if policy:
        # The objectives in their normalized form: "4h", "30m".
        for key in ("rpo", "rto"):
            seconds = getattr(policy, f"{key}_seconds")
            if seconds:
                labels[key] = durations.normalize(seconds)
    if labels:
        metadata["labels"] = labels

    spec = {
        "components": components,
        "relationships": relationships,
        "validation": {
            "levels": levels,
            "policy": {"failFast": False, "report": "summary"},
        },
        "launchModes": {
            "validation": {
                "network": {"isolation": "strict", "addressing": "ephemeral"},
                "ttlSeconds": VALIDATION_TTL_SECONDS,
            },
            "recovery": {
                "network": {"isolation": "none", "addressing": "from-profile"},
                "scale": "as-declared",
                "dnsCutover": {"manual": True},
            },
        },
    }
    if policy:
        if policy.secrets_required:
            spec["secretsRequired"] = policy.secrets_required
        profiles = [profile_entry(p) for p in policy.profiles.all()]
        if profiles:
            spec["profiles"] = profiles
        backup = {}
        if policy.schedule:
            backup["schedule"] = policy.schedule
        if policy.retention:
            backup["retention"] = policy.retention
        if policy.validate_every_seconds:
            backup["validateEvery"] = durations.normalize(policy.validate_every_seconds)
        store = policy.store
        if store and store.encryption != enums.DREncryption.NONE:
            backup["encryption"] = {"mode": store.encryption}
        if store and store.object_lock_days:
            backup["immutability"] = {"objectLockDays": store.object_lock_days}
        backup["chain"] = {"mode": "full"}
        spec["backupPolicy"] = backup

    # The runbook and the gates the operations stop at, from the policy's
    # enabled gates.
    return gates.apply(
        {
            "apiVersion": enums.DRIM_API_VERSION,
            "kind": "Infosystem",
            "metadata": metadata,
            "spec": spec,
        },
        gates.of_policy(policy),
    )


def for_operation(
    package: models.DRPackage,
    policy: models.DRPolicy,
    operation: str,
    operation_gates=None,
) -> dict:
    """The manifest a recovery or a validation carries: the package's own,
    as it was captured, with the gates of the operation as the policy has
    them now (or ``operation_gates``), and for a recovery the policy's
    target profiles. Gates and profiles say how to restore, not what was
    captured; an operation names only its own gates."""
    result = copy.deepcopy(package.manifest or {})
    _expand_package_checks(result, package.environment)
    if operation == enums.DROperations.RECOVER:
        profiles = [profile_entry(p) for p in policy.profiles.all()]
        if profiles:
            result.setdefault("spec", {})["profiles"] = profiles
    if operation_gates is None:
        operation_gates = gates.of_policy(policy, operation)
    return gates.apply(result, operation_gates)


def for_recovery(
    package: models.DRPackage, policy: models.DRPolicy, recovery_gates=None
) -> dict:
    """The manifest a recovery carries (see ``for_operation``)."""
    return for_operation(package, policy, enums.DROperations.RECOVER, recovery_gates)


def profile_entry(profile: models.DRProfile) -> dict:
    platform = dict(profile.platform or {})
    if not platform:
        platform = {"vm": {"provider": "openstack"}}
    entry = {"name": slug(profile.name, "profile"), "platform": platform}
    if profile.networks:
        entry["networks"] = profile.networks
    if profile.externals:
        entry["externals"] = profile.externals
    return entry
