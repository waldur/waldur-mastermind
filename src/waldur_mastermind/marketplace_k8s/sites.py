"""Kubernetes clusters on OpenStack sites the provider fixed.

A k8s_cluster_config option with infrastructure_mode "provider_fixed" lists,
in fixed_openstack_offerings, the OpenStack tenant offerings a cluster is
deployed to, per topology: one for "1-datacenter", three for "3-datacenter".
The provider's automation provisions the tenants; the customer does not pick
them, and may only use flavors that every site has with the same vCPUs and
RAM. Node groups are defined once and repeated on every site, each with that
site's own flavor.

The flavors of a site and the networks of a VPC are read from the OpenStack
models, as typed values (SiteFlavor, VpcNetwork).
"""

import copy
import dataclasses
import uuid

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core.utils import is_uuid_like
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
)
from waldur_mastermind.marketplace_k8s.constants import (
    K8S_CLUSTER_CONFIG_FIELD_TYPE,
    K8S_TOPOLOGY_DATACENTER_COUNTS,
)
from waldur_mastermind.marketplace_k8s.enums import (
    K8sInfrastructureModes,
    K8sNodeConfigurationModes,
    K8sTopologyModes,
)
from waldur_openstack import models as openstack_models


@dataclasses.dataclass(frozen=True)
class SiteFlavor:
    uuid: str  # hex
    name: str
    cores: int
    ram: int  # MiB
    disk: int  # MiB


@dataclasses.dataclass(frozen=True)
class VpcSubnet:
    uuid: str  # hex
    name: str
    cidr: str


@dataclasses.dataclass(frozen=True)
class VpcNetwork:
    uuid: str  # hex
    name: str
    subnets: tuple[VpcSubnet, ...]


def _site_flavor_list(service_settings) -> list[SiteFlavor]:
    """The flavors of the cloud a site offering is the scope of."""
    return [
        SiteFlavor(
            uuid=flavor.uuid.hex,
            name=flavor.name,
            cores=flavor.cores,
            ram=flavor.ram,
            disk=flavor.disk,
        )
        for flavor in openstack_models.Flavor.objects.filter(settings=service_settings)
    ]


def _vpc_networks(vpc_scope) -> list[VpcNetwork]:
    """The internal networks of a VPC, by the scope of its resource; none for
    a scope that is not a tenant."""
    if not isinstance(vpc_scope, openstack_models.Tenant):
        return []
    networks = openstack_models.Network.objects.filter(
        tenant=vpc_scope, is_external=False
    ).prefetch_related("subnets")
    return [
        VpcNetwork(
            uuid=network.uuid.hex,
            name=network.name,
            subnets=tuple(
                VpcSubnet(uuid=subnet.uuid.hex, name=subnet.name, cidr=subnet.cidr)
                for subnet in network.subnets.all()
            ),
        )
        for network in networks
    ]


FIXED_SITES_KEY = "fixed_openstack_offerings"
# A site must be a tenant offering the provider's organisation could order
# itself, and one that still takes orders: the provider's own, or one shared
# with it. Its name and flavors are shown to everyone who sees the cluster
# offering, so another organisation's private offering, or one its owner took
# down, must not be.
SITE_STATES = (OfferingStates.ACTIVE, OfferingStates.PAUSED)
# A combined group runs workloads and serves Longhorn storage on the same
# nodes, so it is held to the worker minimums too.
NODE_GROUP_TYPES = ("worker", "storage", "combined")
WORKLOAD_NODE_GROUP_TYPES = ("worker", "combined")
# Groups that serve Longhorn storage, on a virtual SAN disk of their own.
STORAGE_NODE_GROUP_TYPES = ("storage", "combined")


def _site_offerings(customer):
    return (
        catalog_models.Offering.objects.all()
        .filter_for_customer(customer.uuid.hex)
        .filter(type=OPENSTACK_TENANT_OFFERING, state__in=SITE_STATES)
        .distinct()
    )


def is_provider_fixed(default_configs) -> bool:
    return (default_configs or {}).get(
        "infrastructure_mode"
    ) == K8sInfrastructureModes.PROVIDER_FIXED


