"""A Kubernetes cluster configuration as the provider's ticket gives it.

The cluster option holds each site as the UUID of an OpenStack tenant offering,
which a service desk agent cannot look up. ``K8sClusterConfig.value_for_provider``
names each site, and lists the ordering project's VPCs there, for the YAML
create-order ticket (marketplace_support).
"""

import copy
import uuid

from django.db.models import Q

from waldur_core.core.utils import format_homeport_link, is_uuid_like
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
)
from waldur_mastermind.marketplace.resources import models as resources_models


def _uuid(instance):
    return instance.uuid.hex


def _site_vpcs(order, site_offering):
    """The order's project's tenants of ``site_offering``, each with the
    Instance and Volume offerings Waldur made for it.

    Only the ordering project's are listed: the ticket goes to the provider of
    the cluster offering, who need not see another organization's tenants.
    """
    vpcs = list(
        resources_models.Resource.objects.filter(
            offering=site_offering, project=order.project
        )
        .exclude(state=resources_models.Resource.States.TERMINATED)
        .order_by("created")
    )
    if not vpcs:
        return []
    # A tenant's own offerings share its scope (the tenant), so they are
    # matched by it without reaching into the OpenStack app.
    derived = {}
    for offering in catalog_models.Offering.objects.filter(
        parent=site_offering,
        project=order.project,
        type__in=(OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING),
    ).exclude(state=catalog_models.Offering.States.ARCHIVED):
        key = (offering.content_type_id, offering.object_id, offering.type)
        derived[key] = {"uuid": _uuid(offering), "name": offering.name}

    result = []
    for vpc in vpcs:
        scope = (vpc.content_type_id, vpc.object_id)
        result.append(
            {
                "uuid": _uuid(vpc),
                "name": vpc.name,
                "backend_id": vpc.backend_id,
                "state": vpc.get_state_display(),
                "url": vpc.get_homeport_link(),
                "instance_offering": derived.get((*scope, OPENSTACK_INSTANCE_OFFERING)),
                "volume_offering": derived.get((*scope, OPENSTACK_VOLUME_OFFERING)),
            }
        )
    return result


#: The order a datacenter's keys are written in: where it runs first, then
#: what runs there. Keys not listed follow, as sent.
DATACENTER_KEY_ORDER = (
    "id",
    "name",
    "openstack_infrastructure",
    "vpc",
    "vpcs",
    "network",
    "subnet",
    "instance_offering",
    "volume_offering",
    "node_groups",
)


def _ordered_datacenter(datacenter):
    ordered = {
        key: datacenter[key] for key in DATACENTER_KEY_ORDER if key in datacenter
    }
    ordered.update(
        (key, value) for key, value in datacenter.items() if key not in ordered
    )
    return ordered


def resolve_sites(order, value):
    """A Kubernetes cluster configuration with each datacenter's site named.

    The order holds a site as the UUID of an OpenStack tenant offering, which
    an agent cannot look up from a tenant's page. Each datacenter's
    ``openstack_infrastructure`` gets the offering's name, provider and link,
    and, unless the order names its VPC, the project's VPCs there.
    """
    if not isinstance(value, dict) or not isinstance(value.get("datacenters"), list):
        return value
    value = copy.deepcopy(value)

    def site_key(datacenter):
        """The datacenter's site UUID as hex, or None when it holds none."""
        if not isinstance(datacenter, dict):
            return None
        infrastructure = datacenter.get("openstack_infrastructure")
        site_uuid = (
            infrastructure.get("uuid") if isinstance(infrastructure, dict) else None
        )
        if not isinstance(site_uuid, str) or not is_uuid_like(site_uuid):
            return None
        return uuid.UUID(site_uuid).hex

    customer = order.project.customer
    # Only sites the ordering organization could pick, or has a VPC on, are
    # named: a crafted UUID must not put another organization's private
    # offering in the ticket.
    sites = {
        _uuid(offering): offering
        for offering in catalog_models.Offering.objects.filter(
            Q(
                pk__in=catalog_models.Offering.objects.all()
                .filter_for_customer(customer.uuid.hex)
                .values("pk")
            )
            | Q(
                pk__in=resources_models.Resource.objects.filter(
                    project=order.project
                ).values("offering_id")
            ),
            uuid__in=list(filter(None, map(site_key, value["datacenters"]))),
            type=OPENSTACK_TENANT_OFFERING,
        )
        .select_related("customer")
        .distinct()
    }
    datacenters = []
    for datacenter in value["datacenters"]:
        if not isinstance(datacenter, dict):
            datacenters.append(datacenter)
            continue
        site = sites.get(site_key(datacenter))
        if site is not None:
            # The site's owner is its provider: customer_name says the same.
            datacenter["openstack_infrastructure"] = {
                "uuid": _uuid(site),
                "name": site.name,
                "provider": site.customer.name,
                "url": format_homeport_link(
                    "marketplace-public-offering/{offering_uuid}/",
                    offering_uuid=_uuid(site),
                ),
            }
            # A cluster ordered into the project's VPCs names its own; listing
            # the project's other VPCs there would only blur which one it is.
            if "vpc" not in datacenter:
                datacenter["vpcs"] = _site_vpcs(order, site)
        datacenters.append(_ordered_datacenter(datacenter))
    value["datacenters"] = datacenters
    return value
