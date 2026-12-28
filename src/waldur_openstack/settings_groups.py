"""Runtime settings of the OpenStack integration. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class OpenStackCallLogSettings(
    SettingsGroup,
    slug="openstack-call-log",
    fieldset="System Logging",
    prefix="OPENSTACK_LOG_CALLS_",
):
    enabled: bool = setting(
        default=False,
        help_text="Emit one log line per OpenStack HTTP call on logger "
        "`waldur_openstack.calls` (method, host+path, status, elapsed ms, "
        "originating backend action). Useful for diagnosing slow tenant "
        "operations; off by default because chatty under steady-state load.",
    )
    threshold_ms: int = setting(
        default=0,
        help_text="When OPENSTACK_LOG_CALLS_ENABLED is on, only emit lines for calls "
        "slower than this many milliseconds. 0 logs every call. Errors are "
        "always logged regardless of this threshold.",
    )
