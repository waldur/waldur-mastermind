"""Runtime settings of provider accounts. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class AccountSettings(
    SettingsGroup,
    slug="provider-accounts",
    fieldset="Marketplace visibility & access",
    prefix="",
):
    enforce_offering_user_profile_completeness: bool = setting(
        default=False,
        public=True,
        help_text="If True, service providers only see offering users whose profiles have "
        "all exposed attributes filled (per OfferingUserAttributeConfig).",
    )
    offering_user_stuck_after_hours: int = setting(
        default=24,
        help_text="Hours after which service providers are warned about an offering user "
        "that is still waiting to be created, validated or deleted, and about a "
        "site agent resource that has not been synced.",
    )
    enable_mock_service_account_backend: bool = setting(
        default=False,
        fieldset="Marketplace development",
        help_text="Enable mock returns for the service account service",
    )
    # Course accounts
    enable_mock_course_account_backend: bool = setting(
        default=False,
        fieldset="Marketplace development",
        help_text="Enable mock returns for the course account service",
    )
