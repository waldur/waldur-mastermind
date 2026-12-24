from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions


@dataclass(frozen=True)
class AgentPluginOptions(PluginOptions):
    account_name_generation_policy: Literal[None, "project_slug"] = option(
        default=None,
        api_default=None,
        allow_null=True,
        help_text="Slurm account name generation policy",
    )
    enable_display_of_order_actions_for_service_provider: bool = option(
        default=True,
        api_default=True,
        help_text="Enable display of order actions for service provider",
    )
    slurm_periodic_policy_enabled: bool = option(
        default=False,
        api_default=False,
        help_text="Enable SLURM periodic usage policy configuration. "
        "When enabled, allows configuring QoS-based threshold enforcement, "
        "carryover logic, and raw usage resets for site-agent managed SLURM offerings.",
    )
    slurm_maintenance_sync_enabled: bool = option(
        default=False,
        api_default=False,
        help_text="When enabled, the site agent turns published maintenance "
        "announcements for this offering into Slurm MAINT reservations "
        "(full outage: all nodes; partial outage: the named partitions), so the "
        "scheduler holds back jobs that would run into them, and imports "
        "maintenance reservations made on the cluster as draft announcements.",
    )
    enforce_qos: bool = option(
        default=False,
        api_default=False,
        help_text="When enabled, the site agent enforces the offering's QoS "
        "selection by granting the chosen QoS on the SLURM association "
        "(QosLevel/DefaultQOS). When disabled (default), QoS is informational "
        "only — profiles are shown and the selection is recorded on the "
        "resource, but the agent does not touch SLURM QoS. The agent config "
        "may override this per deployment.",
    )
