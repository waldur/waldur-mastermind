from __future__ import annotations

from dataclasses import dataclass

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions


@dataclass(frozen=True)
class ApiKeysPluginOptions(PluginOptions):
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