def allowed_topologies(default_configs) -> list[str]:
    mode = (default_configs or {}).get(
        "topology_mode"
    ) or K8sTopologyModes.CUSTOMER_CHOICE
    if mode == K8sTopologyModes.CUSTOMER_CHOICE:
        return list(K8S_TOPOLOGY_DATACENTER_COUNTS)
    return [mode]


def _hex(value) -> str:
    return str(value).replace("-", "").lower()


def _parse_uuids(values) -> list[str] | None:
    """The values as hex UUIDs; None if any is not a UUID."""
    if not isinstance(values, list):
        return None
    try:
        return [uuid.UUID(str(value)).hex for value in values]
    except ValueError:
        return None


def validate_fixed_sites_policy(default_configs) -> dict:
    """The shape of the provider's site lists, checked when the option is saved.

    Every topology the option allows needs its number of distinct sites; a
    list for a topology it does not allow is kept, so that changing the
    topology back does not lose it. Returns the lists with their UUIDs in hex
    form. Whose offerings they are is checked by check_offering_sites, which
    knows the offering.
    """
    sites = (default_configs or {}).get(FIXED_SITES_KEY) or {}
    if not isinstance(sites, dict):
        raise serializers.ValidationError(
            {FIXED_SITES_KEY: [_("Expected the site lists by topology.")]}
        )
    errors = []
    cleaned = {}
    allowed = allowed_topologies(default_configs)
    for topology in sites:
        if topology not in K8S_TOPOLOGY_DATACENTER_COUNTS:
            errors.append(_("Unknown topology %s.") % topology)
    for topology, expected in K8S_TOPOLOGY_DATACENTER_COUNTS.items():
        if topology not in sites and topology not in allowed:
            continue
        uuids = _parse_uuids(sites.get(topology) or [])
        if uuids is None:
            errors.append(_("The %s sites must be offering UUIDs.") % topology)
        elif len(uuids) != expected or len(set(uuids)) != expected:
            errors.append(
                _("The %(topology)s topology needs %(count)s different sites.")
                % {"topology": topology, "count": expected}
            )
        else:
            cleaned[topology] = uuids
    if errors:
        raise serializers.ValidationError({FIXED_SITES_KEY: errors})
    return cleaned


def check_offering_sites(options, customer, resource_options=False):
    """The sites of an offering's Kubernetes options must be its provider's.

    Each must be an active or paused OpenStack tenant offering of the
    customer, or one shared with it. ``options`` is an offering's options or
    resource_options, as ``resource_options`` says; errors are keyed as the
    option serializer keys them.

    A cluster in the project's VPCs is checked against the order's project,
    which a resource option's value never is, so it may not be one.
    """
    fields = (options or {}).get("options") or {}
    for name, option in fields.items():
        if not isinstance(option, dict):
            continue
        default_configs = option.get("default_configs") or {}
        if (
            resource_options
            and option.get("type") == K8S_CLUSTER_CONFIG_FIELD_TYPE
            and _sites_customer_picks(default_configs)
        ):
            raise serializers.ValidationError(
                {
                    "options": {
                        name: _(
                            "A cluster on sites or VPCs the customer picks can "
                            "be an order option only, not a resource option."
                        )
                    }
                }
            )
        if option.get("type") != K8S_CLUSTER_CONFIG_FIELD_TYPE or not (
            is_provider_fixed(default_configs)
        ):
            continue
        try:
            sites = validate_fixed_sites_policy(default_configs)
        except serializers.ValidationError as e:
            raise serializers.ValidationError(
                {"options": {name: {"default_configs": e.detail}}}
            )
        uuids = {uuid for site_uuids in sites.values() for uuid in site_uuids}
        found = {
            site.hex
            for site in _site_offerings(customer)
            .filter(uuid__in=uuids)
            .values_list("uuid", flat=True)
        }
        missing = sorted(uuids - found)
        if missing:
            message = _(
                "Not active OpenStack tenant offerings this provider may use: %s."
            ) % ", ".join(missing)
            raise serializers.ValidationError(
                {"options": {name: {"default_configs": {FIXED_SITES_KEY: [message]}}}}
            )


