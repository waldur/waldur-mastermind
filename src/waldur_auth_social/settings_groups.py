"""Runtime settings of sign-in through identity providers. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_core.core.enums import LOGIN_PROVIDERS, ProviderChoices
from waldur_core.core.validators import validate_access_email_patterns

# Plain values, not enum members: the settings API stores what the choice field
# returns, and takes anything with a ``name`` for an uploaded file.
PROVIDER_CHOICES = [
    ("", "Not configured"),
    *(choice for choice in ProviderChoices.choices if choice[0] in LOGIN_PROVIDERS),
]


@dataclass(frozen=True)
class SignInSettings(
    SettingsGroup,
    slug="sign-in",
    fieldset="Authentication settings",
    prefix="OIDC_",
):
    """Who may sign in through an identity provider, and what it sets."""

    default_idp: str = setting(
        key="DEFAULT_IDP",
        default="",
        public=True,
        choices=PROVIDER_CHOICES,
        help_text="Triggers authentication flow at once.",
    )
    auto_approve_user_tos: bool = setting(
        key="AUTO_APPROVE_USER_TOS",
        default=False,
        help_text="Mark terms of services as approved for new users.",
    )
    block_creation_of_uninvited_users: bool = setting(
        default=False,
        help_text="If true, block creation of an account on OIDC login if user email is not provided or provided and is not in the list of one of the active invitations or matching active group invitation email patterns.",
    )
    block_creation_of_uninvited_users_response_message: str = setting(
        default="Account creation is blocked for uninvited users.",
        public=True,
        kind=SettingKind.TEXT,
        help_text="The message to show when OIDC account creation is blocked for uninvited users. "
        "URLs are rendered as clickable links; include the scheme "
        "(e.g. https://example.com) so bare URLs are linked. Public: the login-failed "
        "page reads it from the configuration for the oidc_uninvited code.",
    )
    allowed_user_email_patterns: tuple[str, ...] = setting(
        default=(),
        validator=validate_access_email_patterns,
        help_text="Comma-separated list of regular expressions matched against the user email, "
        "e.g. '.*@example\\.com'. Only has an effect when OIDC_BLOCK_CREATION_OF_UNINVITED_USERS is enabled. "
        "When non-empty, a user whose email matches any of the patterns may sign up without an invitation, "
        "and existing users must keep matching in order to log in - except staff and support users, "
        "users holding at least one unexpired role, users with a pending invitation and users matching "
        "an autoprovisioning rule, which are always allowed. Only interactive logins are gated; "
        "background identity synchronization is not. "
        "Patterns must match the whole email and are case-insensitive. "
        "Note: values are split on commas, so a pattern cannot contain a comma - "
        "'{n,m}' quantifiers are not supported, repeat the expression instead.",
    )
    blocked_login_response_message: str = setting(
        default="Access to this deployment is restricted.",
        public=True,
        kind=SettingKind.TEXT,
        help_text="The message to show when an existing account is refused at login because its email "
        "no longer matches OIDC_ALLOWED_USER_EMAIL_PATTERNS. Kept separate from the account "
        "creation message so a long-standing user is not told their account cannot be created. "
        "URLs are rendered as clickable links; include the scheme "
        "(e.g. https://example.com) so bare URLs are linked. Public: the login-failed "
        "page reads it from the configuration for the oidc_blocked code.",
    )
    default_logout_url: str = setting(
        default="",
        kind=SettingKind.URL,
        fieldset="API token authentication",
        help_text="Default logout URL used as fallback when IdentityProvider does not have a logout_url set. "
        "This allows configuring a global logout endpoint for OIDC providers that don't expose end_session_endpoint in their discovery document.",
    )
    role_claim: str = setting(
        key="WALDUR_AUTH_SOCIAL_ROLE_CLAIM",
        default="",
        fieldset="API token authentication",
        help_text="OAuth/OIDC token claim name containing user roles for automatic staff/support assignment. "
        "If the claim contains 'staff', user gets is_staff=True. If it contains 'support', user gets is_support=True. "
        "Leave empty to disable role synchronization from identity provider.",
    )


@dataclass(frozen=True)
class ProviderTokenSettings(
    SettingsGroup,
    slug="provider-tokens",
    fieldset="HPC workspace",
    prefix="",
):
    """Tokens issued by identity providers: whether they are kept, for how long and
    where they may be sent. The FirecREST and SLURM monitor addresses are here
    because sign-in stores tokens only if a service needs them. Waldur replaces the
    eduTEAMS token itself whenever the provider issues a new one.
    """

    oidc_access_token_enabled: bool = setting(
        default=False,
        public=True,
        fieldset="Authentication settings",
        help_text="If true, OIDC complete view returns access token instead of Waldur token",
    )
    remote_eduteams_refresh_token: str = setting(
        default="",
        secret=True,
        fieldset="Authentication settings",
        help_text="Rotating OAuth2 refresh token for remote eduTEAMS API access. "
        "Automatically updated by the periodic token rotation task. "
        "If empty, falls back to REMOTE_EDUTEAMS_REFRESH_TOKEN from Django settings.",
    )
    firecrest_allowed_api_urls: str = setting(
        default="",
        help_text="FirecREST API URLs that SLURM offerings may connect to, one per line or "
        "comma-separated. Waldur forwards a user's identity provider token only to "
        "these URLs; an offering pointing elsewhere runs no jobs through Waldur. Append "
        "|audience (and optionally |client-scope) to an entry to send a token "
        "exchanged for that audience instead of the sign-in token, e.g. "
        "https://firecrest.example.org|firecrest.",
    )
    slurm_monitor_allowed_api_urls: str = setting(
        default="",
        help_text="slurm-monitor API URLs (ending in /api/v2) that SLURM offerings may read "
        "job performance from, one per line or comma-separated; an offering with "
        "one of these but no FirecREST gets a read-only HPC workspace from it. "
        "Waldur forwards a user's identity provider token only to these URLs. "
        "Append |audience (and "
        "optionally |client-scope) to an entry to send a token exchanged for that "
        "audience instead of the sign-in token.",
    )
    oidc_token_max_idle_days: int = setting(
        default=30,
        help_text="Days without a sign-in after which Waldur deletes and revokes a user's "
        "stored identity provider refresh token. The user signs in again to use "
        "HPC services.",
    )
