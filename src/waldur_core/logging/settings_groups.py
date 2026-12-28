"""Runtime settings of event logging. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class EventDeliverySettings(
    SettingsGroup,
    slug="event-delivery",
    fieldset="Notifications",
    prefix="",
):
    """Who hears about an event, and for how long an idle consumer is kept."""

    notify_about_resource_change: bool = setting(
        default=True,
        fieldset="Marketplace notifications",
        help_text="If true, notify users about resource changes from Marketplace perspective. Can generate duplicate events if plugins also log",
    )
    notifications_match_by_address: bool = setting(
        default=False,
        help_text="Show each user, in their list of notifications, the mail sent to "
        "their address before it was recorded against their account: only "
        "mail sent since they took the address, while no other account has "
        "it, and never sensitive mail or mail that carried a secret. Mail sent "
        "to a wrong address can then be read by whoever holds that address. "
        "It trusts the addresses accounts hold, including those set by identity "
        "providers or staff without proof that the user owns the mailbox: turn "
        "it on only where every source of addresses verifies them. "
        "Turning it off deletes what users have marked as read of that mail.",
    )
    event_consumer_ephemeral_idle_hours: int = setting(
        default=24,
        fieldset="Event consumers",
        help_text="Hours an ephemeral event consumer (one registered by a browser tab) may "
        "go without a reader before it and its RabbitMQ queue are deleted. "
        "Checked hourly, so deletion can come up to an hour later. "
        "Integrations register non-ephemeral consumers and are never deleted "
        "this way.",
    )


@dataclass(frozen=True)
class LogSettings(
    SettingsGroup,
    slug="logs",
    fieldset="Data privacy settings",
    prefix="",
):
    """What the system log and the log of access to user data keep."""

    user_data_access_logging_enabled: bool = setting(
        default=False,
        help_text="Enable logging of user profile data access events for GDPR compliance.",
    )
    user_data_access_log_retention_days: int = setting(
        default=90,
        help_text="Number of days to retain user data access logs before automatic cleanup. 0 keeps them forever.",
    )
    user_data_access_log_self_access: bool = setting(
        default=False,
        help_text="Log when users access their own profile data. Disabled by default to reduce log volume.",
    )
    system_log_enabled: bool = setting(
        default=False,
        fieldset="System Logging",
        help_text="Enable storing system logs (API, Worker, Beat) in the database for staff viewing.",
    )
    system_log_max_rows_per_source: int = setting(
        default=5000,
        fieldset="System Logging",
        help_text="Maximum number of log rows to keep per source (api, worker, beat). Oldest rows are deleted when exceeded.",
    )
