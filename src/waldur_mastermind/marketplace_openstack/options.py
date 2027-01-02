from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal, Self

from django.db import models
from django.utils.translation import gettext_lazy as _

from waldur_core.core import validators as core_validators
from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.enums import MetricKey
from waldur_mastermind.marketplace.plugin_options import PluginOptions
from waldur_mastermind.marketplace.secret_options import SecretOptions


class BillingSource(models.TextChoices):
    """Source for OpenStack instance compute ComponentUsage. Storage stays on
    Cinder quota in both modes."""

    # Cores and RAM from the tenant's flavor-derived Nova quota usage.
    QUOTA = "quota", "Nova quota"
    # Cores, RAM and specialty resource classes (VGPU, PCI_DEVICE, custom) from
    # Placement allocations.
    PLACEMENT = "placement", "Placement allocations"


@dataclass(frozen=True)
class OpenStackPluginOptions(PluginOptions):
    pre_flight_check_enabled: bool = option(
        default=False,
        help_text="Check the tenant's quotas before an instance is ordered",
    )
    default_internal_network_mtu: int | None = option(
        min_value=68,
        max_value=9000,
        help_text="If set, it will be used as a default MTU for the first network in a tenant",
    )
    max_instances: int | None = option(
        min_value=1,
        help_text="Default limit for number of instances in OpenStack tenant",
    )
    max_volumes: int | None = option(
        min_value=1,
        help_text="Default limit for number of volumes in OpenStack tenant",
    )
    max_security_groups: int | None = option(
        min_value=1,
        help_text="Default limit for number of security groups in OpenStack tenant",
    )
    storage_mode: Literal["fixed", "dynamic"] = option(
        default="fixed",
        help_text="Storage mode for OpenStack offering",
    )
    snapshot_size_limit_gb: int | None = option(
        min_value=1,
        help_text="Default limit for snapshot size in GB",
    )
    lbaas_enabled: bool = option(
        default=False,
        help_text="If True, Octavia LBaaS (load balancers) is intended to be available for tenants from this offering.",
    )
    dns_enabled: bool = option(
        default=False,
        help_text="If True, Designate DNS zones are intended to be available "
        "for tenants from this offering.",
    )
    usage_poll_interval_minutes: int = option(
        default=60,
        min_value=15,
        max_value=1440,
        help_text="Interval in minutes between usage polling for this offering (default: 60)",
    )
    instance_metrics_enabled: bool = option(
        default=False,
        help_text="Collect custom metrics of the instances in tenants of this "
        "offering and show them to their projects.",
    )
    instance_metrics: tuple[MetricKey, ...] = option(
        default=(),
        allow_empty=True,
        help_text="Instance and volume metrics shown to projects; empty shows "
        "all of them.",
    )
    instance_metrics_poll_interval_minutes: int = option(
        default=360,
        min_value=5,
        max_value=1440,
        help_text="Minutes between custom metrics polls of each instance in "
        "tenants of this offering (default: 360).",
    )
    billing_source: BillingSource = option(
        default=BillingSource.QUOTA,
        help_text="Source for OpenStack instance compute ComponentUsage: "
        "'quota' (flavor-derived Nova quota, default) or 'placement' "
        "(Placement allocations; also bills VGPU/PCI/custom resource classes).",
    )
    bill_inactive_instances: bool = option(
        default=True,
        help_text="Bill the cores, RAM and other compute of instances that are "
        "not running (SHUTOFF, SUSPENDED, SHELVED, SHELVED_OFFLOADED) under "
        "usage-based billing (default: true). Storage is billed either way.",
    )
    bill_flavor_gpus: bool = option(
        default=False,
        help_text="Bill GPUs by usage. The GPU model and count are read from "
        "pci_passthrough:alias in the server's flavor, for example B200_180G:1. "
        "Each model needs a usage component whose type is that name (B200_180G). "
        "Stopped servers keep their GPUs and stay billed for them, whatever "
        "bill_inactive_instances says; offloaded servers do not.",
    )

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Self:
        # Legacy rows may store default_internal_network_mtu as a numeric string.
        if isinstance(raw, Mapping) and isinstance(
            raw.get("default_internal_network_mtu"), str
        ):
            try:
                parsed_mtu = int(raw["default_internal_network_mtu"])
            except ValueError:
                pass
            else:
                raw = {**raw, "default_internal_network_mtu": parsed_mtu}
        return super().from_dict(raw)


@dataclass(frozen=True)
class IPMapping:
    floating_ip: str = option(required=True, help_text="Floating IP")
    external_ip: str = option(required=True, help_text="External IP")


@dataclass(frozen=True, repr=False)
class OpenStackSecretOptions(SecretOptions):
    ipv4_external_ip_mapping: tuple[IPMapping, ...] = option(
        default=(),
        help_text="OpenStack IPv4 external IP mapping",
    )
    openstack_api_tls_certificate: str | None = option(
        allow_blank=True,
        validators=(core_validators.validate_x509_certificate,),
        help_text="TLS certificate for OpenStack API connection verification",
    )
    dns_nameservers: tuple[str, ...] = option(
        default=(),
        help_text=_(
            "Default value for new subnets DNS name servers. Should be defined as list."
        ),
    )
