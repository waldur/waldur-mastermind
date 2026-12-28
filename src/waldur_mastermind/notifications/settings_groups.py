"""Runtime settings of notifications. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class MaintenanceAnnouncementSettings(
    SettingsGroup,
    slug="maintenance-announcements",
    fieldset="Notifications",
    prefix="MAINTENANCE_ANNOUNCEMENT_",
):
    notify_before_minutes: int = setting(
        default=60,
        help_text="How many minutes before scheduled maintenance users should be notified.",
    )
    trailing_buffer_minutes: int = setting(
        default=60,
        help_text="Minutes the announcement banner stays visible after maintenance completes",
    )
