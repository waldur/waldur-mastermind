"""Runtime settings of the SRAM integration. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class SramSettings(
    SettingsGroup,
    slug="sram",
    fieldset="SCIM Identity Provider",
    prefix="SRAM_",
):
    integration_enabled: bool = setting(
        default=False,
        public=True,
        help_text="Accept SCIM provisioning from SURF Research Access Management (SRAM) at "
        "/scim/v2/sram/. Also requires SCIM_INBOUND_ENABLED and a staff service-account "
        "token registered as the service's SCIM bearer token in SRAM.",
    )
    placeholder_role_template: str = setting(
        default="",
        help_text="Name of the organization role whose permissions SRAM placeholder roles "
        "copy. Empty gives placeholders no permissions. Placeholders are refreshed "
        "on the next push or by 'waldur sram_resync'.",
    )
