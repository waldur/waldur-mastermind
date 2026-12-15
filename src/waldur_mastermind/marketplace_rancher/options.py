from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.utils.translation import gettext_lazy as _

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


@dataclass(frozen=True)
class RancherPluginOptions(PluginOptions):
    deployment_mode: Literal["self_managed", "managed"] = option(
        default="self_managed",
        help_text="Rancher deployment mode",
    )
    flavors_regex: str | None = option(
        help_text="Regular expression to limit flavors list",
    )
    openstack_offering_uuid_list: tuple[str, ...] = option(
        default=(),
        item_validators=(core_utils.validate_uuid,),
        help_text="List of UUID of OpenStack offerings where tenant can be created",
    )
    managed_rancher_server_flavor_name: str | None = option(
        help_text="Flavor name for managed Rancher server instances",
    )
    managed_rancher_server_system_volume_size_gb: int | None = option(
        help_text="System volume size in GB for managed Rancher server",
    )
    managed_rancher_server_system_volume_type_name: str | None = option(
        help_text="System volume type name for managed Rancher server",
    )
    managed_rancher_server_data_volume_size_gb: int | None = option(
        help_text="Data volume size in GB for managed Rancher server",
    )
    managed_rancher_server_data_volume_type_name: str | None = option(
        help_text="Data volume type name for managed Rancher server",
    )
    managed_rancher_worker_system_volume_size_gb: int | None = option(
        help_text="System volume size in GB for managed Rancher worker nodes",
    )
    managed_rancher_worker_system_volume_type_name: str | None = option(
        help_text="System volume type name for managed Rancher worker nodes",
    )
    managed_rancher_load_balancer_flavor_name: str | None = option(
        help_text="Flavor name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_size_gb: int | None = option(
        help_text="System volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_system_volume_type_name: str | None = option(
        help_text="System volume type name for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_size_gb: int | None = option(
        help_text="Data volume size in GB for managed Rancher load balancer",
    )
    managed_rancher_load_balancer_data_volume_type_name: str | None = option(
        help_text="Data volume type name for managed Rancher load balancer",
    )
    managed_rancher_tenant_max_cpu: int | None = option(
        help_text=_("Max number of vCPUs for tenants"),
    )
    managed_rancher_tenant_max_ram: int | None = option(
        help_text=_("Max number of RAM for tenants (GB)"),
    )
    managed_rancher_tenant_max_disk: int | None = option(
        help_text=_("Max size of disk space for tenants (GB)"),
    )
