"""
Base catalog loader framework for unified software catalog system.

Provides abstract base classes and common functionality for loading
different types of software catalogs (EESSI, Spack, conda-forge, etc.).
"""

import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any

import psutil
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from waldur_mastermind.marketplace.software_catalog.models import (
    SoftwareCatalog,
    SoftwarePackage,
    SoftwareTarget,
    SoftwareVersion,
)


@dataclass
class PackageData:
    """Data class for package information during loading."""

    name: str
    description: str = ""
    homepage: str = ""
    categories: list[str] = None
    licenses: list[str] = None
    maintainers: list[str] = None
    is_extension: bool = False
    parent_software_names: list[str] = None

    def __post_init__(self):
        if self.categories is None:
            self.categories = []
        if self.licenses is None:
            self.licenses = []
        if self.maintainers is None:
            self.maintainers = []
        if self.parent_software_names is None:
            self.parent_software_names = []


@dataclass
class VersionData:
    """Data class for version information during loading."""

    version: str
    module_version: str = ""
    release_date: datetime | None = None
    dependencies: list[str] = None
    metadata: dict[str, Any] = None

    def __post_init__(self):
        if self.dependencies is None:
            self.dependencies = []
        if self.metadata is None:
            self.metadata = {}

    @property
    def storage_key(self) -> str:
        """Unique key for version dicts and sync operations."""
        return self.module_version or self.version


def get_version_storage_key(version: SoftwareVersion) -> str:
    """Return the storage key for an existing SoftwareVersion row."""
    return version.module_version or version.version


def fetch_versions_by_storage_keys(
    package: SoftwarePackage, version_keys: set[str] | list[str]
) -> dict[str, SoftwareVersion]:
    """Fetch package versions matching loader storage keys in a single query."""
    if not version_keys:
        return {}

    return {
        get_version_storage_key(version): version
        for version in SoftwareVersion.objects.filter(package=package).filter(
            Q(module_version__in=version_keys)
            | Q(module_version="", version__in=version_keys)
        )
    }


def apply_changes(instance, values: dict[str, Any]) -> bool:
    """Set the given field values on an instance; return whether any changed."""
    changed = False
    for field_name, value in values.items():
        if getattr(instance, field_name) != value:
            setattr(instance, field_name, value)
            changed = True
    return changed


def merge_extensions_by_name(
    packages_data: dict[str, "PackageWithVersions"],
) -> list[tuple[str, "PackageWithVersions"]]:
    """The extension packages of a load, one entry per package name.

    EESSI lists an extension once per ecosystem, so ``arrow`` comes both as a
    Python and as an R extension, and both are stored in one row. Loaded one
    after the other, each sync would delete the versions of the other; merged,
    the row keeps the versions and parents of both.
    """
    merged: dict[str, PackageWithVersions] = {}
    keys: dict[str, str] = {}
    for key, package in packages_data.items():
        data = package.package_data
        if not data.is_extension:
            continue
        existing = merged.get(data.name)
        if existing is None:
            keys[data.name] = key
            merged[data.name] = PackageWithVersions(
                package_data=replace(
                    data, parent_software_names=list(data.parent_software_names)
                ),
                versions=dict(package.versions),
            )
            continue
        parents = existing.package_data.parent_software_names
        parents.extend(
            name for name in data.parent_software_names if name not in parents
        )
        existing.versions.update(package.versions)
    return [(keys[name], package) for name, package in merged.items()]


PACKAGE_CONTENT_FIELDS = (
    "description",
    "homepage",
    "categories",
    "licenses",
    "maintainers",
    "is_extension",
)
VERSION_CONTENT_FIELDS = (
    "version",
    "module_version",
    "release_date",
    "dependencies",
    "metadata",
)
TARGET_CONTENT_FIELDS = ("location", "metadata", "gpu_architectures")


@dataclass
class TargetData:
    """Data class for target information during loading."""

    target_type: str
    target_name: str
    target_subtype: str = ""
    location: str = ""
    metadata: dict[str, Any] = None
    gpu_architectures: list[str] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}
        if self.gpu_architectures is None:
            self.gpu_architectures = []
        # Ensure location is never None to avoid database constraint violations
        if self.location is None:
            self.location = ""


