from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

from waldur_mastermind.marketplace.enums import S3BrowserFlavors
from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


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
    enable_s3_browser: bool = option(
        default=False,
        help_text="Lets consumers browse, download from and manage the buckets "
        "of an S3 resource in HomePort, through one of its API keys. "
        "Mastermind signs the S3 calls itself, so it must reach the resource's "
        "s3_endpoint, and staff must list that host in "
        "S3_BROWSER_ALLOWED_ENDPOINTS.",
    )
    s3_browser_flavor: S3BrowserFlavors = option(
        default=S3BrowserFlavors.GENERIC,
        help_text="The kind of S3 gateway behind the resources, which decides "
        "what the bucket browser reads and shows: bucket sizes only on Ceph, "
        "and on Garage none of the versioning, ACL, policy, lock, encryption or "
        "tag details it does not implement. 'generic' (the default) asks for "
        "every detail and hides those the gateway refuses.",
    )
    enable_api_key_provisioning: bool = option(
        default=False,
        help_text="Declares that the site agent can govern resource API keys "
        "one by one: request, assign, limit, pause, resume and delete them. "
        "Without it a resource's keys can only be revealed and rotated. Nothing "
        "checks the claim: turn it on only if the agent's backend supports "
        "per-key commands (such as the Envoy AI Gateway); on one that does not "
        "(such as Ceph S3) every such command errs.",
    )
    # Neither has an api_default: an update that leaves one out keeps what is stored,
    # and an absent one reads as its documented default.
    api_key_limits: bool = option(
        default=True,
        help_text="Lets consumers set spending limits on API keys one by one. "
        "On unless set to false; needs enable_api_key_provisioning. Turned off, "
        "no new key limit is accepted, and limits keys already hold stay until "
        "cleared.",
    )
    api_key_daily_usage: bool = option(
        default=False,
        help_text="Declares that the site agent reports each API key's usage per "
        "day. Only then are keys offered the day and week periods, and the "
        "quarter and year, that a component offers to resources; month, and total "
        "where the component offers it, are offered without it, as they need no "
        "usage per day. Off unless set; needs enable_api_key_provisioning. Nothing "
        "checks the claim: turn it on only if the agent reports per-key daily "
        "usage, or those limits are never reached.",
    )