def get_sites(
    default_configs, topology, customer=None
) -> list[catalog_models.Offering] | None:
    """The provider's sites for a topology, in order; None if any is gone.

    A site that is no longer an active or paused tenant offering, or, with
    ``customer``, no longer one that customer may use, counts as gone.
    """
    sites = (default_configs or {}).get(FIXED_SITES_KEY)
    uuids = _parse_uuids(sites.get(topology)) if isinstance(sites, dict) else None
    if not uuids:
        return None
    if customer is not None:
        queryset = _site_offerings(customer).filter(uuid__in=uuids)
    else:
        queryset = catalog_models.Offering.objects.filter(
            uuid__in=uuids, type=OPENSTACK_TENANT_OFFERING, state__in=SITE_STATES
        )
    by_uuid = {offering.uuid.hex: offering for offering in queryset}
    if len(by_uuid) != len(set(uuids)):
        return None
    return [by_uuid[uuid] for uuid in uuids]


def _site_flavors(site) -> dict:
    """The site's flavors by name; a name used twice is ambiguous and left out."""
    if not isinstance(site.scope, structure_models.ServiceSettings):
        return {}
    flavors = {}
    duplicates = set()
    for flavor in _site_flavor_list(site.scope):
        if flavor.name in flavors:
            duplicates.add(flavor.name)
        flavors[flavor.name] = flavor
    for name in duplicates:
        del flavors[name]
    return flavors


def common_flavors(sites) -> list[dict]:
    """Flavors every site has under one name with the same vCPUs and RAM.

    Each entry lists the flavor of every site, in the order of the sites.
    """
    per_site = [_site_flavors(site) for site in sites]
    if not per_site:
        return []
    names = set(per_site[0]).intersection(*per_site[1:])
    result = []
    for name in names:
        flavors = [site_flavors[name] for site_flavors in per_site]
        if len({(flavor.cores, flavor.ram) for flavor in flavors}) != 1:
            continue
        result.append(
            {
                "name": name,
                "cores": flavors[0].cores,
                "ram": flavors[0].ram,
                "disk": min(flavor.disk for flavor in flavors),
                "sites": [
                    {
                        "offering_uuid": _hex(site.uuid),
                        "flavor_uuid": _hex(flavor.uuid),
                    }
                    for site, flavor in zip(sites, flavors)
                ],
            }
        )
    return sorted(result, key=lambda f: (f["cores"], f["ram"], f["name"]))


def _cluster_topology(value, default_configs):
    topology = value.get("topology")
    if topology in K8S_TOPOLOGY_DATACENTER_COUNTS:
        return topology
    mode = (default_configs or {}).get("topology_mode")
    if mode in K8S_TOPOLOGY_DATACENTER_COUNTS:
        return mode
    for topology, count in K8S_TOPOLOGY_DATACENTER_COUNTS.items():
        if len(value["datacenters"]) == count:
            return topology
    return None


def _malformed(what):
    return serializers.ValidationError(_("Malformed cluster: %s.") % what)


def _check_node_groups(groups):
    """Each node group shaped as the order form sends it: a known type, a
    flavor, and a SAN disk for a group that serves storage."""
    if not isinstance(groups, list):
        raise _malformed(_("node groups are not a list"))
    for group in groups:
        if not isinstance(group, dict):
            raise _malformed(_("a node group is not an object"))
        if group.get("type") not in NODE_GROUP_TYPES:
            raise _malformed(
                _("a node group type must be one of: %s") % ", ".join(NODE_GROUP_TYPES)
            )
        flavor = group.get("openstack_flavor")
        if not isinstance(flavor, dict) or not isinstance(flavor.get("name"), str):
            raise serializers.ValidationError(_("Every node group needs a flavor."))
        if group["type"] in STORAGE_NODE_GROUP_TYPES:
            san_disk = (group.get("disk_config") or {}).get("virtual_san_disk_size_gb")
            if (
                not isinstance(san_disk, int)
                or isinstance(san_disk, bool)
                or san_disk < 1
            ):
                raise serializers.ValidationError(
                    _("Every storage or combined node group needs a SAN disk.")
                )


