"""Runtime settings of the FreeIPA integration. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting
from waldur_core.configuration.rules import SettingKind


@dataclass(frozen=True)
class FreeIPASettings(
    SettingsGroup,
    slug="freeipa",
    fieldset="FreeIPA settings",
    prefix="FREEIPA_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Enable integration of identity provisioning in configured FreeIPA.",
    )
    username_prefix: str = setting(
        default="waldur_",
        public=True,
        kind=SettingKind.NON_EMPTY,
        help_text="Prefix to be appended to all usernames created in FreeIPA by Waldur. "
        "It marks which accounts are managed by Waldur, so it may not be empty.",
    )
    groupname_prefix: str = setting(
        default="waldur_",
        kind=SettingKind.NON_EMPTY,
        help_text="Prefix to be appended to all group names created in FreeIPA by Waldur. "
        "It marks which groups are managed by Waldur, so it may not be empty.",
    )
    blacklisted_usernames: tuple[str, ...] = setting(
        default=("root",),
        help_text="List of username that users are not allowed to select",
    )
    group_synchronization_enabled: bool = setting(
        default=True,
        help_text="Optionally disable creation of user groups in FreeIPA matching Waldur structure",
    )


@dataclass(frozen=True)
class FreeIPAConnectionSettings(
    SettingsGroup,
    slug="freeipa-connection",
    fieldset="FreeIPA settings",
    prefix="FREEIPA_",
):
    """Apart from the other settings, so that reading those does not decrypt the password."""

    hostname: str = setting(
        default="ipa.example.com",
        help_text="Hostname of FreeIPA server.",
    )
    username: str = setting(
        default="admin",
        help_text="Username of FreeIPA user with administrative privileges.",
    )
    password: str = setting(
        default="secret",
        secret=True,
        help_text="Password of FreeIPA user with administrative privileges",
    )
    verify_ssl: bool = setting(
        default=True,
        help_text="Validate TLS certificate of FreeIPA web interface / REST API",
    )
