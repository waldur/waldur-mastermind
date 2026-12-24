from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class PatSettings(
    SettingsGroup,
    slug="personal-access-tokens",
    fieldset="Personal Access Tokens",
    prefix="PAT_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Give personal access tokens to every user. While off, only users "
        "with the per-user personal access tokens flag can create and use "
        "them.",
    )
    max_lifetime_days: int = setting(
        default=365,
        min_value=1,
        # Adding many more days to a date overflows it.
        max_value=1_000_000,
        help_text="Maximum PAT lifetime in days.",
    )
    max_tokens_per_user: int = setting(
        default=20,
        min_value=0,
        help_text="Maximum number of active PATs per user.",
    )
    max_acl_entries: int = setting(
        default=20,
        min_value=0,
        help_text="Maximum number of network ACL entries per personal access token.",
    )
    max_audit_events_per_hour: int = setting(
        default=50,
        min_value=0,
        help_text="Maximum audit events a single personal access token may generate per "
        "hour, counted separately for source-address changes and for "
        "rejections. Bounds the event table against a caller who holds one "
        "valid token and rotates source addresses.",
    )