def check_worker_flavor(flavor, default_configs):
    """A flavor for nodes that run workloads must be within the offering's
    worker requirements: at least the minimums, at most the maximums."""
    minimal_vcpus = default_configs.get("minimal_worker_vcpus")
    minimal_ram_gb = default_configs.get("minimal_worker_ram_gb")
    maximal_vcpus = default_configs.get("maximal_worker_vcpus")
    maximal_ram_gb = default_configs.get("maximal_worker_ram_gb")
    if (minimal_vcpus and flavor.cores < minimal_vcpus) or (
        minimal_ram_gb and flavor.ram < minimal_ram_gb * 1024
    ):
        raise serializers.ValidationError(
            _("Flavor %s is below the minimum for worker nodes.") % flavor.name
        )
    if (maximal_vcpus and flavor.cores > maximal_vcpus) or (
        maximal_ram_gb and flavor.ram > maximal_ram_gb * 1024
    ):
        raise serializers.ValidationError(
            _("Flavor %s is above the maximum for worker nodes.") % flavor.name
        )


def _parse_cluster(value):
    """The datacenters and their node groups, checked for shape.

    The value is the customer's JSON; anything not shaped as the order form
    sends it is refused here rather than failing later.
    """
    datacenters = value.get("datacenters")
    if not isinstance(datacenters, list):
        raise serializers.ValidationError(
            _("A cluster on the provider's sites must list its datacenters.")
        )
    for datacenter in datacenters:
        if not isinstance(datacenter, dict):
            raise _malformed(_("a datacenter is not an object"))
        if not isinstance(datacenter.get("openstack_infrastructure"), dict):
            raise _malformed(_("a datacenter has no OpenStack infrastructure"))
        _check_node_groups(datacenter.get("node_groups") or [])
    return datacenters


def _mirrored_shape(group):
    return (
        group.get("type"),
        group.get("node_count"),
        group.get("disk_config"),
        group["openstack_flavor"]["name"],
    )


def check_cluster_sites(value, option):
    """Check a cluster ordered on an offering whose provider fixed the sites.

    The sites must be the provider's for the topology, in order; the node
    groups the same on every site; and each flavor that site's own, named and
    sized as on the others. Worker flavors must meet the offering's minimums.
    """
    default_configs = option.get("default_configs") or {}
    if not is_provider_fixed(default_configs) or not isinstance(value, dict):
        return
    datacenters = _parse_cluster(value)

    topology = _cluster_topology(value, default_configs)
    sites = get_sites(default_configs, topology) if topology else None
    if not sites:
        raise serializers.ValidationError(
            _("This offering has no sites for the %s topology.") % topology
        )
    if len(datacenters) != len(sites):
        raise serializers.ValidationError(
            _("The %(topology)s topology deploys to %(count)s sites.")
            % {"topology": topology, "count": len(sites)}
        )

    for position, (datacenter, site) in enumerate(zip(datacenters, sites), 1):
        infrastructure = datacenter["openstack_infrastructure"]
        if _hex(infrastructure.get("uuid", "")) != _hex(site.uuid):
            raise serializers.ValidationError(
                _("%(name)s must use the provider's site %(site)s.")
                % {
                    "name": datacenter.get("name") or _("Datacenter %s") % position,
                    "site": site.name,
                }
            )

    groups_per_site = [
        datacenter.get("node_groups") or [] for datacenter in datacenters
    ]
    shapes = [
        [_mirrored_shape(group) for group in groups] for groups in groups_per_site
    ]
    if any(site_shapes != shapes[0] for site_shapes in shapes[1:]):
        raise serializers.ValidationError(
            _("Every site must have the same node groups.")
        )

    flavors_per_site = [_site_flavors(site) for site in sites]
    for site, groups, site_flavors in zip(sites, groups_per_site, flavors_per_site):
        for group in groups:
            ordered = group["openstack_flavor"]
            flavor = site_flavors.get(ordered["name"])
            if flavor is None or _hex(flavor.uuid) != _hex(ordered.get("uuid", "")):
                raise serializers.ValidationError(
                    _("Flavor %(flavor)s is not available on site %(site)s.")
                    % {"flavor": ordered["name"], "site": site.name}
                )
            if group["type"] in WORKLOAD_NODE_GROUP_TYPES:
                check_worker_flavor(flavor, default_configs)

    # The same name on every site (checked above); the sizes must agree too.
    for group in groups_per_site[0]:
        name = group["openstack_flavor"]["name"]
        sizes = {
            (site_flavors[name].cores, site_flavors[name].ram)
            for site_flavors in flavors_per_site
        }
        if len(sizes) > 1:
            raise serializers.ValidationError(
                _("Flavor %s differs in size between the sites.") % name
            )


