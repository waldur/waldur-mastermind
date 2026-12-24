from __future__ import annotations

from dataclasses import dataclass

from waldur_core.core.typed_options import option
from waldur_mastermind.marketplace.plugin_options import PluginOptions


@dataclass(frozen=True)
class OfferingUserPluginOptions(PluginOptions):
    service_provider_can_create_offering_user: bool = option(
        default=False,
        help_text="Service provider can create offering user",
    )
    uses_robot_accounts: bool = option(
        default=False,
        help_text=(
            "This offering's identity model is per-resource robot accounts "
            "rather than automatic offering users. Unset means false. Cannot "
            "be combined with service_provider_can_create_offering_user. Does "
            "not block creating robot accounts on offerings that use offering users."
        ),
    )
    offering_user_auto_deletion: bool = option(
        default=False,
        api_default=False,
        help_text="If set to True, offering users will be automatically marked "
        "for deletion by the cleanup task when users lose project access. "
        "If False (default), deletion must be triggered manually by the service provider.",
    )
