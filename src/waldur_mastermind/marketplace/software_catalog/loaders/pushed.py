"""
Loader for software catalogs pushed through the API.

Staff, or a holder of ``SOFTWARE_CATALOG.PUSH`` on an offering, typically a
site agent publishing its cluster's software, push a whole catalog to
``push_catalog``. The validated payload is stored, and this loader
hands it to the common loading path instead of fetching from an upstream
source.
"""

import datetime
from typing import Any

from .base import (
    BaseCatalogLoader,
    CatalogData,
    PackageData,
    PackageWithVersions,
    TargetData,
    VersionData,
    VersionWithTargets,
)


class PushedCatalogLoader(BaseCatalogLoader):
    """Load a stored payload in the shape of the loader dataclasses."""

    def __init__(self, payload: dict[str, Any]):
        super().__init__(
            catalog_name=payload["name"],
            catalog_version=payload["version"],
            catalog_type=payload["catalog_type"],
        )
        self.payload = payload

    def fetch_catalog_data(self) -> CatalogData:
        packages = {}
        for package in self.payload["packages"]:
            versions = {}
            for version in package.get("versions", []):
                release_date = version.get("release_date")
                version_data = VersionData(
                    version=version["version"],
                    module_version=version.get("module_version", ""),
                    release_date=datetime.date.fromisoformat(release_date)
                    if release_date
                    else None,
                    dependencies=version.get("dependencies", []),
                    metadata=version.get("metadata", {}),
                )
                versions[version_data.storage_key] = VersionWithTargets(
                    version_data=version_data,
                    targets=[
                        TargetData(
                            target_type=target["target_type"],
                            target_name=target["target_name"],
                            target_subtype=target.get("target_subtype", ""),
                            location=target.get("location", ""),
                            metadata=target.get("metadata", {}),
                            gpu_architectures=target.get("gpu_architectures", []),
                        )
                        for target in version.get("targets", [])
                    ],
                )
            packages[package["name"]] = PackageWithVersions(
                package_data=PackageData(
                    name=package["name"],
                    description=package.get("description", ""),
                    homepage=package.get("homepage", ""),
                    categories=package.get("categories", []),
                    licenses=package.get("licenses", []),
                    maintainers=package.get("maintainers", []),
                    is_extension=package.get("is_extension", False),
                    parent_software_names=package.get("parent_software_names", []),
                ),
                versions=versions,
            )

        return CatalogData(
            name=self.payload["name"],
            version=self.payload["version"],
            catalog_type=self.payload["catalog_type"],
            source_url=self.payload.get("source_url", ""),
            description=self.payload.get("description", ""),
            metadata=self.payload.get("metadata", {}),
            packages=packages,
        )
