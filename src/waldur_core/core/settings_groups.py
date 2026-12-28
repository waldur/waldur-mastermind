from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_core.core.enums import (
    FontFamilies,
    IdentityDeactivationPolicies,
    LoginPageLayouts,
    ReportingScreens,
    ServiceAccessModes,
    SidebarStyles,
    UserAttributes,
)
from waldur_core.media.validators import validate_notification_emails

LANGUAGE_CHOICES = [
    "en",
    "et",
    "lt",
    "lv",
    "ru",
    "it",
    "de",
    "da",
    "sv",
    "es",
    "fr",
    "nb",
    "ar",
    "cs",
    "hr",
    "km",
]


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


@dataclass(frozen=True)
class SiteSettings(
    SettingsGroup,
    slug="site",
    fieldset="Branding",
    prefix="",
):
    """What pages, mails and tickets say about the site."""

    site_name: str = setting(
        default="Waldur",
        public=True,
        help_text="Human-friendly name of the Waldur deployment.",
    )
    homeport_url: str = setting(
        default="https://example.com/",
        public=True,
        help_text="It is used for rendering callback URL in HomePort",
    )
    site_email: str = setting(
        default="",
        public=True,
        fieldset="Marketplace Branding",
        help_text="It is used in marketplace order header and UI footer.",
    )
    site_phone: str = setting(
        default="",
        public=True,
        fieldset="Marketplace Branding",
        help_text="It is used in marketplace order header and UI footer.",
    )
    common_footer_text: str = setting(
        default="",
        public=True,
        kind=SettingKind.TEXT,
        fieldset="Notifications",
        help_text="Common footer in txt format for all emails.",
    )
    common_footer_html: str = setting(
        default="",
        public=True,
        kind=SettingKind.HTML,
        fieldset="Notifications",
        help_text="Common footer in html format for all emails.",
    )


@dataclass(frozen=True)
class BrandingSettings(
    SettingsGroup,
    slug="branding",
    fieldset="Branding",
    prefix="",
):
    short_page_title: str = setting(
        default="Waldur",
        public=True,
        help_text="It is used as prefix for page title.",
    )
    full_page_title: str = setting(
        default="Waldur | Cloud Service Management",
        public=True,
        help_text="It is used as default page title if it's not specified explicitly.",
    )
    site_description: str = setting(
        default="Your single pane of control for managing projects, teams and resources in a self-service manner.",
        public=True,
        help_text="Description of the Waldur deployment.",
    )
    rancher_username_input_label: str = setting(
        default="Username",
        public=True,
        help_text="Label for the username field in Rancher external user resource access management.",
    )
    disclaimer_area_text: str = setting(
        default="",
        public=True,
        kind=SettingKind.TEXT,
        help_text="Text content rendered in the disclaimer area below the footer.",
    )


@dataclass(frozen=True)
class SessionSettings(
    SettingsGroup,
    slug="sessions",
    fieldset="Authentication settings",
    prefix="",
):
    """How long a token and a confirmed identity last."""

    # The API token page offers only the lifetimes within the limit, so it is public.
    api_token_max_lifetime_minutes: int = setting(
        default=0,
        public=True,
        help_text="Maximum API token lifetime, in minutes, that a non-staff user can "
        "choose. 0 means no limit, which also allows tokens that never "
        "expire. Staff can choose any lifetime. A lifetime chosen before the "
        "limit was set is kept until the user changes it.",
    )
    reauthentication_grant_lifetime_seconds: int = setting(
        default=300,
        help_text="How long, in seconds, a re-authentication grant stays usable. Users "
        "confirm their identity again, with their password or a passkey, "
        "before changing their email, their API token lifetime, their "
        "passkeys or their personal access tokens; the grant this returns is "
        "good for one such change within this time.",
    )
    reauthentication_reveal_reuse_seconds: int = setting(
        default=600,
        help_text="How long, in seconds from its first use, a re-authentication grant "
        "for revealing a resource API key or an offering user's initial "
        "password keeps revealing secrets of the same kind, so that a user "
        "who reloads the inference playground or reveals a second key is not "
        "asked to confirm their identity again. Each reveal is still logged. "
        "0 makes those grants single-use, like every other. A change applies "
        "to grants used from then on; one already in use keeps the window its "
        "first use set.",
    )


