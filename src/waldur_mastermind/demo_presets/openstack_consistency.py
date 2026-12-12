"""Whether a preset's OpenStack sections describe a cloud that could exist.

A preset's tenants, networks, ports, servers and volumes are rows that point at
each other and carry the IDs a cloud would give them. Loaded into an
openstack-emulator (see ``openstack_emulators``) they must form a cloud the
emulator, or a real OpenStack, accepts, and Waldur's records must agree with
it, or a pull treats the disagreeing objects as gone. Nothing else checks that,
so a hand edit to a preset can break it silently; ``problems`` lists every
rule a preset breaks, naming the row.
"""

import ipaddress
from collections import Counter, defaultdict

OPENSTACK_KEYS = (
    "openstack_tenants",
    "openstack_networks",
    "openstack_subnets",
    "openstack_security_groups",
    "openstack_instances",
    "openstack_volumes",
    "openstack_ports",
    "openstack_floating_ips",
    "openstack_flavors",
    "openstack_images",
    "openstack_volume_types",
)


def _by_uuid(data, key):
    return {row["uuid"]: row for row in data.get(key) or [] if row.get("uuid")}


def problems(data: dict) -> list[str]:
    """Every rule the preset's OpenStack sections break, one line per row."""
    found: list[str] = []
    add = found.append

    tenants = _by_uuid(data, "openstack_tenants")
    networks = _by_uuid(data, "openstack_networks")
    subnets = _by_uuid(data, "openstack_subnets")
    groups = _by_uuid(data, "openstack_security_groups")
    instances = _by_uuid(data, "openstack_instances")
    volumes = _by_uuid(data, "openstack_volumes")
    ports = _by_uuid(data, "openstack_ports")
    floating_ips = _by_uuid(data, "openstack_floating_ips")
    settings = _by_uuid(data, "openstack_service_settings")
    flavors = defaultdict(dict)
    for row in data.get("openstack_flavors") or []:
        flavors[row.get("settings_uuid")][row["name"]] = row
    images = defaultdict(dict)
    for row in data.get("openstack_images") or []:
        images[row.get("settings_uuid")][row["name"]] = row

    # Backend IDs: present, and unique within their kind -- per cloud for the
    # cloud-wide kinds (two clouds of one make share flavor IDs), across the
    # preset for the rest, so the clouds can also share one emulator.
    per_cloud = {"openstack_flavors", "openstack_images", "openstack_volume_types"}
    for key in OPENSTACK_KEYS:
        rows = data.get(key) or []
        for row in rows:
            if not row.get("backend_id"):
                add(f"{key} {row.get('name') or row.get('uuid')}: no backend_id")
        scope = (
            (lambda r: r.get("settings_uuid")) if key in per_cloud else (lambda r: None)
        )
        counts = Counter(
            (scope(r), r.get("backend_id")) for r in rows if r.get("backend_id")
        )
        for (_, backend_id), count in counts.items():
            if count > 1:
                add(f"{key}: backend_id {backend_id} is used {count} times")

    def refer(rows, kind, field, target, target_name):
        for row in rows.values():
            value = row.get(field)
            if value and value not in target:
                add(f"{kind} {row['name']}: {field} {value} is no {target_name}")

    for kind, rows in (
        ("network", networks),
        ("subnet", subnets),
        ("security group", groups),
        ("instance", instances),
        ("volume", volumes),
        ("port", ports),
        ("floating IP", floating_ips),
    ):
        refer(rows, kind, "tenant_uuid", tenants, "tenant")
    refer(tenants, "tenant", "service_settings_uuid", settings, "service settings")
    refer(subnets, "subnet", "network_uuid", networks, "network")
    refer(ports, "port", "network_uuid", networks, "network")
    refer(ports, "port", "subnet_uuid", subnets, "subnet")
    refer(ports, "port", "instance_uuid", instances, "instance")
    refer(volumes, "volume", "instance_uuid", instances, "instance")
    refer(floating_ips, "floating IP", "port_uuid", ports, "port")

    # Everything a row points at lives in its own tenant.
    for kind, rows in (
        ("port", ports),
        ("volume", volumes),
        ("floating IP", floating_ips),
    ):
        for row in rows.values():
            for field, target in (
                ("instance_uuid", instances),
                ("network_uuid", networks),
                ("subnet_uuid", subnets),
                ("port_uuid", ports),
            ):
                other = target.get(row.get(field))
                if other and other.get("tenant_uuid") != row.get("tenant_uuid"):
                    add(f"{kind} {row['name']}: {field} is in another tenant")
    for kind, rows in (("instance", instances), ("port", ports)):
        for row in rows.values():
            for group_uuid in row.get("security_group_uuids") or []:
                group = groups.get(group_uuid)
                if group is None:
                    add(f"{kind} {row['name']}: security group {group_uuid} is missing")
                elif group.get("tenant_uuid") != row.get("tenant_uuid"):
                    add(
                        f"{kind} {row['name']}: security group {group['name']} is in another tenant"
                    )

    subnet_by_backend = {
        row["backend_id"]: row for row in subnets.values() if row.get("backend_id")
    }
    network_by_backend = {
        row["backend_id"]: row for row in networks.values() if row.get("backend_id")
    }

    for tenant in tenants.values():
        internal = tenant.get("internal_network_id")
        if internal and internal not in network_by_backend:
            add(
                f"tenant {tenant['name']}: internal_network_id {internal} is no network"
            )
        if not tenant.get("user_username") or not tenant.get("user_password"):
            add(f"tenant {tenant['name']}: no tenant user credentials")
    external = {t.get("external_network_id") for t in tenants.values()}
    for fip in floating_ips.values():
        if fip.get("backend_network_id") not in external:
            add(
                f"floating IP {fip['name']}: network {fip.get('backend_network_id')} "
                "is no tenant's external network"
            )
        try:
            ipaddress.ip_address(fip.get("address", ""))
        except ValueError:
            add(
                f"floating IP {fip['name']}: address {fip.get('address')!r} is not an IP"
            )

    # Ports: fixed IPs inside their subnet, unique, and the instance's own.
    taken = defaultdict(set)
    for port in ports.values():
        for fixed in port.get("fixed_ips") or []:
            subnet = subnet_by_backend.get(fixed.get("subnet_id"))
            if subnet is None:
                add(
                    f"port {port['name']}: fixed IP subnet {fixed.get('subnet_id')} is no subnet"
                )
                continue
            address = ipaddress.ip_address(fixed["ip_address"])
            if address not in ipaddress.ip_network(subnet["cidr"]):
                add(f"port {port['name']}: {address} is outside {subnet['cidr']}")
            if fixed["ip_address"] in taken[subnet["backend_id"]]:
                add(f"port {port['name']}: {address} is taken by another port")
            taken[subnet["backend_id"]].add(fixed["ip_address"])
            own = subnets.get(port.get("subnet_uuid"))
            if own and own.get("backend_id") != subnet["backend_id"]:
                add(
                    f"port {port['name']}: subnet_uuid and its fixed IP's subnet differ"
                )
        instance = instances.get(port.get("instance_uuid"))
        if instance and port.get("device_id") != instance.get("backend_id"):
            add(
                f"port {port['name']}: device_id {port.get('device_id')} is not its instance's "
                f"backend_id {instance.get('backend_id')}"
            )

    for instance in instances.values():
        tenant = tenants.get(instance.get("tenant_uuid")) or {}
        settings_uuid = tenant.get("service_settings_uuid")
        flavor = flavors[settings_uuid].get(instance.get("flavor_name"))
        if flavor is None:
            add(
                f"instance {instance['name']}: flavor {instance.get('flavor_name')} is not offered"
            )
        elif (flavor["cores"], flavor["ram"]) != (
            instance.get("cores"),
            instance.get("ram"),
        ):
            add(
                f"instance {instance['name']}: {instance.get('cores')} cores and "
                f"{instance.get('ram')} MB, but flavor {flavor['name']} has "
                f"{flavor['cores']} and {flavor['ram']}"
            )
        if (
            instance.get("image_name")
            and instance["image_name"] not in images[settings_uuid]
        ):
            add(
                f"instance {instance['name']}: image {instance['image_name']} is not offered"
            )
        if not any(p.get("instance_uuid") == instance["uuid"] for p in ports.values()):
            add(f"instance {instance['name']}: no port")
        attached = [
            v for v in volumes.values() if v.get("instance_uuid") == instance["uuid"]
        ]
        if not any(v.get("bootable") for v in attached):
            add(f"instance {instance['name']}: no bootable system volume")
        for device, count in Counter(v.get("device") for v in attached).items():
            if count > 1:
                add(
                    f"instance {instance['name']}: device {device} is used {count} times"
                )
        for volume in attached:
            if volume.get("runtime_state") not in (None, "", "in-use"):
                add(
                    f"volume {volume['name']}: attached but {volume.get('runtime_state')}"
                )

    for volume in volumes.values():
        if not volume.get("instance_uuid") and volume.get("runtime_state") == "in-use":
            add(f"volume {volume['name']}: in-use but attached to nothing")
        tenant = tenants.get(volume.get("tenant_uuid")) or {}
        name = volume.get("image_name")
        if name and name not in images[tenant.get("service_settings_uuid")]:
            add(f"volume {volume['name']}: image {name} is not offered")

    # Quota usage is what the tenant holds, within its limit.
    for tenant in tenants.values():
        quotas = {q["name"]: q for q in tenant.get("quotas") or []}
        uuid = tenant["uuid"]
        own_instances = [i for i in instances.values() if i.get("tenant_uuid") == uuid]
        own_volumes = [v for v in volumes.values() if v.get("tenant_uuid") == uuid]
        own_groups = [g for g in groups.values() if g.get("tenant_uuid") == uuid]
        held = {
            "vcpu": sum(i.get("cores", 0) for i in own_instances),
            "ram": sum(i.get("ram", 0) for i in own_instances),
            "instances": len(own_instances),
            "volumes": len(own_volumes),
            "storage": sum(v.get("size", 0) for v in own_volumes),
            "security_group_count": len(own_groups),
            "security_group_rule_count": sum(
                len(g.get("rules") or []) for g in own_groups
            ),
            "network_count": sum(
                1 for n in networks.values() if n.get("tenant_uuid") == uuid
            ),
            "subnet_count": sum(
                1 for s in subnets.values() if s.get("tenant_uuid") == uuid
            ),
            "port_count": sum(
                1 for p in ports.values() if p.get("tenant_uuid") == uuid
            ),
            "floating_ip_count": sum(
                1 for f in floating_ips.values() if f.get("tenant_uuid") == uuid
            ),
        }
        for name, value in held.items():
            quota = quotas.get(name)
            if quota is None:
                continue
            if quota.get("usage") != value:
                add(
                    f"tenant {tenant['name']}: quota {name} usage {quota.get('usage')}, holds {value}"
                )
            limit = quota.get("limit")
            if limit not in (None, -1) and value > limit:
                add(
                    f"tenant {tenant['name']}: {name} {value} is over its limit {limit}"
                )

    # Marketplace resources point at the OpenStack object they stand for.
    scopes = {
        "openstack.tenant": tenants,
        "openstack.instance": instances,
        "openstack.volume": volumes,
    }
    scoped = set()
    for resource in data.get("resources") or []:
        target = scopes.get(resource.get("scope_type"))
        if target is None:
            continue
        scoped.add(resource.get("scope_uuid"))
        row = target.get(resource.get("scope_uuid"))
        if row is None:
            add(
                f"resource {resource['name']}: scope {resource.get('scope_uuid')} is missing"
            )
        elif resource.get("backend_id") and resource["backend_id"] != row.get(
            "backend_id"
        ):
            add(
                f"resource {resource['name']}: backend_id {resource['backend_id']} is not "
                f"its scope's {row.get('backend_id')}"
            )
    for kind, rows in (
        ("tenant", tenants),
        ("instance", instances),
        ("volume", volumes),
    ):
        for uuid, row in rows.items():
            if uuid not in scoped:
                add(f"{kind} {row['name']}: no marketplace resource")

    return found