# Clusters ordered into the project's existing VPCs (infrastructure_mode
# "customer_vpc"). For each datacenter the customer picks one of the project's
# OpenStack tenants, and optionally a network and a subnet of it. The order
# keeps what the provider needs to build the nodes there: the VPC, its site,
# network and subnet, and the Instance and Volume offerings Waldur made for
# the VPC, all looked up here rather than taken from the client.


def is_customer_vpc(default_configs) -> bool:
    return (default_configs or {}).get(
        "infrastructure_mode"
    ) == K8sInfrastructureModes.CUSTOMER_VPC


def _picked(value):
    """The hex UUID of a picked object, or None when nothing usable was sent."""
    if not isinstance(value, dict):
        return None
    picked = value.get("uuid")
    if not isinstance(picked, str) or not is_uuid_like(picked):
        return None
    return _hex(picked)


def _vpc_offerings(vpc):
    offerings = {}
    # Matched by the tenant they were made for: an offering stays with the
    # project it was made in when the tenant moves to another.
    for offering in catalog_models.Offering.objects.filter(
        parent=vpc.offering,
        type__in=(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING),
        content_type_id=vpc.content_type_id,
        object_id=vpc.object_id,
    ).exclude(state=OfferingStates.ARCHIVED):
        offerings[offering.type] = {"uuid": offering.uuid.hex, "name": offering.name}
    return offerings


def _resolve_datacenter_vpc(
    datacenter, position, project, used, default_configs, enforce_limits=True
):
    name = datacenter.get("name") or _("Datacenter %s") % position
    vpc_uuid = _picked(datacenter.get("vpc"))
    vpc = vpc_uuid and offering_resources.get().project_vpc(vpc_uuid, project)
    if not vpc:
        raise serializers.ValidationError(
            _("%s must use one of the project's VPCs.") % name
        )
    if vpc.pk in used:
        raise serializers.ValidationError(
            _("%s uses a VPC another datacenter already uses.") % name
        )
    used.add(vpc.pk)

    datacenter["openstack_infrastructure"] = {
        "uuid": vpc.offering.uuid.hex,
        "name": vpc.offering.name,
    }
    datacenter["vpc"] = {
        "uuid": vpc.uuid.hex,
        "name": vpc.name,
        "backend_id": vpc.backend_id,
        # The OpenStack tenant's own UUID: the cluster resource the order becomes
        # names the tenant by it (openstackInfrastructureUuid).
        "tenant_uuid": vpc.scope.uuid.hex if vpc.scope else None,
    }

    network_uuid = _picked(datacenter.get("network"))
    subnet_uuid = _picked(datacenter.get("subnet"))
    if datacenter.get("network") and not network_uuid:
        raise serializers.ValidationError(_("%s has a malformed network.") % name)
    if datacenter.get("subnet") and not subnet_uuid:
        raise serializers.ValidationError(_("%s has a malformed subnet.") % name)
    if subnet_uuid and not network_uuid:
        raise serializers.ValidationError(_("%s has a subnet but no network.") % name)
    datacenter.pop("network", None)
    datacenter.pop("subnet", None)
    if network_uuid:
        networks = {network.uuid: network for network in _vpc_networks(vpc.scope)}
        network = networks.get(network_uuid)
        if network is None:
            raise serializers.ValidationError(
                _("The network of %s is not one of its VPC's.") % name
            )
        datacenter["network"] = {"uuid": network.uuid, "name": network.name}
        if subnet_uuid:
            subnet = next((s for s in network.subnets if s.uuid == subnet_uuid), None)
            if subnet is None:
                raise serializers.ValidationError(
                    _("The subnet of %s is not one of its network's.") % name
                )
            datacenter["subnet"] = dataclasses.asdict(subnet)

    offerings = _vpc_offerings(vpc)
    if len(offerings) < 2:
        raise serializers.ValidationError(
            _(
                "The VPC of %s has no offering for virtual machines and volumes "
                "yet, so nodes cannot be created in it."
            )
            % name
        )
    datacenter["instance_offering"] = offerings[OPENSTACK_INSTANCE_OFFERING]
    datacenter["volume_offering"] = offerings[OPENSTACK_VOLUME_OFFERING]
    _check_vpc_flavors(datacenter, vpc, default_configs, enforce_limits)


