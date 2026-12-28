"""Runtime settings of onboarding. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_core.media.validators import validate_notification_emails
from waldur_core.onboarding.enums import ValidationMethod

ONBOARDING_VALIDATION_CHOICES = [(value, value) for value in ValidationMethod.values]


@dataclass(frozen=True)
class OnboardingSettings(
    SettingsGroup,
    slug="onboarding",
    fieldset="Onboarding settings",
    prefix="ONBOARDING_",
):
    validation_methods: tuple[str, ...] = setting(
        default=(),
        public=True,
        choices=ONBOARDING_VALIDATION_CHOICES,
        help_text="List of automatic validation methods available for this portal.",
    )
    verification_expiry_hours: int = setting(
        default=48,
        help_text="Number of hours after which onboarding verifications expire.",
    )
    notification_emails: str = setting(
        default="",
        validator=validate_notification_emails,
        help_text="Comma-separated list of email addresses that are told when a user "
        "submits an onboarding justification for manual review, and when an "
        "organization is created after passing automatic validation without "
        "review. The emails link to the relevant page and carry no details of "
        "the applicant or the organization. Leave empty to send none. The "
        "onboarding.justification_submitted and "
        "onboarding.customer_created_automatically notifications must also be "
        "enabled, as new notifications are disabled by default.",
    )


@dataclass(frozen=True)
class BusinessRegisterSettings(
    SettingsGroup,
    slug="business-registers",
    fieldset="Onboarding settings",
    prefix="ONBOARDING_",
):
    """Registers that confirm a company: Estonia (Ariregister), Austria (WirtschaftsCompass), Sweden (Bolagsverket), Norway (Brreg) and Dun & Bradstreet."""

    ariregister_base_url: str = setting(
        default="https://demo-ariregxmlv6.rik.ee/",
        kind=SettingKind.URL,
        help_text="Base URL for Estonian Äriregister API endpoint.",
    )
    ariregister_username: str = setting(
        default="",
        help_text="Username for Estonian Äriregister API authentication.",
    )
    ariregister_password: str = setting(
        default="",
        secret=True,
        help_text="Password for Estonian Äriregister API authentication.",
    )
    ariregister_timeout: int = setting(
        default=30,
        help_text="Timeout in seconds for Estonian Äriregister API requests.",
    )
    wico_api_url: str = setting(
        default="https://api.wirtschaftscompass.at/",
        kind=SettingKind.URL,
        help_text="WirtschaftsCompass API server URL",
    )
    wico_token: str = setting(
        default="",
        secret=True,
        help_text="WirtschaftsCompass API token",
    )
    bolagsverket_api_url: str = setting(
        default="https://gw-accept2.api.bolagsverket.se/",
        kind=SettingKind.URL,
        help_text="Sweden Business Register API server URL",
    )
    bolagsverket_token_api_url: str = setting(
        default="https://portal-accept2.api.bolagsverket.se/",
        kind=SettingKind.URL,
        help_text="Bolagsverket OAuth2 token server base URL",
    )
    bolagsverket_client_id: str = setting(
        default="",
        help_text="Sweden Business Register API client identifier",
    )
    bolagsverket_client_secret: str = setting(
        default="",
        secret=True,
        help_text="Sweden Business Register API client secret",
    )
    breg_api_url: str = setting(
        default="https://data.brreg.no/",
        kind=SettingKind.URL,
        help_text="Norway Business Register API server URL",
    )
    dnb_api_url: str = setting(
        default="https://sandbox-api.bisnode.com/credit-data-companies/v2",
        kind=SettingKind.URL,
        help_text="Dun & Bradstreet (Bisnode) Credit Data API base URL",
    )
    dnb_rts_api_url: str = setting(
        default="https://sandbox-api.bisnode.com/nordic-rts/v1",
        kind=SettingKind.URL,
        help_text="Dun & Bradstreet (Bisnode) Nordic Right to Sign API base URL",
    )
    dnb_token_url: str = setting(
        default="https://login.bisnode.com/as/token.oauth2",
        kind=SettingKind.URL,
        help_text="Dun & Bradstreet OAuth2 token endpoint URL",
    )
    dnb_client_id: str = setting(
        default="",
        help_text="Dun & Bradstreet API client identifier",
    )
    dnb_client_secret: str = setting(
        default="",
        secret=True,
        help_text="Dun & Bradstreet API client secret",
    )