@dataclass(frozen=True)
class PasswordFailureSettings(
    SettingsGroup,
    slug="password-failures",
    fieldset="Authentication settings",
    prefix="PASSWORD_FAILURES_PER_ADDRESS_",
):
    """How many wrong passwords one client address may try."""

    limit: int = setting(
        default=50,
        help_text="How many failed password attempts one client address may make, "
        "across all usernames, within PASSWORD_FAILURES_PER_ADDRESS_WINDOW_MINUTES "
        "of its first. An address that reaches it gets 429 from password "
        "sign-in, re-authentication with a password and the admin login for "
        "PASSWORD_FAILURES_PER_ADDRESS_COOLOFF_MINUTES, and is then counted "
        "afresh. Successful attempts do not count. IPv6 addresses count per "
        "/64. 0 turns the limit off. Accounts are locked separately, after 5 "
        "failures, for 10 minutes.",
    )
    window_minutes: int = setting(
        default=60,
        help_text="The window, in minutes from an address's first failed password, over "
        "which PASSWORD_FAILURES_PER_ADDRESS_LIMIT counts that address's "
        "failures.",
    )
    cooloff_minutes: int = setting(
        default=10,
        help_text="How long, in minutes, an address that reached "
        "PASSWORD_FAILURES_PER_ADDRESS_LIMIT is refused password sign-in, "
        "re-authentication with a password and the admin login.",
    )


@dataclass(frozen=True)
class OidcIntrospectionSettings(
    SettingsGroup,
    slug="oidc-introspection",
    fieldset="API token authentication",
    prefix="OIDC_",
):
    introspection_url: str = setting(
        default="",
        help_text="RFC 7662 Token Introspection endpoint URL. Used to validate API bearer tokens. "
        "When a client sends Authorization: Bearer <token>, Waldur calls this endpoint to verify the token is active.",
    )
    client_id: str = setting(
        default="",
        help_text="Client ID for HTTP Basic authentication when calling the token introspection endpoint. "
        "Required together with OIDC_CLIENT_SECRET and OIDC_INTROSPECTION_URL.",
    )
    client_secret: str = setting(
        default="",
        secret=True,
        help_text="Client secret for HTTP Basic authentication when calling the token introspection endpoint. "
        "Required together with OIDC_CLIENT_ID and OIDC_INTROSPECTION_URL.",
    )
    user_field: str = setting(
        default="username",
        help_text="Field name from the introspection response JSON used to identify the Waldur user. "
        "Common values: 'username', 'email', 'sub', 'client_id'. The value is matched against User.username.",
    )
    cache_timeout: int = setting(
        default=300,
        help_text="Seconds to cache successful token introspection results. Reduces load on the introspection endpoint. "
        "Set to 0 to disable caching. Default: 300 (5 minutes).",
    )
    registration_method: str = setting(
        default="oidc",
        help_text="Value stored in User.registration_method for accounts created or adopted "
        "via Bearer token introspection (OIDCAuthentication). Set to the social "
        "IdP provider slug (e.g. 'eduteams') when introspection and OAuth share "
        "the same identity provider so IdentityProvider.protected_fields apply.",
    )


