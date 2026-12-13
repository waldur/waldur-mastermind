"""Seed openstack-emulators with a preset's OpenStack clouds.

A preset's ``openstack_service_settings`` row may name the emulator its cloud
belongs on (``"emulator": "alpha"``). A deployment maps those names to running
emulators in ``WALDUR_CORE["DEMO_PRESETS_OPENSTACK_EMULATORS"]``::

    {"alpha": {"keystone_url": "http://openstack-alpha:5000/v3",
               "status_url": "http://openstack-alpha:10000",
               "username": "admin", "password": "...", "domain": "Default",
               "project": "admin"}}

A cleanup load then, before anything is deleted, turns each cloud into an
emulator preset that keeps every backend ID and loads it into a freshly reset
emulator (``seed``); imports the preset with each cloud's connection pointing
at its emulator (``point_at_emulators``); and queues pulls once the import is
in (``queue_pulls``). Every mapped emulator is reset, also one the preset puts
no cloud on, so no tenant outlives the database that knew it.
"""

import ipaddress
import math
from collections import defaultdict

import requests
from django.conf import settings

from waldur_core.core.enums import CoreStates
from waldur_core.structure import executors as structure_executors
from waldur_core.structure.models import ServiceSettings
from waldur_openstack import executors as openstack_executors
from waldur_openstack.models import Tenant

TIMEOUT = 60

# Waldur's tenant quota names -> the emulator's (Nova, Cinder, Neutron) ones.
QUOTA_NAMES = {
    "vcpu": "cores",
    "ram": "ram",
    "instances": "instances",
    "volumes": "volumes",
    "snapshots": "snapshots",
    "security_group_count": "security_group",
    "security_group_rule_count": "security_group_rule",
    "network_count": "network",
    "subnet_count": "subnet",
    "port_count": "port",
    "floating_ip_count": "floatingip",
}


class EmulatorError(Exception):
    """An emulator could not be seeded, or a preset names one that isn't mapped."""


def configured() -> dict:
    """The deployment's emulators, by name."""
    return settings.WALDUR_CORE.get("DEMO_PRESETS_OPENSTACK_EMULATORS") or {}


def _gib(megabytes: int) -> int:
    return max(1, math.ceil((megabytes or 0) / 1024))


def clouds(data: dict) -> dict[str, list[dict]]:
    """The preset's service settings rows that name an emulator, by emulator."""
    found = defaultdict(list)
    for row in data.get("openstack_service_settings") or []:
        if row.get("emulator"):
            found[row["emulator"]].append(row)
    return dict(found)


def check_mapping(data: dict, emulators: dict) -> None:
    """Refuse a preset whose clouds name an emulator the deployment lacks."""
    missing = sorted(set(clouds(data)) - set(emulators))
    if missing:
        raise EmulatorError(
            f"The preset puts clouds on {', '.join(missing)}, which this deployment "
            "does not map to an emulator"
        )


def _external_subnet(addresses: list[str]) -> str:
    """A /24 holding the floating IPs given on an external network."""
    for address in addresses:
        network = ipaddress.ip_network(f"{address}/24", strict=False)
        if all(ipaddress.ip_address(a) in network for a in addresses):
            return str(network)
    return "203.0.113.0/24"


