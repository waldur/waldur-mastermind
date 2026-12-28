"""Runtime settings of the Arrow integration. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class ArrowSyncSettings(
    SettingsGroup,
    slug="arrow-sync",
    fieldset="Arrow Integration",
    prefix="ARROW_",
):
    auto_reconciliation: bool = setting(
        default=False,
        help_text="Auto-apply compensations when Arrow validates billing",
    )
    consumption_sync_enabled: bool = setting(
        default=False,
        help_text="Enable real-time consumption sync from Arrow API",
    )