@dataclass(frozen=True)
class UserProfileSettings(
    SettingsGroup,
    slug="user-profile",
    fieldset="User profile settings",
    prefix="",
):
    enabled_user_profile_attributes: tuple[str, ...] = setting(
        default=(
            UserAttributes.PHONE_NUMBER.value,
            UserAttributes.ORGANIZATION.value,
            UserAttributes.JOB_TITLE.value,
            UserAttributes.AFFILIATIONS.value,
        ),
        public=True,
        choices=UserAttributes.choices,
        help_text="List of enabled user profile attributes. Controls IdP sync and UI display.",
    )
    mandatory_user_attributes: tuple[str, ...] = setting(
        default=(),
        public=True,
        choices=UserAttributes.choices,
        help_text="List of user profile attributes that are mandatory.",
    )
    enforce_mandatory_user_attributes: bool = setting(
        default=False,
        public=True,
        help_text="If True, users with incomplete mandatory attributes will be blocked from most API "
        "endpoints until they complete their profile.",
    )
    user_revision_retention_days: int = setting(
        default=730,
        fieldset="User Revision History",
        help_text="Delete user profile revision history older than this many days. "
        "Set to 0 to keep it forever.",
    )
    user_revision_keep_minimum: int = setting(
        default=20,
        fieldset="User Revision History",
        help_text="Always keep at least this many most recent revisions per user, however "
        "old they are. Must be above 0, otherwise pruning can erase a user's "
        "history entirely.",
    )


@dataclass(frozen=True)
class LinkSettings(
    SettingsGroup,
    slug="links",
    fieldset="Links",
    prefix="",
):
    docs_url: str = setting(
        default="",
        public=True,
        kind=SettingKind.URL,
        help_text="Renders link to docs in header",
    )
    hero_link_label: str = setting(
        default="",
        public=True,
        help_text="Label for link in hero section of HomePort landing page. It can be lead to support site or blog post.",
    )
    hero_link_url: str = setting(
        default="",
        public=True,
        kind=SettingKind.URL,
        help_text="Link URL in hero section of HomePort landing page.",
    )
    support_portal_url: str = setting(
        default="",
        public=True,
        kind=SettingKind.URL,
        help_text="Link URL to support portal. Rendered as a shortcut on dashboard",
    )


@dataclass(frozen=True)
class InterfaceSettings(
    SettingsGroup,
    slug="interface",
    fieldset="Theme",
    prefix="",
):
    """What HomePort looks like and offers. The backend only stores it."""

    sidebar_style: str = setting(
        default=SidebarStyles.DARK.value,
        public=True,
        choices=SidebarStyles.choices,
        help_text="Style of sidebar.",
    )
    font_family: str = setting(
        default=FontFamilies.INTER.value,
        public=True,
        choices=FontFamilies.choices,
        help_text="Font family used in the UI.",
    )
    brand_color: str = setting(
        default="#307300",
        public=True,
        kind=SettingKind.COLOR,
        help_text="Brand color is used for button background.",
    )
    disable_dark_theme: bool = setting(
        default=False,
        public=True,
        help_text="Toggler to disable dark theme.",
    )
    language_choices: str = setting(
        default=",".join(LANGUAGE_CHOICES),
        public=True,
        fieldset="Localization",
        help_text="List of enabled languages",
    )
    enabled_reporting_screens: tuple[str, ...] = setting(
        default=tuple(ReportingScreens.values),
        public=True,
        choices=ReportingScreens.choices,
        fieldset="Reporting",
        help_text="Select which reporting screens should be visible to users. Uncheck to disable specific reports.",
    )
    user_table_columns: str = setting(
        default="",
        public=True,
        fieldset="Table settings",
        help_text="Comma-separated list of columns for users table.",
    )
    service_access_mode: str = setting(
        default=ServiceAccessModes.BOTH.value,
        public=True,
        choices=ServiceAccessModes.choices,
        fieldset="Marketplace visibility & access",
        help_text="How users reach services. "
        "'calls': only through calls for proposals, no marketplace navigation. "
        "'marketplace': the marketplace is the single entry point; calls are "
        "reached through an offering and proposals are tracked in the user "
        "profile. "
        "'both': marketplace and calls are browsable independently. "
        "Navigation only — the API serves the same data in every mode.",
    )


