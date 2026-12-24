from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from django.utils.translation import gettext_lazy as _

from waldur_core.core.typed_options import option
from waldur_core.core.validators import BackendURLValidator, validate_uuid
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions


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
        item_validators=(validate_uuid,),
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


@dataclass(frozen=True, repr=False)
class RancherSecretOptions(SecretOptions):
    backend_url: str | None = option(
        max_length=200,
        label=_("Rancher server URL"),
        validators=(BackendURLValidator(),),
    )
    username: str | None = option(
        max_length=100,
        label=_("Rancher access key"),
    )
    password: str | None = option(
        max_length=100,
        label=_("Rancher secret key"),
    )
    customer_uuid: str | None = option(
        validators=(validate_uuid,),
        help_text="UUID of organization where project can be created",
    )
    cloud_init_template: str | None = option(
        help_text="Cloud-init template for Rancher cluster node initialization",
    )
    managed_rancher_load_balancer_cloud_init_template: str | None = option(
        allow_blank=True,
        help_text="Cloud-init template for managed Rancher load balancer initialization",
    )
    vault_host: str | None = option(
        help_text=_("Host of the Vault server"),
    )
    vault_port: int | None = option(
        help_text=_("Port of the Vault server"),
    )
    vault_token: str | None = option(
        help_text=_("Token for the Vault server"),
    )
    vault_tls_verify: bool | None = option(
        help_text=_("Whether to verify the Vault server certificate"),
    )
    keycloak_url: str | None = option(
        help_text=_("URL of the Keycloak server"),
    )
    keycloak_realm: str | None = option(
        help_text=_("Keycloak realm for Rancher"),
    )
    keycloak_user_realm: str | None = option(
        help_text=_("Keycloak user realm for auth"),
    )
    keycloak_username: str | None = option(
        help_text=_("Username of the Keycloak integration user"),
    )
    keycloak_password: str | None = option(
        help_text=_("Password of the Keycloak integration user"),
    )
    keycloak_sync_frequency: int | None = option(
        help_text=_("Frequency in minutes for syncing Keycloak users"),
    )
    keycloak_ssl_verify: bool | None = option(
        help_text=_("Indicates whether verify SSL certificates"),
    )
    argocd_k8s_namespace: str | None = option(
        help_text=_("Namespace where ArgoCD is deployed"),
    )
    argocd_k8s_kubeconfig: str | None = option(
        help_text=_("Kubeconfig with access to namespace where ArgoCD is deployed"),
    )
    base_image_name: str | None = option(
        help_text=_("Base image name"),
    )
    private_registry_url: str | None = option(
        help_text=_("URL of a private registry for a cluster"),
    )
    private_registry_user: str | None = option(
        help_text=_("Username for accessing a private registry"),
    )
    private_registry_password: str | None = option(
        help_text=_("Password for accessing a private registry"),
    )
    k8s_version: str | None = option(
        help_text=_("Kubernetes version"),
    )
    node_disk_driver: Literal["sd", "vd"] | None = option(
        help_text=_("OpenStack disk driver for Rancher nodes"),
    )
