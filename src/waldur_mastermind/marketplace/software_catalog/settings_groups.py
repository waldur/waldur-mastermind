"""Runtime settings of software catalogs. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class SoftwareCatalogSettings(
    SettingsGroup,
    slug="software-catalogs",
    fieldset="Software catalog general",
    prefix="SOFTWARE_CATALOG_",
):
    update_existing_packages: bool = setting(
        default=True,
        help_text="Update existing packages during catalog refresh",
    )
    cleanup_enabled: bool = setting(
        default=True,
        help_text="Enable automatic cleanup of old catalog data",
    )
    retention_days: int = setting(
        default=90,
        help_text="Number of days to retain old catalog versions",
    )
    push_max_entries: int = setting(
        default=100000,
        help_text="Maximum number of entries in one software catalog push: packages, "
        "versions and targets of a pushed catalog, or items of an availability update",
    )
    push_max_catalogs: int = setting(
        default=20,
        help_text="Maximum number of pushed software catalogs an organization may own. "
        "A push that would create one more is refused; pushes into existing "
        "catalogs and staff pushes are not limited. 0 means no limit.",
    )


@dataclass(frozen=True)
class EessiCatalogSettings(
    SettingsGroup,
    slug="software-catalog-eessi",
    fieldset="Software catalog EESSI",
    prefix="SOFTWARE_CATALOG_EESSI_",
):
    update_enabled: bool = setting(
        default=False,
        help_text="Enable automated daily updates for EESSI software catalog",
    )
    version: str = setting(
        default="",
        help_text="EESSI catalog version to load (auto-detect if empty)",
    )
    api_url: str = setting(
        default="https://www.eessi.io/api_data/data/",
        help_text="Base URL for EESSI API data",
    )
    include_extensions: bool = setting(
        default=True,
        help_text="Include extension packages (Python, R packages, etc.) from EESSI",
    )


@dataclass(frozen=True)
class SpackCatalogSettings(
    SettingsGroup,
    slug="software-catalog-spack",
    fieldset="Software catalog Spack",
    prefix="SOFTWARE_CATALOG_SPACK_",
):
    update_enabled: bool = setting(
        default=False,
        help_text="Enable automated daily updates for Spack software catalog",
    )
    version: str = setting(
        default="",
        help_text="Spack catalog version to load (auto-detect if empty)",
    )
    data_url: str = setting(
        default="https://raw.githubusercontent.com/spack/packages.spack.io/refs/heads/gh-pages/data/repology.json",
        help_text="URL for Spack repology.json data",
    )