@dataclass(frozen=True)
class ImageSettings(
    SettingsGroup,
    slug="images",
    fieldset="Images",
    prefix="",
):
    sidebar_logo: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at the top of sidebar menu in HomePort.",
    )
    sidebar_logo_mobile: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at the top of mobile sidebar menu in HomePort.",
    )
    sidebar_logo_dark: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at the top of sidebar menu in dark mode.",
    )
    powered_by_logo: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at the bottom of login menu in HomePort.",
    )
    hero_image: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at hero section of HomePort landing page.",
    )
    marketplace_hero_image: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at hero section of Marketplace landing page. Please, use a wide image (min. 1920×600px) with no text or logos. Keep the center area clean, and choose a darker image for dark mode or a brighter image for light mode.",
    )
    call_management_hero_image: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The image rendered at hero section of Call Management landing page. Please, use a wide image (min. 1920×600px) with no text or logos. Keep the center area clean, and choose a darker image for dark mode or a brighter image for light mode.",
    )
    login_logo: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="A custom .png image file for login page",
    )
    login_logo_dark: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The login page logo in dark mode. Falls back to LOGIN_LOGO when not set; "
        "language-specific logos apply to the light logo only.",
    )
    login_logo_multilingual: Mapping[str, str] = setting(
        default={},
        kind=SettingKind.MULTILINGUAL_IMAGE,
        help_text="Language-specific login logos. Dict mapping language codes to image paths, "
        "e.g., {'de': 'path/to/german_logo.png'}. "
        "Falls back to LOGIN_LOGO if requested language not found.",
    )
    favicon: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="A custom favicon .png image file",
    )
    offering_logo_placeholder: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="Default logo for offering",
    )
    keycloak_icon: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="A custom PNG icon for Keycloak login button",
    )
    disclaimer_area_logo: str = setting(
        default="",
        public=True,
        kind=SettingKind.IMAGE,
        help_text="The logo image rendered in the disclaimer area below the footer.",
    )


@dataclass(frozen=True)
class PublicPageSettings(
    SettingsGroup,
    slug="public-pages",
    fieldset="Login page",
    prefix="",
):
    """Pages shown to everyone before signing in."""

    login_page_layout: str = setting(
        default=LoginPageLayouts.SPLIT_SCREEN.value,
        public=True,
        choices=LoginPageLayouts.choices,
        help_text="Login page layout style.",
    )
    login_page_video_url: str = setting(
        default="",
        public=True,
        kind=SettingKind.URL,
        help_text="Video URL for the video-background login page layout. "
        "Supports MP4 format. Leave empty to use default sample video.",
    )
    login_page_stats: tuple[Mapping[str, Any], ...] = setting(
        default=(),
        public=True,
        help_text="Stats displayed in the Stats login page layout. "
        "List of objects with 'value' and 'label' keys, "
        "e.g., [{'value': '10K+', 'label': 'Active Users'}, {'value': '99.9%', 'label': 'Uptime'}].",
    )
    login_page_carousel_slides: tuple[Mapping[str, Any], ...] = setting(
        default=(),
        public=True,
        help_text="Carousel slides displayed in the Carousel login page layout. "
        "List of objects with 'title' and 'subtitle' keys, "
        "e.g., [{'title': 'Welcome', 'subtitle': 'Get started with our platform'}].",
    )
    login_page_news: tuple[Mapping[str, Any], ...] = setting(
        default=(),
        public=True,
        help_text="News items displayed in the News login page layout. "
        "List of objects with 'date', 'title', 'description', and 'tag' keys. "
        "Supported tags: Feature, Update, Security, Announcement, Maintenance. "
        "Example: [{'date': 'Jan 2025', 'title': 'New Feature', 'description': 'Description here', 'tag': 'Feature'}].",
    )
    about_us_page_enabled: bool = setting(
        default=False,
        public=True,
        fieldset="About us page",
        help_text="Show the About us page and its link in the footer.",
    )
    about_us_page_content: str = setting(
        default="",
        public=True,
        kind=SettingKind.MARKDOWN,
        fieldset="About us page",
        help_text="Markdown content of the About us page.",
    )