@dataclass
class CatalogData:
    """Complete catalog data structure."""

    name: str
    version: str
    catalog_type: str
    source_url: str = ""
    description: str = ""
    metadata: dict[str, Any] = None
    packages: dict[str, "PackageWithVersions"] = None

    def __post_init__(self):
        if self.metadata is None:
            self.metadata = {}
        if self.packages is None:
            self.packages = {}


@dataclass
class PackageWithVersions:
    """Package data with its versions and targets."""

    package_data: PackageData
    versions: dict[str, "VersionWithTargets"] = None

    def __post_init__(self):
        if self.versions is None:
            self.versions = {}


@dataclass
class VersionWithTargets:
    """Version data with its targets."""

    version_data: VersionData
    targets: list[TargetData] = None

    def __post_init__(self):
        if self.targets is None:
            self.targets = []


class BaseCatalogLoader(ABC):
    """
    Abstract base class for catalog loaders.

    Defines the interface and common functionality for loading
    different types of software catalogs.
    """

    def __init__(self, catalog_name: str, catalog_version: str, catalog_type: str):
        self.catalog_name = catalog_name
        self.catalog_version = catalog_version
        self.catalog_type = catalog_type
        self.logger = logging.getLogger(f"{__name__}.{self.__class__.__name__}")

    def _log_memory_usage(self, stage: str):
        """Log current memory usage for monitoring large dataset processing."""
        try:
            process = psutil.Process()
            memory_info = process.memory_info()
            memory_mb = memory_info.rss / 1024 / 1024  # Convert to MB
            self.logger.info(f"Memory usage at {stage}: {memory_mb:.1f} MB")
        except Exception as e:
            self.logger.debug(f"Could not get memory usage: {e}")

    @abstractmethod
    def fetch_catalog_data(self) -> CatalogData:
        """
        Fetch raw catalog data from source.

        Returns:
            CatalogData: Complete catalog data structure

        Raises:
            CatalogLoadError: If data fetching fails
        """
        pass

    def load_catalog(
        self,
        update_existing: bool = True,
        dry_run: bool = False,
        catalog: "SoftwareCatalog | None" = None,
        sync: bool = False,
    ) -> dict[str, int]:
        """
        Load catalog data into database.

        Args:
            update_existing: Whether to update existing packages
            dry_run: If True, don't save changes to database
            catalog: Optional pre-fetched SoftwareCatalog instance.
                     When provided (task path), used directly — no DB lookup.
                     When None (management command path), looked up or created.
            sync: If True, delete DB records not present in the incoming data.
                  Useful for cleaning up stale versions/packages after filtering.

        Returns:
            Dict with statistics (packages_created, versions_created, etc.)
        """
        self.logger.info(f"Loading catalog {self.catalog_name} {self.catalog_version}")
        self._log_memory_usage("start")

        try:
            # Fetch catalog data
            catalog_data = self.fetch_catalog_data()
            self._log_memory_usage("after data fetch")

            # Load into database
            stats = self._load_to_database(
                catalog_data, update_existing, dry_run, catalog=catalog, sync=sync
            )
            self._log_memory_usage("after database load")

            if not dry_run:
                self.logger.info(f"Successfully loaded catalog: {stats}")
            else:
                self.logger.info(f"Dry run completed: {stats}")

            return stats

        except Exception as e:
            self.logger.error(f"Failed to load catalog {self.catalog_name}: {e}")
            raise CatalogLoadError(f"Catalog loading failed: {e}") from e

    def _load_to_database(
        self,
        catalog_data: CatalogData,
        update_existing: bool,
        dry_run: bool,
        catalog: "SoftwareCatalog | None" = None,
        sync: bool = False,
    ) -> dict[str, int]:
        """Load catalog data to database models.

        Args:
            catalog_data: Parsed catalog data structure.
            update_existing: Whether to update existing packages.
            dry_run: If True, don't save changes to database.
            catalog: Optional pre-fetched SoftwareCatalog instance.
                     When provided (task path), used directly.
                     When None (management command path), looked up or created.
            sync: If True, delete stale DB records not in incoming data.
        """
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "targets_created": 0,
            "packages_deleted": 0,
            "versions_deleted": 0,
            "targets_deleted": 0,
        }

        if dry_run:
            # Calculate what would be done
            stats["packages_created"] = len(catalog_data.packages)
            stats["versions_created"] = sum(
                len(pkg.versions) for pkg in catalog_data.packages.values()
            )
            stats["targets_created"] = sum(
                len(ver.targets)
                for pkg in catalog_data.packages.values()
                for ver in pkg.versions.values()
            )
            return stats

        with transaction.atomic():
            if catalog is not None:
                # Task path: catalog already resolved, update metadata fields
                catalog.version = catalog_data.version
                catalog.last_successful_update = timezone.now()
                if update_existing:
                    catalog.source_url = catalog_data.source_url
                    catalog.description = catalog_data.description
                    catalog.metadata = catalog_data.metadata
                catalog.save()
            else:
                # Upstream catalogs have no owner; an organization's pushed
                # catalog of the same name is never written.
                catalog = SoftwareCatalog.objects.filter(
                    name=catalog_data.name,
                    catalog_type=catalog_data.catalog_type,
                    version=catalog_data.version,
                    owner=None,
                ).first()

                if catalog is None:
                    catalog = SoftwareCatalog.objects.create(
                        name=catalog_data.name,
                        catalog_type=catalog_data.catalog_type,
                        version=catalog_data.version,
                        source_url=catalog_data.source_url,
                        description=catalog_data.description,
                        metadata=catalog_data.metadata,
                        last_successful_update=timezone.now(),
                    )
                else:
                    catalog.last_successful_update = timezone.now()
                    # Upstream content now: a push must not overwrite it. Only
                    # catalogs with no owner are looked up, so no organization's.
                    catalog.pushed = False
                    if update_existing:
                        catalog.source_url = catalog_data.source_url
                        catalog.description = catalog_data.description
                        catalog.metadata = catalog_data.metadata
                    catalog.save()

            # Process packages
            stats.update(
                self._process_packages(
                    catalog, catalog_data.packages, update_existing, sync=sync
                )
            )

        return stats

    def _process_packages(
        self,
        catalog: SoftwareCatalog,
        packages_data: dict[str, PackageWithVersions],
        update_existing: bool,
        sync: bool = False,
    ) -> dict[str, int]:
        """Process packages and their versions/targets."""
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
            "packages_deleted": 0,
        }

        # Track parent packages for extensions
        parent_packages = {}

        # Count main and extension packages
        main_packages = [
            pkg for pkg in packages_data.values() if not pkg.package_data.is_extension
        ]
        extension_packages = [
            pkg for pkg in packages_data.values() if pkg.package_data.is_extension
        ]

        total_main = len(main_packages)
        total_extensions = len(extension_packages)
        self.logger.info(
            f"Starting database operations: {total_main} main packages, {total_extensions} extensions"
        )
        self._log_memory_usage("before main packages")

        # First pass: create main packages in batches
        self.logger.info("Processing main packages...")
        main_stats = self._process_main_packages_bulk(
            catalog, packages_data, update_existing, total_main, sync=sync
        )
        parent_packages.update(main_stats["parent_packages"])
        stats["packages_created"] += main_stats["packages_created"]
        stats["packages_updated"] += main_stats["packages_updated"]
        stats["versions_created"] += main_stats["versions_created"]
        stats["versions_deleted"] += main_stats.get("versions_deleted", 0)
        stats["targets_created"] += main_stats["targets_created"]
        stats["targets_deleted"] += main_stats.get("targets_deleted", 0)

        self.logger.info(
            f"Completed main packages. Created {stats['packages_created']} packages, {stats['versions_created']} versions, {stats['targets_created']} targets"
        )
        self._log_memory_usage("after main packages")

        # Second pass: create extension packages in batches
        if total_extensions > 0:
            self.logger.info("Processing extension packages...")
            self._log_memory_usage("before extensions")
            extension_stats = self._process_extensions_bulk(
                catalog,
                packages_data,
                parent_packages,
                update_existing,
                total_extensions,
                sync=sync,
            )
            stats["packages_created"] += extension_stats["packages_created"]
            stats["packages_updated"] += extension_stats["packages_updated"]
            stats["versions_created"] += extension_stats["versions_created"]
            stats["versions_deleted"] += extension_stats.get("versions_deleted", 0)
            stats["targets_created"] += extension_stats["targets_created"]
            stats["targets_deleted"] += extension_stats.get("targets_deleted", 0)
            self._log_memory_usage("after extensions")

        # Sync: delete packages not in incoming data
        if sync:
            incoming_package_names = {
                pkg.package_data.name for pkg in packages_data.values()
            }
            stale_packages = SoftwarePackage.objects.filter(catalog=catalog).exclude(
                name__in=incoming_package_names
            )
            stale_count = stale_packages.count()
            if stale_count > 0:
                self.logger.info(
                    f"Sync: deleting {stale_count} stale packages from catalog"
                )
                stale_packages.delete()
                stats["packages_deleted"] += stale_count

        return stats

    def _process_main_packages_bulk(
        self,
        catalog: SoftwareCatalog,
        packages_data: dict[str, PackageWithVersions],
        update_existing: bool,
        total_main: int,
        sync: bool = False,
    ) -> dict[str, any]:
        """Process main packages in optimized batches."""
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
            "parent_packages": {},
        }

        batch_size = 25  # Smaller batches for main packages as they have more versions
        main_batch = []
        processed_main = 0

        for package_name, package_with_versions in packages_data.items():
            package_data = package_with_versions.package_data

            if package_data.is_extension:
                continue  # Skip extensions

            processed_main += 1
            main_batch.append((package_name, package_with_versions))

            # Process batch when full or at end
            if len(main_batch) >= batch_size or processed_main == total_main:
                batch_stats = self._process_main_batch(
                    catalog, main_batch, update_existing, sync=sync
                )
                stats["packages_created"] += batch_stats["packages_created"]
                stats["packages_updated"] += batch_stats["packages_updated"]
                stats["versions_created"] += batch_stats["versions_created"]
                stats["versions_deleted"] += batch_stats.get("versions_deleted", 0)
                stats["targets_created"] += batch_stats["targets_created"]
                stats["targets_deleted"] += batch_stats.get("targets_deleted", 0)
                stats["parent_packages"].update(batch_stats["parent_packages"])

                self.logger.info(
                    f"Database: processed {processed_main}/{total_main} main packages"
                )
                main_batch.clear()

        return stats

    def _process_main_batch(
        self,
        catalog: SoftwareCatalog,
        main_batch: list,
        update_existing: bool,
        sync: bool = False,
    ) -> dict[str, any]:
        """Process a batch of main packages efficiently."""
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
            "parent_packages": {},
        }

        # Prepare bulk data
        packages_to_create = []
        package_names_in_batch = []

        for package_name, package_with_versions in main_batch:
            package_data = package_with_versions.package_data
            package_names_in_batch.append(package_name)
            packages_to_create.append(
                SoftwarePackage(
                    catalog=catalog,
                    name=package_data.name,
                    description=package_data.description,
                    homepage=package_data.homepage,
                    categories=package_data.categories,
                    licenses=package_data.licenses,
                    maintainers=package_data.maintainers,
                    is_extension=package_data.is_extension,
                )
            )

        stats["packages_created"], stats["packages_updated"] = (
            self._create_or_update_packages(
                catalog, packages_to_create, package_names_in_batch, update_existing
            )
        )

        # Get all packages (existing + newly created) for version processing and parent tracking
        all_packages = {
            pkg.name: pkg
            for pkg in SoftwarePackage.objects.filter(
                catalog=catalog, name__in=package_names_in_batch
            )
        }

        # Update parent packages mapping and process versions
        for package_name, package_with_versions in main_batch:
            package = all_packages.get(package_name)
            if package:
                stats["parent_packages"][package_name] = package
                version_stats = self._process_versions_bulk(
                    package,
                    package_with_versions.versions,
                    sync=sync,
                    update_existing=update_existing,
                )
                stats["versions_created"] += version_stats["versions_created"]
                stats["versions_deleted"] += version_stats.get("versions_deleted", 0)
                stats["targets_created"] += version_stats["targets_created"]
                stats["targets_deleted"] += version_stats.get("targets_deleted", 0)

        return stats

    def _process_extensions_bulk(
        self,
        catalog: SoftwareCatalog,
        packages_data: dict[str, PackageWithVersions],
        parent_packages: dict[str, SoftwarePackage],
        update_existing: bool,
        total_extensions: int,
        sync: bool = False,
    ) -> dict[str, int]:
        """Process extension packages in optimized batches."""
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
        }

        batch_size = 50  # Process extensions in batches
        extension_batch = []
        processed_extensions = 0
        top_level_names = {
            pkg.package_data.name
            for pkg in packages_data.values()
            if not pkg.package_data.is_extension
        }

        extensions = merge_extensions_by_name(packages_data)
        total_extensions = len(extensions)
        for package_name, package_with_versions in extensions:
            processed_extensions += 1
            extension_batch.append((package_name, package_with_versions))

            # Process batch when full or at end
            if (
                len(extension_batch) >= batch_size
                or processed_extensions == total_extensions
            ):
                batch_stats = self._process_extension_batch(
                    catalog,
                    extension_batch,
                    parent_packages,
                    update_existing,
                    sync=sync,
                    top_level_names=top_level_names,
                )
                stats["packages_created"] += batch_stats["packages_created"]
                stats["packages_updated"] += batch_stats["packages_updated"]
                stats["versions_created"] += batch_stats["versions_created"]
                stats["versions_deleted"] += batch_stats.get("versions_deleted", 0)
                stats["targets_created"] += batch_stats["targets_created"]
                stats["targets_deleted"] += batch_stats.get("targets_deleted", 0)

                self.logger.info(
                    f"Database: processed {processed_extensions}/{total_extensions} extension packages"
                )
                extension_batch.clear()

        return stats

    def _process_extension_batch(
        self,
        catalog: SoftwareCatalog,
        extension_batch: list,
        parent_packages: dict[str, SoftwarePackage],
        update_existing: bool,
        sync: bool = False,
        top_level_names: set[str] = frozenset(),
    ) -> dict[str, int]:
        """Process a batch of extension packages efficiently.

        An extension named like a top-level package of the same load (EESSI
        lists Cython both as a module and as an extension of Python) shares
        its row: it adds parents but leaves the content and versions to the
        top-level package. Its versions would otherwise be deleted by the
        top-level sync and the module versions by its own.
        """
        stats = {
            "packages_created": 0,
            "packages_updated": 0,
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
        }

        # Prepare bulk data with validation
        packages_to_create = []
        package_names_in_batch = []
        valid_extensions = []

        # Collect all required parent package names for this batch
        required_parents = set()
        extension_parent_mapping = {}
        for package_name, package_with_versions in extension_batch:
            package_data = package_with_versions.package_data
            for parent_name in package_data.parent_software_names:
                required_parents.add(parent_name)

        # Find any missing parent packages in batch
        missing_parents = required_parents - set(parent_packages.keys())
        if missing_parents:
            # Try to find them in the database (might be from previous runs)
            additional_parents = {
                pkg.name: pkg
                for pkg in SoftwarePackage.objects.filter(
                    catalog=catalog, name__in=list(missing_parents), is_extension=False
                )
            }
            parent_packages.update(additional_parents)
            still_missing = missing_parents - set(additional_parents.keys())
            if still_missing:
                self.logger.warning(
                    f"Missing parent packages for batch: {list(still_missing)}"
                )

        for package_name, package_with_versions in extension_batch:
            package_data = package_with_versions.package_data
            # Use actual package name for DB operations, not the dict key
            # which may be prefixed (e.g. "component:adwaita-icon-theme")
            actual_name = package_data.name

            # Resolve parent packages for this extension
            parent_objs = []
            for parent_name in package_data.parent_software_names:
                parent_obj = parent_packages.get(parent_name)
                if parent_obj:
                    parent_objs.append(parent_obj)
                else:
                    self.logger.warning(
                        f"Parent package {parent_name} not found for extension {actual_name}"
                    )

            if not parent_objs:
                self.logger.warning(
                    f"No parent packages found for extension {actual_name}"
                )
                continue

            package_names_in_batch.append(actual_name)
            valid_extensions.append((actual_name, package_with_versions))
            extension_parent_mapping[actual_name] = parent_objs
            packages_to_create.append(
                SoftwarePackage(
                    catalog=catalog,
                    name=actual_name,
                    description=package_data.description,
                    homepage=package_data.homepage,
                    categories=package_data.categories,
                    licenses=package_data.licenses,
                    maintainers=package_data.maintainers,
                    is_extension=package_data.is_extension,
                )
            )

        if not package_names_in_batch:
            return stats  # No valid packages to process

        stats["packages_created"], stats["packages_updated"] = (
            self._create_or_update_packages(
                catalog,
                [pkg for pkg in packages_to_create if pkg.name not in top_level_names],
                package_names_in_batch,
                update_existing,
            )
        )

        # Get all packages (existing + newly created) for version processing
        all_packages = {
            pkg.name: pkg
            for pkg in SoftwarePackage.objects.filter(
                catalog=catalog, name__in=package_names_in_batch
            )
        }

        # Set M2M parent relationships and process versions
        for actual_name, package_with_versions in valid_extensions:
            package = all_packages.get(actual_name)
            if package:
                parent_objs = extension_parent_mapping.get(actual_name, [])
                if parent_objs:
                    package.parent_softwares.set(parent_objs)
                if actual_name in top_level_names:
                    continue
                version_stats = self._process_versions_bulk(
                    package,
                    package_with_versions.versions,
                    sync=sync,
                    update_existing=update_existing,
                )
                stats["versions_created"] += version_stats["versions_created"]
                stats["versions_deleted"] += version_stats.get("versions_deleted", 0)
                stats["targets_created"] += version_stats["targets_created"]
                stats["targets_deleted"] += version_stats.get("targets_deleted", 0)

        return stats

    def _create_or_update_packages(
        self,
        catalog: SoftwareCatalog,
        incoming: list[SoftwarePackage],
        package_names: list[str],
        update_existing: bool,
    ) -> tuple[int, int]:
        """Create missing packages and, if asked, update changed ones.

        Returns the number of packages created and updated.
        """
        existing_packages = {
            pkg.name: pkg
            for pkg in SoftwarePackage.objects.filter(
                catalog=catalog, name__in=package_names
            )
        }

        new_packages = [pkg for pkg in incoming if pkg.name not in existing_packages]
        created = 0
        if new_packages:
            created = len(
                SoftwarePackage.objects.bulk_create(new_packages, ignore_conflicts=True)
            )

        changed_packages = []
        if update_existing:
            for pkg in incoming:
                existing = existing_packages.get(pkg.name)
                if existing and apply_changes(
                    existing,
                    {field: getattr(pkg, field) for field in PACKAGE_CONTENT_FIELDS},
                ):
                    changed_packages.append(existing)
            if changed_packages:
                SoftwarePackage.objects.bulk_update(
                    changed_packages, PACKAGE_CONTENT_FIELDS
                )

        return created, len(changed_packages)

    def _process_versions_bulk(
        self,
        package: SoftwarePackage,
        versions_data: dict[str, VersionWithTargets],
        sync: bool = False,
        update_existing: bool = False,
    ) -> dict[str, int]:
        """Process versions and targets with bulk operations.

        With ``update_existing``, versions and targets already stored get the
        incoming content. With ``sync``, versions of the package and targets of
        the incoming versions that are absent from the data are deleted.
        """
        stats = {
            "versions_created": 0,
            "versions_deleted": 0,
            "targets_created": 0,
            "targets_deleted": 0,
        }

        version_key_set = set(versions_data.keys())

        if versions_data:
            all_versions = fetch_versions_by_storage_keys(package, version_key_set)
            stats["versions_created"] = self._create_or_update_versions(
                package, versions_data, all_versions, update_existing
            )
            stats["targets_created"], stats["targets_deleted"] = self._process_targets(
                versions_data, all_versions, update_existing, sync
            )

        # Sync: delete versions not in incoming data
        if sync:
            _, deleted = (
                SoftwareVersion.objects.filter(package=package)
                .exclude(
                    Q(module_version__in=version_key_set)
                    | Q(module_version="", version__in=version_key_set)
                )
                .delete()
            )
            # Not the total, which counts the targets and installation state
            # deleted with the versions.
            stats["versions_deleted"] += deleted.get(SoftwareVersion._meta.label, 0)

        return stats

    def _create_or_update_versions(
        self,
        package: SoftwarePackage,
        versions_data: dict[str, VersionWithTargets],
        all_versions: dict[str, SoftwareVersion],
        update_existing: bool,
    ) -> int:
        """Create missing versions, update changed ones if asked.

        ``all_versions`` is completed in place with the created versions.
        Returns the number of versions created.
        """
        versions_to_create = []
        versions_to_update = []
        for version_key, version_with_targets in versions_data.items():
            version_data = version_with_targets.version_data
            # Built from the fields bulk_update writes, so a changed value
            # is always saved.
            values = {
                field: getattr(version_data, field) for field in VERSION_CONTENT_FIELDS
            }
            existing = all_versions.get(version_key)
            if existing is None:
                versions_to_create.append(SoftwareVersion(package=package, **values))
            elif update_existing and apply_changes(existing, values):
                versions_to_update.append(existing)

        if versions_to_update:
            SoftwareVersion.objects.bulk_update(
                versions_to_update, VERSION_CONTENT_FIELDS
            )

        if not versions_to_create:
            return 0

        created_versions = SoftwareVersion.objects.bulk_create(
            versions_to_create, ignore_conflicts=True
        )
        missing_keys = {key for key in versions_data if key not in all_versions}
        all_versions.update(fetch_versions_by_storage_keys(package, missing_keys))
        return len(created_versions)

    def _process_targets(
        self,
        versions_data: dict[str, VersionWithTargets],
        all_versions: dict[str, SoftwareVersion],
        update_existing: bool,
        sync: bool,
    ) -> tuple[int, int]:
        """Create, update and (with ``sync``) delete the targets of the versions.

        Returns the number of targets created and deleted.
        """
        version_ids = [version.id for version in all_versions.values()]
        existing_targets = {
            (
                target.version_id,
                target.target_type,
                target.target_name,
                target.target_subtype,
            ): target
            for target in SoftwareTarget.objects.filter(version_id__in=version_ids)
        }

        targets_to_create = []
        targets_to_update = []
        incoming_keys = set()
        for version_key, version_with_targets in versions_data.items():
            version_obj = all_versions.get(version_key)
            if not version_obj:
                continue
            for target_data in version_with_targets.targets:
                key = (
                    version_obj.id,
                    target_data.target_type,
                    target_data.target_name,
                    target_data.target_subtype,
                )
                incoming_keys.add(key)
                values = {
                    field: getattr(target_data, field)
                    for field in TARGET_CONTENT_FIELDS
                }
                # Ensure location is not None (database constraint)
                values["location"] = values["location"] or ""
                existing = existing_targets.get(key)
                if existing is None:
                    targets_to_create.append(
                        SoftwareTarget(
                            version=version_obj,
                            target_type=target_data.target_type,
                            target_name=target_data.target_name,
                            target_subtype=target_data.target_subtype,
                            **values,
                        )
                    )
                elif update_existing and apply_changes(existing, values):
                    targets_to_update.append(existing)

        created = 0
        if targets_to_create:
            created = len(
                SoftwareTarget.objects.bulk_create(
                    targets_to_create, ignore_conflicts=True
                )
            )
        if targets_to_update:
            SoftwareTarget.objects.bulk_update(targets_to_update, TARGET_CONTENT_FIELDS)

        deleted = 0
        if sync:
            stale_ids = [
                target.id
                for key, target in existing_targets.items()
                if key not in incoming_keys
            ]
            if stale_ids:
                deleted, _ = SoftwareTarget.objects.filter(id__in=stale_ids).delete()

        return created, deleted

    def _create_or_update_package(
        self,
        catalog: SoftwareCatalog,
        package_data: PackageData,
        parent_packages: list[SoftwarePackage] | None,
        update_existing: bool,
    ) -> tuple[SoftwarePackage, bool]:
        """Create or update a software package."""
        defaults = {
            "description": package_data.description,
            "homepage": package_data.homepage,
            "categories": package_data.categories,
            "licenses": package_data.licenses,
            "maintainers": package_data.maintainers,
            "is_extension": package_data.is_extension,
        }

        package, created = SoftwarePackage.objects.get_or_create(
            catalog=catalog, name=package_data.name, defaults=defaults
        )

        if not created and update_existing:
            for field, value in defaults.items():
                setattr(package, field, value)
            package.save()

        if parent_packages:
            package.parent_softwares.set(parent_packages)

        return package, created


class CatalogLoadError(Exception):
    """Exception raised when catalog loading fails."""

    pass
