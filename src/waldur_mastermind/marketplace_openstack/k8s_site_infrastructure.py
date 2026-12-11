"""The OpenStack side of the Kubernetes site checks.

``marketplace.catalog.options.k8s_sites`` asks for the flavors of a site and
the networks of a VPC through its ``site_infrastructure`` port; this answers
from the OpenStack models. ``MarketplaceOpenStackConfig.ready()`` calls
``register()``.
"""

import dataclasses

from waldur_mastermind.marketplace.catalog.options import k8s_sites
from waldur_openstack import models as openstack_models


@dataclasses.dataclass(frozen=True)
class OpenStackSiteInfrastructure:
    def flavors(self, service_settings) -> list[k8s_sites.SiteFlavor]:
        return [
            k8s_sites.SiteFlavor(
                uuid=flavor.uuid.hex,
                name=flavor.name,
                cores=flavor.cores,
                ram=flavor.ram,
                disk=flavor.disk,
            )
            for flavor in openstack_models.Flavor.objects.filter(
                settings=service_settings
            )
        ]

    def networks(self, vpc_scope) -> list[k8s_sites.VpcNetwork]:
        if not isinstance(vpc_scope, openstack_models.Tenant):
            return []
        networks = openstack_models.Network.objects.filter(
            tenant=vpc_scope, is_external=False
        ).prefetch_related("subnets")
        return [
            k8s_sites.VpcNetwork(
                uuid=network.uuid.hex,
                name=network.name,
                subnets=tuple(
                    k8s_sites.VpcSubnet(
                        uuid=subnet.uuid.hex, name=subnet.name, cidr=subnet.cidr
                    )
                    for subnet in network.subnets.all()
                ),
            )
            for network in networks
        ]


def register() -> None:
    k8s_sites.site_infrastructure.register(OpenStackSiteInfrastructure())