def emulator_preset(data: dict, settings_rows: list[dict], name: str) -> dict:
    """The emulator preset for the clouds of ``settings_rows``, keeping every
    backend ID: Keystone projects with their tenant users and quotas, images,
    flavors and volume types, networks with subnets, the external networks the
    tenants name, security groups with rules, ports with their fixed IPs,
    servers on their ports and booting from their system volume, data volumes
    on their devices, and floating IPs on their ports."""
    settings_uuids = {row["uuid"] for row in settings_rows}
    tenants = {
        t["uuid"]: t
        for t in data.get("openstack_tenants") or []
        if t.get("service_settings_uuid") in settings_uuids
    }

    def own(key):
        return [row for row in data.get(key) or [] if row.get("tenant_uuid") in tenants]

    networks = {n["uuid"]: n for n in own("openstack_networks")}
    subnets = own("openstack_subnets")
    groups = {g["uuid"]: g for g in own("openstack_security_groups")}
    ports = {p["uuid"]: p for p in own("openstack_ports")}
    instances = {i["uuid"]: i for i in own("openstack_instances")}
    volumes = own("openstack_volumes")
    floating_ips = own("openstack_floating_ips")
    images = {
        i["name"]: i
        for i in data.get("openstack_images") or []
        if i.get("settings_uuid") in settings_uuids
    }

    def cloud_wide(key):
        """A cloud-wide kind's rows of these clouds, once per backend ID: clouds
        sharing an emulator share its flavors, images and volume types."""
        found = {}
        for row in data.get(key) or []:
            if row.get("settings_uuid") in settings_uuids:
                found.setdefault(row["backend_id"], row)
        return list(found.values())

    def project(row):
        return tenants[row["tenant_uuid"]]["backend_id"]

    projects = []
    for tenant in tenants.values():
        quotas = {
            QUOTA_NAMES[q["name"]]: q["limit"]
            for q in tenant.get("quotas") or []
            if q["name"] in QUOTA_NAMES and q.get("limit") is not None
        }
        storage = [q for q in tenant.get("quotas") or [] if q["name"] == "storage"]
        if storage and storage[0].get("limit") not in (None, -1):
            quotas["gigabytes"] = _gib(storage[0]["limit"])
        users = []
        if tenant.get("user_username"):
            users.append(
                {
                    "name": tenant["user_username"],
                    "password": tenant.get("user_password") or "",
                    "roles": ["admin"],
                }
            )
        projects.append(
            {
                "name": tenant["name"],
                "id": tenant["backend_id"],
                "description": tenant.get("description", ""),
                "users": users,
                "quotas": quotas,
            }
        )

    external = defaultdict(list)
    for tenant in tenants.values():
        if tenant.get("external_network_id"):
            external.setdefault(tenant["external_network_id"], [])
    for fip in floating_ips:
        external[fip["backend_network_id"]].append(fip["address"])
    network_rows = [
        {
            "name": f"external-{network_id}",
            "id": network_id,
            "external": True,
            "shared": True,
            "subnets": [
                {
                    "name": f"external-{network_id}-subnet",
                    "cidr": _external_subnet(addresses),
                    "enable_dhcp": False,
                }
            ],
        }
        for network_id, addresses in external.items()
    ]
    for network in networks.values():
        network_rows.append(
            {
                "name": network["name"],
                "id": network["backend_id"],
                "project": project(network),
                "description": network.get("description", ""),
                "mtu": network.get("mtu") or 1500,
                "provider_network_type": network.get("type") or None,
                "provider_segmentation_id": network.get("segmentation_id"),
                "subnets": [
                    {
                        "name": s["name"],
                        "id": s["backend_id"],
                        "cidr": s["cidr"],
                        "gateway": s.get("gateway_ip"),
                        "ip_version": s.get("ip_version", 4),
                        "enable_dhcp": s.get("enable_dhcp", True),
                        "allocation_pools": s.get("allocation_pools") or [],
                        "dns_nameservers": s.get("dns_nameservers") or [],
                        "host_routes": s.get("host_routes") or [],
                    }
                    for s in subnets
                    if s.get("network_uuid") == network["uuid"]
                ],
            }
        )

    group_rows = []
    for group in groups.values():
        rules = []
        for rule in group.get("rules") or []:
            remote = groups.get(rule.get("remote_group_uuid") or "")
            rules.append(
                {
                    "id": rule.get("backend_id") or None,
                    "direction": rule.get("direction", "ingress"),
                    "ethertype": rule.get("ethertype", "IPv4"),
                    "protocol": rule.get("protocol") or None,
                    "port_range_min": rule.get("from_port"),
                    "port_range_max": rule.get("to_port"),
                    "remote_ip_prefix": rule.get("cidr") or None,
                    "remote_group": remote["backend_id"] if remote else None,
                    "description": rule.get("description", ""),
                }
            )
        group_rows.append(
            {
                "name": group["name"],
                "id": group["backend_id"],
                "project": project(group),
                "description": group.get("description", ""),
                "rules": rules,
            }
        )

    port_rows = [
        {
            "name": p["name"] or p["backend_id"],
            "id": p["backend_id"],
            "network": networks[p["network_uuid"]]["backend_id"],
            "project": project(p),
            "mac_address": p.get("mac_address") or None,
            "fixed_ips": [
                {"subnet": ip["subnet_id"], "ip_address": ip["ip_address"]}
                for ip in p.get("fixed_ips") or []
            ],
            "security_groups": [
                groups[u]["backend_id"]
                for u in p.get("security_group_uuids") or []
                if u in groups
            ],
            "allowed_address_pairs": p.get("allowed_address_pairs") or [],
        }
        for p in ports.values()
    ]

    volume_rows, server_rows = [], []
    for volume in volumes:
        row = {
            "name": volume["name"],
            "id": volume["backend_id"],
            "project": project(volume),
            "size": _gib(volume.get("size")),
            "description": volume.get("description", ""),
        }
        if volume.get("type"):
            row["volume_type"] = volume["type"]
        if volume.get("image_name") in images:
            row["image"] = images[volume["image_name"]]["backend_id"]
        instance = instances.get(volume.get("instance_uuid") or "")
        if instance and not volume.get("bootable"):
            row["attach_to"] = instance["backend_id"]
            row["device"] = volume.get("device") or "/dev/vdb"
        volume_rows.append(row)
    for instance in instances.values():
        boot = [
            v
            for v in volumes
            if v.get("instance_uuid") == instance["uuid"] and v.get("bootable")
        ]
        flavor = next(
            (
                f["backend_id"]
                for f in data.get("openstack_flavors") or []
                if f.get("settings_uuid") in settings_uuids
                and f["name"] == instance.get("flavor_name")
            ),
            instance.get("flavor_name"),
        )
        row = {
            "name": instance["name"],
            "id": instance["backend_id"],
            "project": project(instance),
            "flavor": flavor,
            "ports": [
                p["backend_id"]
                for p in ports.values()
                if p.get("instance_uuid") == instance["uuid"]
            ],
        }
        if boot:
            row["boot_volume"] = boot[0]["backend_id"]
        elif instance.get("image_name") in images:
            row["image"] = images[instance["image_name"]]["backend_id"]
        server_rows.append(row)

    fip_rows = [
        {
            "id": f["backend_id"],
            "project": project(f),
            "floating_network": f["backend_network_id"],
            "address": f["address"],
            "port": ports[f["port_uuid"]]["backend_id"]
            if f.get("port_uuid") in ports
            else None,
        }
        for f in floating_ips
    ]

    return {
        "name": name,
        "description": "Mirrored from a Waldur demo preset",
        "keystone": {"projects": projects},
        "glance": {
            "images": [
                {
                    "name": i["name"],
                    "id": i["backend_id"],
                    "min_disk": _gib(i.get("min_disk")) if i.get("min_disk") else 0,
                    "min_ram": i.get("min_ram") or 0,
                }
                for i in cloud_wide("openstack_images")
            ]
        },
        "neutron": {
            "networks": network_rows,
            "security_groups": group_rows,
            "ports": port_rows,
            "floating_ips": fip_rows,
        },
        "nova": {
            "flavors": [
                {
                    "name": f["name"],
                    "id": f["backend_id"],
                    "vcpus": f["cores"],
                    "ram": f["ram"],
                    "disk": _gib(f["disk"]) if f.get("disk") else 0,
                }
                for f in cloud_wide("openstack_flavors")
            ],
            "servers": server_rows,
        },
        "cinder": {
            "volume_types": [
                {
                    "name": t["name"],
                    "id": t["backend_id"],
                    "description": t.get("description", ""),
                }
                for t in cloud_wide("openstack_volume_types")
            ],
            "volumes": volume_rows,
        },
    }


