from __future__ import annotations

from dataclasses import dataclass

from waldur_mastermind.marketplace.plugin_options import PluginOptions, option


@dataclass(frozen=True)
class ScriptPluginOptions(PluginOptions):
    auto_approve_marketplace_script: bool = option(
        default=True,
        api_default=True,
        help_text="If set to False, all orders require manual provider approval, including for service provider owners and staff",
    )