def _check_vpc_flavors(datacenter, vpc, default_configs, enforce_limits=True):
    """Each node group's flavor must be one of the VPC's site, by name and
    UUID, and a group running workloads must meet the worker minimums."""
    site_flavors = _site_flavors(vpc.offering)
    for group in datacenter.get("node_groups") or []:
        ordered = group["openstack_flavor"]
        flavor = site_flavors.get(ordered["name"])
        if flavor is None or _hex(flavor.uuid) != _hex(ordered.get("uuid", "")):
            raise serializers.ValidationError(
                _("Flavor %(flavor)s is not available on site %(site)s.")
                % {"flavor": ordered["name"], "site": vpc.offering.name}
            )
        if enforce_limits and group["type"] in WORKLOAD_NODE_GROUP_TYPES:
            check_worker_flavor(flavor, default_configs)


def _resolve_cluster_vpcs(value, project, default_configs, enforce_limits=True):
    datacenters = value.get("datacenters")
    if not isinstance(datacenters, list) or not datacenters:
        raise serializers.ValidationError(
            _("A cluster in the project's VPCs must list its datacenters.")
        )
    used = set()
    for position, datacenter in enumerate(datacenters, 1):
        if not isinstance(datacenter, dict):
            raise _malformed(_("a datacenter is not an object"))
        groups = datacenter.get("node_groups")
        if not isinstance(groups, list) or not groups:
            raise _malformed(_("a datacenter has no node groups"))
        _check_node_groups(groups)
        _resolve_datacenter_vpc(
            datacenter, position, project, used, default_configs, enforce_limits
        )


def is_workers_per_site(default_configs) -> bool:
    return (default_configs or {}).get(
        "node_configuration_mode"
    ) == K8sNodeConfigurationModes.WORKERS_PER_SITE


def _sites_customer_picks(default_configs) -> bool:
    """Whether a cluster's value names sites the customer picked, which only
    the ordering project can be checked against: VPCs of the project, or
    sites of workers per site that the provider does not fix."""
    return is_customer_vpc(default_configs) or (
        is_workers_per_site(default_configs) and not is_provider_fixed(default_configs)
    )


def project_checked_options(options):
    """Names of the cluster options whose values are checked against the
    ordering project (check_k8s_clusters), and so can be neither resource
    options nor requested through a call."""
    return [
        name
        for name, option in (options or {}).items()
        if isinstance(option, dict)
        and option.get("type") == K8S_CLUSTER_CONFIG_FIELD_TYPE
        and _sites_customer_picks(option.get("default_configs"))
    ]


def _worker_groups(value):
    """The worker groups of each datacenter, shape-checked."""
    for datacenter in value.get("datacenters") or []:
        groups = datacenter.get("node_groups") if isinstance(datacenter, dict) else None
        if not isinstance(groups, list):
            raise _malformed(_("node groups are not a list"))
        workers = []
        for group in groups:
            if not isinstance(group, dict):
                raise _malformed(_("a node group is not an object"))
            flavor = group.get("openstack_flavor")
            if not isinstance(flavor, dict) or not isinstance(flavor.get("name"), str):
                raise serializers.ValidationError(_("Every node group needs a flavor."))
            if group.get("type") == "worker":
                workers.append(group)
        yield datacenter, workers


