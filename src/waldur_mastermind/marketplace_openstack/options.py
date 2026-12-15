from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from waldur_mastermind.marketplace.enums import MetricKey
from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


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
    billing_source: Literal["quota", "placement"] = option(
        default="quota",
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