def _token(name: str, emulator: dict) -> str:
    body = {
        "auth": {
            "identity": {
                "methods": ["password"],
                "password": {
                    "user": {
                        "name": emulator.get("username", "admin"),
                        "domain": {"name": emulator.get("domain", "Default")},
                        "password": emulator.get("password", ""),
                    }
                },
            },
            "scope": {
                "project": {
                    "name": emulator.get("project", "admin"),
                    "domain": {"name": emulator.get("domain", "Default")},
                }
            },
        }
    }
    url = emulator["keystone_url"].rstrip("/") + "/auth/tokens"
    try:
        response = requests.post(url, json=body, timeout=TIMEOUT)
    except requests.RequestException as e:
        raise EmulatorError(f"Emulator {name} cannot be reached at {url}: {e}") from e
    token = response.headers.get("X-Subject-Token")
    # Keystone answers 201; openstack-emulator 0.7.0 answers 200.
    if response.status_code not in (200, 201) or not token:
        raise EmulatorError(
            f"Emulator {name} refused the admin credentials ({response.status_code})"
        )
    return token


def seed(data: dict, emulators: dict, preset_name: str, output) -> None:
    """Reset every mapped emulator and load into each the clouds that name it.

    Names mapped to the same emulator (one ``status_url``, as on a local dev
    stack) share one reset and one load, so the second name's reset can't wipe
    the first's cloud. Raises EmulatorError, naming the emulator, when one
    can't be reached or rejects a row; emulators seeded before it keep what
    they got.
    """
    check_mapping(data, emulators)
    by_emulator = clouds(data)
    names_by_url: dict[str, list[str]] = defaultdict(list)
    for name, emulator in emulators.items():
        names_by_url[emulator["status_url"].rstrip("/")].append(name)
    for status_url, names in names_by_url.items():
        label = "/".join(names)
        emulator = emulators[names[0]]
        rows = [row for name in names for row in by_emulator.get(name, [])]
        preset = emulator_preset(data, rows, f"{preset_name}-{'-'.join(names)}")
        token = _token(label, emulator)
        url = status_url + "/api/resource-presets/load/inline"
        try:
            response = requests.post(
                url,
                json={"config": preset, "reset": True},
                headers={"X-Auth-Token": token},
                timeout=TIMEOUT,
            )
        except requests.RequestException as e:
            raise EmulatorError(
                f"Emulator {label} cannot be reached at {url}: {e}"
            ) from e
        if response.status_code != 200:
            try:
                detail = response.json().get("error", {}).get("message", response.text)
            except ValueError:
                detail = response.text
            raise EmulatorError(f"Emulator {label} could not load the preset: {detail}")
        tenants = len(preset["keystone"]["projects"])
        output.write(f"Emulator {label} reset and loaded with {tenants} tenant(s)\n")