def _check_worker_sites(value, sites, default_configs, enforce_limits=True):
    """Workers per site: on each site its own flavor of the one name, all of
    the same size and, unless ``enforce_limits`` is off, within the worker
    requirements. ``sites`` are the datacenters' site offerings, in order."""
    sizes = set()
    for (_datacenter, workers), site in zip(_worker_groups(value), sites):
        site_flavors = _site_flavors(site)
        for group in workers:
            ordered = group["openstack_flavor"]
            flavor = site_flavors.get(ordered["name"])
            if flavor is None or _hex(flavor.uuid) != _hex(
                str(ordered.get("uuid", ""))
            ):
                raise serializers.ValidationError(
                    _("Flavor %(flavor)s is not available on site %(site)s.")
                    % {"flavor": ordered["name"], "site": site.name}
                )
            if enforce_limits:
                check_worker_flavor(flavor, default_configs)
            sizes.add((flavor.cores, flavor.ram))
    if len(sizes) > 1:
        raise serializers.ValidationError(
            _("The workers' flavor differs in size between the sites.")
        )


def _resolve_chosen_sites(value, customer):
    """The site offerings the customer picked, which must be ones the
    organization can order, a different one for each datacenter. Each
    datacenter's site is named from the database."""
    sites = []
    for position, datacenter in enumerate(value.get("datacenters") or [], 1):
        infrastructure = (
            datacenter.get("openstack_infrastructure")
            if isinstance(datacenter, dict)
            else None
        )
        site_uuid = _picked(infrastructure)
        site = site_uuid and _site_offerings(customer).filter(uuid=site_uuid).first()
        if not site:
            raise serializers.ValidationError(
                _("Datacenter %s must use a site the organization can order.")
                % position
            )
        if site in sites:
            raise serializers.ValidationError(
                _("Datacenter %s uses a site another datacenter already uses.")
                % position
            )
        datacenter["openstack_infrastructure"] = {
            "uuid": site.uuid.hex,
            "name": site.name,
        }
        sites.append(site)
    return sites


def check_k8s_clusters(options, attributes, project, enforce_limits=True):
    """The attributes with each cluster checked against ``project`` and the
    database, as its infrastructure and node configuration need.

    - In the project's VPCs: a VPC must be one of ``project``'s OpenStack
      tenants, in state OK, used by one datacenter only; a network and
      subnet, when picked, must be the VPC's. Names, the site and the VPC's
      own offerings are filled in from the database.
    - A cluster ordered as workers per site (its ``node_configuration``) on
      sites the customer picks: each site must be one the organization can
      order, a different one per datacenter, with its own flavor of the one
      name, all of the same size and within the worker requirements.

    ``enforce_limits`` off leaves out the offering's worker requirements: the
    provider's approval re-checks a stored order, which was checked against
    the requirements of its day. Clusters on the provider's fixed sites are
    checked when their value is (check_cluster_sites). Other options are
    left as sent.
    """
    if not attributes:
        return attributes
    result = attributes
    for name, option in (options or {}).items():
        if option.get("type") != K8S_CLUSTER_CONFIG_FIELD_TYPE:
            continue
        default_configs = option.get("default_configs") or {}
        if not _sites_customer_picks(default_configs):
            continue
        value = attributes.get(name)
        if not isinstance(value, dict):
            continue
        # The order's own node configuration, not the offering's of today.
        workers_per_site = (
            value.get("node_configuration")
            == K8sNodeConfigurationModes.WORKERS_PER_SITE
        )
        customer_vpc = is_customer_vpc(default_configs)
        if not customer_vpc and not workers_per_site:
            continue
        value = copy.deepcopy(value)
        try:
            if customer_vpc:
                _resolve_cluster_vpcs(value, project, default_configs, enforce_limits)
                if workers_per_site:
                    sites = [
                        catalog_models.Offering.objects.get(
                            uuid=datacenter["openstack_infrastructure"]["uuid"]
                        )
                        for datacenter in value["datacenters"]
                    ]
                    _check_worker_sites(value, sites, default_configs, enforce_limits)
            else:
                _check_worker_sites(
                    value,
                    _resolve_chosen_sites(value, project.customer),
                    default_configs,
                    enforce_limits,
                )
        except serializers.ValidationError as e:
            raise serializers.ValidationError({name: e.detail})
        if result is attributes:
            result = dict(attributes)
        result[name] = value
    return result
