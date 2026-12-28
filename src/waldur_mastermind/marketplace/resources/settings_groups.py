"""Runtime settings of resources. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.core.validators import validate_expiration_reminders


@dataclass(frozen=True)
class ResourceNotificationSettings(
    SettingsGroup,
    slug="resource-notifications",
    fieldset="Marketplace notifications",
    prefix="",
):
    disable_sending_notifications_about_resource_update: bool = setting(
        default=True,
        help_text="Disable only resource update events.",
    )
    enable_stale_resource_notifications: bool = setting(
        default=False,
        help_text="Enable reminders to owners about resources of shared offerings that have not generated any cost for the last 3 months.",
    )
    resource_ending_email_reminders: tuple[int, ...] = setting(
        default=(7, 1),
        validator=validate_expiration_reminders,
        help_text="Days before a resource's end date on which its project users are emailed "
        "that it is ending, for offerings without their own "
        "resource_expiration_reminders. An offering's own schedule wins over this "
        "setting; when both are empty or invalid, the email goes out 7 days and "
        "1 day before the end. Whole days from 1 to 3650, at most 10 of them. "
        "The dashboard does not follow this setting: it uses "
        "USER_ACTIONS_DEFAULT_EXPIRATION_REMINDERS.",
    )
