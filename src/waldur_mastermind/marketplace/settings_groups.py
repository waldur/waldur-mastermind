"""Runtime settings of the marketplace that several contexts read. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_mastermind.marketplace import enums as marketplace_enums

OFFERING_VISIBILITY_CHOICES = marketplace_enums.OfferingVisibilityModes.choices

OFFERING_TYPE_CHOICES = [
    *marketplace_enums.OfferingTypes.choices,
    # Former name of the site-agent type. Deployment files and API clients may
    # still send it: dropping it here would make override_settings
    # discard the whole DISABLED_OFFERING_TYPES value.
    (marketplace_enums.LEGACY_SITE_AGENT_OFFERING, "Site Agent (legacy name)"),
]

SUPPORT_BACKEND_CHOICES = marketplace_enums.SupportBackendType.choices


@dataclass(frozen=True)
class MarketplaceBrandingSettings(
    SettingsGroup,
    slug="marketplace-branding",
    fieldset="Marketplace Branding",
    prefix="MARKETPLACE_",
):
    currency_name: str = setting(
        key="CURRENCY_NAME",
        default="EUR",
        public=True,
        help_text="It is used in marketplace order details and invoices for currency formatting.",
    )
    landing_page: str = setting(
        default="Marketplace",
        public=True,
        help_text="Marketplace landing page title.",
    )
    layout_mode: str = setting(
        default=marketplace_enums.MarketplaceLayoutModes.CLASSIC.value,
        public=True,
        choices=marketplace_enums.MarketplaceLayoutModes.choices,
        help_text="Default marketplace layout mode.",
    )
    card_style: str = setting(
        default=marketplace_enums.MarketplaceCardStyles.DETAILED.value,
        public=True,
        choices=marketplace_enums.MarketplaceCardStyles.choices,
        help_text="Default marketplace offering card style.",
    )


@dataclass(frozen=True)
class OfferingAccessSettings(
    SettingsGroup,
    slug="offering-access",
    fieldset="Marketplace visibility & access",
    prefix="",
):
    """Which offerings a user sees and may use."""

    anonymous_user_can_view_offerings: bool = setting(
        default=True,
        public=True,
        help_text="Allow anonymous users to see shared offerings in active, paused and archived states",
    )
    restricted_offering_visibility_mode: str = setting(
        default=marketplace_enums.OfferingVisibilityModes.SHOW_ALL.value,
        public=True,
        choices=OFFERING_VISIBILITY_CHOICES,
        help_text="Controls offering visibility for regular users. "
        "'show_all': Show all shared offerings (current behavior). "
        "'show_restricted_disabled': Show all but mark inaccessible as disabled. "
        "'hide_inaccessible': Hide offerings user cannot access. "
        "'require_membership': Hide all unless user belongs to an organization/project.",
    )
    enforce_user_consent_for_offerings: bool = setting(
        default=False,
        public=True,
        help_text="If True, users must have active consent to access offerings that have active Terms of Service.",
    )
    disabled_offering_types: tuple[str, ...] = setting(
        default=(),
        choices=OFFERING_TYPE_CHOICES,
        fieldset="Offerings & orders",
        help_text="List of offering types disabled for creation and selection.",
    )


@dataclass(frozen=True)
class TelemetrySettings(
    SettingsGroup,
    slug="telemetry",
    fieldset="Telemetry",
    prefix="TELEMETRY_",
):
    url: str = setting(
        default="https://telemetry.waldur.com/",
        help_text="URL for sending telemetry data.",
    )
    version: int = setting(
        default=1,
        help_text="Telemetry service version.",
    )
    deployment_id: str = setting(
        default="",
        help_text="Random identifier sent with telemetry so reports from one deployment "
        "can be grouped. Generated on the first report; clear it to rotate.",
    )


@dataclass(frozen=True)
class S3BrowserSettings(
    SettingsGroup,
    slug="s3-browser",
    fieldset="S3 bucket browser",
    prefix="S3_BROWSER_",
):
    """Here and not in s3_browser, whose package imports models."""

    allowed_endpoints: str = setting(
        default="",
        help_text="Hosts the S3 bucket browser may contact, one per line or comma "
        "separated, each optionally with :port. The endpoint comes from what a "
        "provider's site agent publishes, so nothing is contacted unless listed.",
    )
    verify_tls: bool = setting(
        default=True,
        help_text="Verify the TLS certificate of S3 gateways the bucket browser contacts.",
    )
    max_upload_size_mb: int = setting(
        default=50,
        help_text="Largest file the S3 bucket browser uploads through Waldur, in MB. Larger "
        "files are left to S3 clients, whose instructions the browser shows.",
    )


@dataclass(frozen=True)
class ServiceDeskSettings(
    SettingsGroup,
    slug="service-desk",
    fieldset="Service desk integration settings",
    prefix="WALDUR_SUPPORT_",
):
    """Of the service desk, which is above the marketplace; telemetry reads them."""

    enabled: bool = setting(
        default=True,
        public=True,
        help_text="Toggler for support plugin.",
    )
    active_backend_type: str = setting(
        default=marketplace_enums.SupportBackendType.BASIC.value,
        public=True,
        choices=SUPPORT_BACKEND_CHOICES,
        help_text="Type of support backend. Possible values: basic, atlassian, zammad, smax.",
    )
    display_request_type: bool = setting(
        default=True,
        public=True,
        help_text="Toggler for request type displaying",
    )
    issue_key_prefix: str = setting(
        default="WLD",
        kind=SettingKind.ISSUE_KEY_PREFIX,
        help_text="Prefix of ticket keys created by the built-in service desk, "
        "e.g. WLD in WLD-A1B2C3D4. Three to five capital latin letters. "
        "Keys of existing tickets are not rewritten.",
    )
    provider_routing_enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable automatic routing of tickets to provider helpdesks.",
    )
    issues_for_ssh_key_changes: bool = setting(
        key="ENABLE_ISSUES_FOR_USER_SSH_KEY_CHANGES",
        default=False,
        fieldset="SSH keys",
        help_text="If true, a support ticket is created when a user adds or removes an SSH public key.",
    )
