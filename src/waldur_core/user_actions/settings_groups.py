"""Runtime settings of user actions. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class UserActionsSettings(
    SettingsGroup,
    slug="user-actions",
    fieldset="User Actions",
    prefix="USER_ACTIONS_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable user actions notification system.",
    )
    pending_order_hours: int = setting(
        default=24,
        help_text="Hours before pending order becomes a user action item (1-168).",
    )
    high_urgency_notification: bool = setting(
        default=True,
        help_text="Send digest notification if user has high urgency actions.",
    )
    notification_threshold: int = setting(
        default=5,
        help_text="Send digest notification if user has more than N actions.",
    )
    execution_retention_days: int = setting(
        default=90,
        help_text="Number of days to keep action execution history.",
    )
    default_expiration_reminders: tuple[int, ...] = setting(
        default=(30, 14, 7, 1),
        help_text="Default reminder schedule (days before expiration) for expiring resources. Can be overridden per offering via plugin_options.resource_expiration_reminders.",
    )
