"""Runtime settings of site agents. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class SiteAgentLogSettings(
    SettingsGroup,
    slug="site-agent-log",
    fieldset="Site Agent Logs",
    prefix="SITE_AGENT_LOG_",
):
    max_rows_per_identity: int = setting(
        default=10000,
        help_text="Maximum number of log rows to keep per agent identity. Oldest rows are deleted when exceeded.",
    )
