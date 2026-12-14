from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.utils.translation import gettext_lazy as _

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


@dataclass(frozen=True)
class VolumeSpec:
    size_gb: int
    type_name: str | None = None


@dataclass(frozen=True)
class ManagedNodeSpec:
    flavor_name: str
    system_volume: VolumeSpec
    data_volume: VolumeSpec


@dataclass(frozen=True)
class TenantQuotaLimits:
    max_cpu: int | None = None
    max_ram_gb: int | None = None
    max_disk_gb: int | None = None


@dataclass(frozen=True)
class ManagedRancherSpec:
    """Validated, structured view of :class:`RancherPluginOptions` for managed mode."""

    openstack_offering_uuids: tuple[str, ...]
    server: ManagedNodeSpec
    worker_system_volume: VolumeSpec
    load_balancer: ManagedNodeSpec
    tenant_limits: TenantQuotaLimits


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

    @property
    def is_managed(self) -> bool:
        return self.deployment_mode == "managed"

    @property
    def tenant_limits(self) -> TenantQuotaLimits:
        return TenantQuotaLimits(
            max_cpu=self.managed_rancher_tenant_max_cpu,
            max_ram_gb=self.managed_rancher_tenant_max_ram,
            max_disk_gb=self.managed_rancher_tenant_max_disk,
        )

    def require_managed(self) -> ManagedRancherSpec:
        """Return the structured managed-mode specification, raising ``ValueError``
        if any required managed Rancher option is unset."""
        required_fields = (
            "managed_rancher_server_flavor_name",
            "managed_rancher_server_system_volume_size_gb",
            "managed_rancher_server_data_volume_size_gb",
            "managed_rancher_worker_system_volume_size_gb",
            "managed_rancher_load_balancer_flavor_name",
            "managed_rancher_load_balancer_system_volume_size_gb",
            "managed_rancher_load_balancer_data_volume_size_gb",
        )
        missing = [name for name in required_fields if getattr(self, name) is None]
        if missing:
            raise ValueError(
                f"Managed Rancher offering is missing required plugin options: {', '.join(missing)}"
            )
        assert self.managed_rancher_server_flavor_name is not None
        assert self.managed_rancher_server_system_volume_size_gb is not None
        assert self.managed_rancher_server_data_volume_size_gb is not None
        assert self.managed_rancher_worker_system_volume_size_gb is not None
        assert self.managed_rancher_load_balancer_flavor_name is not None
        assert self.managed_rancher_load_balancer_system_volume_size_gb is not None
        assert self.managed_rancher_load_balancer_data_volume_size_gb is not None
        return ManagedRancherSpec(
            openstack_offering_uuids=self.openstack_offering_uuid_list,
            server=ManagedNodeSpec(
                flavor_name=self.managed_rancher_server_flavor_name,
                system_volume=VolumeSpec(
                    size_gb=self.managed_rancher_server_system_volume_size_gb,
                    type_name=self.managed_rancher_server_system_volume_type_name,
                ),
                data_volume=VolumeSpec(
                    size_gb=self.managed_rancher_server_data_volume_size_gb,
                    type_name=self.managed_rancher_server_data_volume_type_name,
                ),
            ),
            worker_system_volume=VolumeSpec(
                size_gb=self.managed_rancher_worker_system_volume_size_gb,
                type_name=self.managed_rancher_worker_system_volume_type_name,
            ),
            load_balancer=ManagedNodeSpec(
                flavor_name=self.managed_rancher_load_balancer_flavor_name,
                system_volume=VolumeSpec(
                    size_gb=self.managed_rancher_load_balancer_system_volume_size_gb,
                    type_name=self.managed_rancher_load_balancer_system_volume_type_name,
                ),
                data_volume=VolumeSpec(
                    size_gb=self.managed_rancher_load_balancer_data_volume_size_gb,
                    type_name=self.managed_rancher_load_balancer_data_volume_type_name,
                ),
            ),
            tenant_limits=self.tenant_limits,
        )