@dataclass(frozen=True)
class TableGrowthSettings(
    SettingsGroup,
    slug="table-growth",
    fieldset="Table Growth Monitoring",
    prefix="TABLE_GROWTH_",
):
    monitoring_enabled: bool = setting(
        default=True,
        help_text="Enable table growth monitoring to detect potential data leaks from bugs.",
    )
    weekly_threshold_percent: int = setting(
        default=50,
        help_text="Alert if a table grows by more than this percentage in a week.",
    )
    monthly_threshold_percent: int = setting(
        default=200,
        help_text="Alert if a table grows by more than this percentage in a month.",
    )
    retention_days: int = setting(
        default=90,
        help_text="Number of days to retain table size history data.",
    )
    min_size_bytes: int = setting(
        default=1048576,
        help_text="Minimum table size in bytes (default 1MB) to monitor. Smaller tables are ignored.",
    )


@dataclass(frozen=True)
class UpdateCheckSettings(
    SettingsGroup,
    slug="update-check",
    fieldset="Telemetry",
    prefix="",
):
    """Whether Waldur looks for new releases, and who hears of them."""

    check_for_updates: bool = setting(
        default=True,
        help_text="If true, the version endpoint queries GitHub for the latest released "
        "Waldur version. Disable in deployments without outbound internet access "
        "to avoid failed requests to api.github.com.",
    )
    version_update_notification_emails: str = setting(
        default="",
        # A malformed address would only surface as a bounce, after the release it
        # was meant to announce.
        validator=validate_notification_emails,
        help_text="Receive email update notifications: comma-separated list of email "
        "addresses that are emailed once for every new Waldur release this "
        "deployment can be upgraded to. Leave empty to send none. An address "
        "added later also receives the current release.",
    )


@dataclass(frozen=True)
class IdentityBridgeSettings(
    SettingsGroup,
    slug="identity-bridge",
    fieldset="Identity Bridge",
    prefix="FEDERATED_IDENTITY_",
):
    sync_enabled: bool = setting(
        default=False,
        help_text="Enable the Identity Bridge API for push-based ISD user attribute synchronization.",
    )
    sync_allowed_attributes: tuple[str, ...] = setting(
        default=(
            UserAttributes.FIRST_NAME.value,
            UserAttributes.LAST_NAME.value,
            UserAttributes.EMAIL.value,
            UserAttributes.ORGANIZATION.value,
            UserAttributes.AFFILIATIONS.value,
        ),
        choices=UserAttributes.choices,
        help_text="User attributes settable via Identity Bridge.",
    )
    authoritative_isd: str = setting(
        default="",
        help_text="ISD source identifier that is authoritative for FEDERATED_IDENTITY_LOCKED_FIELDS "
        "(e.g. 'isd:efp'). When set and present in a user's active ISDs, other identity "
        "sources (eduTEAMS, OIDC logins, ...) cannot overwrite the locked fields on sync. "
        "Empty disables the protection.",
    )
    locked_fields: tuple[str, ...] = setting(
        default=(),
        choices=UserAttributes.choices,
        help_text="User attributes that only FEDERATED_IDENTITY_AUTHORITATIVE_ISD may set. "
        "Other identity sources cannot overwrite these once the authoritative ISD "
        "has asserted the user (e.g. first_name, last_name). Empty disables the protection.",
    )
    deactivation_policy: str = setting(
        default=IdentityDeactivationPolicies.ANY_ISD_REMOVED.value,
        choices=IdentityDeactivationPolicies.choices,
        help_text="When to deactivate a federated user.",
    )
