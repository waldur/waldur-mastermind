"""Runtime settings of OS notifications. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class OsNotificationSettings(
    SettingsGroup,
    slug="os-notifications",
    fieldset="Notifications",
    prefix="PUSH_NOTIFICATIONS_",
):
    enabled: bool = setting(
        default=False,
        # Homeport hides the OS notifications prompt and toggle when it is off.
        public=True,
        help_text="Let people get OS notifications from Waldur on their computer or phone "
        "when no Waldur tab is open, for example when someone mentions them in a "
        "project chat. Waldur sends them through the browser makers' push "
        "services, so the server needs outbound HTTPS to fcm.googleapis.com, "
        "updates.push.services.mozilla.com, web.push.apple.com and "
        "*.notify.windows.com. Notifications carry the sender's name and the site "
        "name, never message text.",
    )
