"""Runtime settings of organizations, projects and SSH keys. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind
from waldur_core.media.validators import validate_notification_emails
from waldur_core.structure.enums import SshKeyTypes, Weekdays


@dataclass(frozen=True)
class ProjectSettings(
    SettingsGroup,
    slug="projects",
    fieldset="Project",
    prefix="PROJECT_",
):
    name_regex: str = setting(
        default="",
        public=True,
        help_text="Regular expression that a project name must fully match when creating or "
        "renaming a project. The whole name has to match the pattern. Leave empty to "
        "disable the check. Examples: '^.{1,32}$' limits the name to at most 32 "
        "characters; '^[A-Za-z0-9 _-]{1,32}$' also restricts it to letters, digits, "
        "spaces, underscores and hyphens; '^[A-Za-z].{0,31}$' additionally requires it "
        "to start with a letter.",
    )
    name_regex_error_message: str = setting(
        default="",
        public=True,
        help_text="Custom validation error shown when a project name does not match "
        "PROJECT_NAME_REGEX. Leave empty to use the default message.",
    )
    end_date_mandatory: bool = setting(
        default=False,
        help_text="If true, project end date field becomes mandatory when creating or updating projects.",
    )
    affiliation_required: bool = setting(
        key="AFFILIATION_REQUIRED_AT_PROJECT_CREATION",
        default=False,
        help_text="If true, the affiliation field is required when creating or updating projects.",
    )
    digest_enabled: bool = setting(
        key="ENABLE_PROJECT_DIGEST",
        default=False,
        public=True,
        fieldset="Project Digest",
        help_text="Enable project digest email notifications for organizations.",
    )


@dataclass(frozen=True)
class OrganizationSettings(
    SettingsGroup,
    slug="organizations",
    fieldset="Marketplace Branding",
    prefix="",
):
    """Which countries organizations are from, and how their VAT is calculated."""

    countries: tuple[str, ...] = setting(
        default=(
            "AL",
            "AT",
            "BA",
            "BE",
            "BG",
            "CH",
            "CY",
            "CZ",
            "DE",
            "DK",
            "EE",
            "ES",
            "EU",
            "FI",
            "FR",
            "GB",
            "GE",
            "GR",
            "HR",
            "HU",
            "IE",
            "IS",
            "IT",
            "LT",
            "LU",
            "LV",
            "MC",
            "MK",
            "MT",
            "NL",
            "NO",
            "PL",
            "PT",
            "RO",
            "RS",
            "SE",
            "SI",
            "SK",
            "UA",
        ),
        kind=SettingKind.COUNTRY_LIST,
        help_text="It is used in organization creation dialog in order to limit country choices to predefined set.",
    )
    vat_taxation_enabled: bool = setting(
        default=False,
        public=True,
        fieldset="VAT",
        help_text="Calculate invoice VAT from EU VAT rules and rates instead of the "
        "organization's default tax percent.",
    )


@dataclass(frozen=True)
class SshKeySettings(
    SettingsGroup,
    slug="ssh-keys",
    fieldset="SSH keys",
    prefix="SSH_KEY_",
):
    allowed_types: tuple[str, ...] = setting(
        default=(
            SshKeyTypes.ED25519.value,
            SshKeyTypes.ECDSA_NISTP256.value,
            SshKeyTypes.ECDSA_NISTP384.value,
            SshKeyTypes.ECDSA_NISTP521.value,
            SshKeyTypes.RSA.value,
            SshKeyTypes.SK_ED25519.value,
            SshKeyTypes.SK_ECDSA_NISTP256.value,
        ),
        public=True,
        choices=SshKeyTypes.choices,
        empty_allows_all=True,
        help_text="List of allowed SSH key types. Empty list means all types are allowed.",
    )
    min_rsa_key_size: int = setting(
        default=2048,
        public=True,
        help_text="Minimum allowed RSA key size in bits. Set to 0 to disable the check.",
    )


@dataclass(frozen=True)
class OperatorReportSettings(
    SettingsGroup,
    slug="operator-report",
    fieldset="Operator report",
    prefix="OPERATOR_REPORT_",
):
    emails: str = setting(
        default="",
        validator=validate_notification_emails,
        help_text="Comma-separated list of email addresses that receive the weekly "
        "operator report, a summary of the previous 7 days. The purchase "
        "orders section attaches the purchase order PDFs of offerings with "
        "include_purchase_orders_in_operator_report. Leave empty to send none. "
        "The structure.operator_report notification must also be enabled.",
    )
    day_of_week: str = setting(
        default=Weekdays.MONDAY.value,
        choices=Weekdays.choices,
        help_text="Day the operator report is sent, at 10:00 UTC.",
    )
    max_email_size_mb: int = setting(
        default=10,
        min_value=1,
        help_text="Largest operator report email, in megabytes, counting the encoded "
        "attachments. Attachments that do not fit go into further numbered "
        "emails; a file larger than about 70% of this is listed, not attached.",
    )
