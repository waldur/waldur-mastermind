"""Runtime settings of usage polling. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class UsagePollingSettings(
    SettingsGroup,
    slug="usage-polling",
    fieldset="Usage Polling",
    prefix="USAGE_POLL_",
):
    record_retention_months: int = setting(
        default=3,
        help_text="Number of months to retain usage poll records before automatic cleanup.",
    )