def point_at_emulators(data: dict, emulators: dict) -> dict:
    """The preset with each mapped cloud's connection pointing at its emulator."""
    if not clouds(data):
        return data
    rows = []
    for row in data.get("openstack_service_settings") or []:
        emulator = emulators.get(row.get("emulator") or "")
        if emulator:
            row = {
                **row,
                "backend_url": emulator["keystone_url"],
                "username": emulator.get("username", "admin"),
                "password": emulator.get("password", ""),
                "domain": emulator.get("domain", "Default"),
                "options": {
                    **(row.get("options") or {}),
                    "tenant_name": emulator.get("project", "admin"),
                },
            }
        rows.append(row)
    return {**data, "openstack_service_settings": rows}


def queue_pulls(data: dict, output) -> None:
    """Pull each mirrored cloud's properties (flavors, images, networks) and
    its tenants, so the order form and the records match the emulator now
    rather than at the next periodic pull."""
    uuids = [row["uuid"] for rows in clouds(data).values() for row in rows]
    for service_settings in ServiceSettings.objects.filter(uuid__in=uuids):
        # The import keeps the state the cloud was exported in, often UPDATING,
        # and a pull can only be scheduled from OK or ERRED. Nothing is pulling
        # a cloud the cleanup load has just created.
        if service_settings.state not in (CoreStates.OK, CoreStates.ERRED):
            service_settings.set_ok()
            service_settings.save(update_fields=["state"])
        structure_executors.ServiceSettingsPullExecutor.execute(service_settings)
    tenants = Tenant.objects.filter(
        service_settings__uuid__in=uuids, state=CoreStates.OK
    )
    for tenant in tenants:
        openstack_executors.TenantPullExecutor.execute(tenant)
    if uuids:
        output.write(
            f"Queued pulls of {len(uuids)} cloud(s) and {tenants.count()} tenant(s)\n"
        )
