"""Runtime settings of the offering catalog. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.core.enums import UserAttributes


@dataclass(frozen=True)
class OfferingSettings(
    SettingsGroup,
    slug="offerings",
    fieldset="Offerings & orders",
    prefix="",
):
    show_offering_cover_image: bool = setting(
        default=False,
        public=True,
        fieldset="Marketplace visibility & access",
        help_text="Show offering cover image as a banner above the name on the offering page.",
    )
    allow_service_provider_offering_management: bool = setting(
        default=False,
        public=True,
        fieldset="Marketplace visibility & access",
        help_text="If true, service provider owners and managers can manage offering lifecycle (activate, pause, unpause, archive, draft, delete) without staff approval.",
    )
    thumbnail_size: str = setting(
        default="120x120",
        help_text="Size of the thumbnail to generate when screenshot is uploaded for an offering.",
    )
    enable_markdown_image_upload: bool = setting(
        default=False,
        public=True,
        help_text="Allow uploading images for embedding in offering markdown descriptions.",
    )
    markdown_image_max_size_mb: int = setting(
        default=5,
        help_text="Maximum size in megabytes for a markdown image upload.",
    )
    default_offering_user_attributes: tuple[str, ...] = setting(
        default=(
            UserAttributes.USERNAME.value,
            UserAttributes.FULL_NAME.value,
            UserAttributes.EMAIL.value,
        ),
        choices=UserAttributes.choices,
        fieldset="User profile settings",
        help_text="Default user attributes exposed to service providers (OfferingUser API) when no explicit config exists.",
    )
