import logging
import uuid as uuid_mod
from datetime import timedelta

from celery import shared_task
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from waldur_core.configuration import config
from waldur_mastermind.marketplace.software_catalog.loaders.eessi import (
    EESSI_METADATA_MARKERS,
    EESSICatalogLoader,
)
from waldur_mastermind.marketplace.software_catalog.loaders.spack import (
    SpackCatalogLoader,
)

from . import models, push

logger = logging.getLogger(__name__)


@shared_task(name="marketplace.update_software_catalogs")
def update_software_catalogs():
    """
    Daily task to update all enabled software catalogs.

    Updates EESSI, Spack, and other configured catalogs independently.
    Each catalog is processed in isolation - if one fails, others continue.
    """
    logger.info("Starting software catalogs update")

    results = {}

    catalog_configs = _get_catalog_configs()

    # Process each catalog independently with full exception isolation
    for catalog_config in catalog_configs:
        catalog_name = catalog_config["name"]

        try:
            # Check if catalog is enabled
            enabled = getattr(config, catalog_config["enabled_setting"], False)
            if not enabled:
                logger.info(f"{catalog_name} catalog update is disabled via settings")
                results[catalog_name.lower()] = {
                    "status": "skipped",
                    "reason": "disabled",
                }
                continue

            # Validate configuration before proceeding
            validation_errors = _validate_catalog_config(catalog_config)
            if validation_errors:
                raise Exception(
                    f"Configuration validation failed: {', '.join(validation_errors)}"
                )

            logger.info(f"Updating {catalog_name} catalog")

            source_catalogs = models.SoftwareCatalog.objects.filter(
                _source_catalogs_q(catalog_config)
            )
            existing_catalogs = list(source_catalogs.filter(auto_update_enabled=True))
            if not existing_catalogs:
                results[catalog_name.lower()] = {
                    "status": "skipped",
                    "reason": "auto_update_disabled"
                    if source_catalogs.exists()
                    else "no_existing_catalog",
                }
                continue

            updated_catalogs = []
            for existing_catalog in existing_catalogs:
                try:
                    loader_kwargs = dict(catalog_config["loader_kwargs"])
                    loader_kwargs["catalog_version"] = existing_catalog.version
                    loader = catalog_config["loader_class"](**loader_kwargs)
                except Exception as loader_error:
                    raise Exception(
                        f"Failed to initialize {catalog_name} loader for version "
                        f"{existing_catalog.version}: {loader_error}"
                    ) from loader_error

                try:
                    _update_single_catalog_row(
                        loader=loader,
                        catalog=existing_catalog,
                    )
                    updated_catalogs.append(existing_catalog)
                except Exception as update_error:
                    raise Exception(
                        f"Failed to update {catalog_name} catalog version "
                        f"{existing_catalog.version}: {update_error}"
                    ) from update_error

            results[catalog_name.lower()] = {
                "status": "success",
                "catalogs_updated": len(updated_catalogs),
                "catalog_versions": [c.version for c in updated_catalogs],
            }
            logger.info(
                f"{catalog_name} catalog update completed for "
                f"{len(updated_catalogs)} catalog(s)"
            )
        except Exception as e:
            # Log error but continue with next catalog
            error_msg = f"{catalog_name} catalog update failed: {e}"
            logger.error(error_msg, exc_info=True)

            results[catalog_name.lower()] = {
                "status": "error",
                "error": str(e),
                "error_type": type(e).__name__,
            }

            # Continue processing other catalogs
            continue

    # Aggregate final results
    success_count = sum(1 for r in results.values() if r.get("status") == "success")
    error_count = sum(1 for r in results.values() if r.get("status") == "error")
    skipped_count = sum(1 for r in results.values() if r.get("status") == "skipped")

    # Determine overall task status
    overall_status = "completed"
    if error_count > 0 and success_count == 0:
        overall_status = "failed"  # All catalogs failed
    elif error_count > 0:
        overall_status = "partial"  # Some catalogs failed

    summary = {
        "status": overall_status,
        "catalogs_updated": success_count,
        "catalogs_failed": error_count,
        "catalogs_skipped": skipped_count,
        "total_catalogs": len(catalog_configs),
        "update_time": timezone.now().isoformat(),
        "results": results,
    }

    # Log appropriate level based on results
    if overall_status == "failed":
        logger.error(f"All software catalog updates failed: {summary}")
    elif overall_status == "partial":
        logger.warning(f"Some software catalog updates failed: {summary}")
    else:
        logger.info(f"Software catalog updates completed successfully: {summary}")

    return summary


def _update_single_catalog_row(loader, catalog):
    """Refresh one SoftwareCatalog row without changing its version identity.

    The loader must already be pinned to ``catalog.version``. Package content
    is updated in place; the version string is never rewritten (multiple
    versions of EESSI/Spack are first-class).
    """
    catalog.last_update_attempt = timezone.now()
    catalog.save(update_fields=["last_update_attempt"])

    try:
        update_existing = config.SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES
        stats = loader.load_catalog(
            update_existing=update_existing,
            dry_run=False,
            catalog=catalog,
            sync=True,
        )

        catalog.last_successful_update = timezone.now()
        catalog.update_errors = ""
        catalog.save(update_fields=["last_successful_update", "update_errors"])

        logger.info(
            f"Successfully updated {catalog.name} v{catalog.version} catalog: {stats}"
        )
        return catalog
    except Exception as e:
        catalog.update_errors = f"Catalog update failed: {e}"
        catalog.save(update_fields=["update_errors"])
        raise


def _update_catalog_with_error_handling(loader, catalog_name: str, catalog_type: str):
    """
    Update the newest catalog row for name+type (test/helper path).

    Does not create catalogs and does not rewrite ``version``. Prefer the
    daily task path that refreshes every stored version. Returns None when
    no matching catalog exists.
    """
    catalog = (
        models.SoftwareCatalog.objects.filter(
            name=catalog_name,
            catalog_type=catalog_type,
            owner=None,
            pushed=False,
        )
        .order_by("-modified")
        .first()
    )

    if catalog is None:
        logger.warning(
            f"No existing {catalog_name} catalog found (type={catalog_type}). "
            "Skipping update — create the catalog via the API or management command first."
        )
        return None

    # Pin loader to the row's version so load_catalog does not rename it.
    loader.catalog_version = catalog.version
    return _update_single_catalog_row(loader, catalog)


def _validate_catalog_config(catalog_config):
    """
    Validate catalog configuration to prevent runtime errors.

    Returns:
        List of validation error messages (empty if valid)
    """
    errors = []
    catalog_name = catalog_config["name"]
    loader_kwargs = catalog_config.get("loader_kwargs", {})

    # Validate EESSI-specific configuration
    if catalog_name == "EESSI":
        api_url = loader_kwargs.get("api_base_url", "")
        if not api_url or not api_url.startswith("http"):
            errors.append("EESSI API URL must be a valid HTTP/HTTPS URL")

    # Validate Spack-specific configuration
    elif catalog_name == "Spack":
        data_url = loader_kwargs.get("data_url", "")
        if not data_url or not data_url.startswith("http"):
            errors.append("Spack data URL must be a valid HTTP/HTTPS URL")

    # Validate common fields
    if not loader_kwargs.get("catalog_name"):
        errors.append("Catalog name is required")

    return errors


# Metadata keys each loader writes on its catalog. With the type they identify
# the source of a catalog whose name staff have changed.
SPACK_METADATA_MARKERS = ("data_source",)


def _source_catalogs_q(catalog_config) -> Q:
    """Catalogs loaded from this source: same type, and its name or metadata.

    Only catalogs no push created: a pushed catalog is never refreshed from
    upstream, whatever its name or metadata.
    """
    from_source = Q(name__iexact=catalog_config["name"])
    for key in catalog_config["metadata_markers"]:
        from_source |= Q(metadata__has_key=key)
    return (
        Q(
            catalog_type=catalog_config["catalog_type"],
            owner__isnull=True,
            pushed=False,
        )
        & from_source
    )


def catalog_config_for(catalog):
    """The source configuration a stored catalog is refreshed from, if any."""
    if catalog.pushed:
        # A pushed catalog has no upstream.
        return None
    metadata = catalog.metadata or {}
    for catalog_config in _get_catalog_configs():
        if catalog.catalog_type != catalog_config["catalog_type"]:
            continue
        if catalog.name.lower() == catalog_config["name"].lower() or any(
            key in metadata for key in catalog_config["metadata_markers"]
        ):
            return catalog_config
    return None


def _get_catalog_configs():
    """Return the list of known catalog configurations."""
    return [
        {
            "name": "EESSI",
            "enabled_setting": "SOFTWARE_CATALOG_EESSI_UPDATE_ENABLED",
            "loader_class": EESSICatalogLoader,
            "loader_kwargs": {
                "catalog_name": "EESSI",
                "catalog_version": config.SOFTWARE_CATALOG_EESSI_VERSION or "auto",
                "api_base_url": config.SOFTWARE_CATALOG_EESSI_API_URL,
                "include_extensions": config.SOFTWARE_CATALOG_EESSI_INCLUDE_EXTENSIONS,
            },
            "catalog_type": "binary_runtime",
            "metadata_markers": EESSI_METADATA_MARKERS,
        },
        {
            "name": "Spack",
            "enabled_setting": "SOFTWARE_CATALOG_SPACK_UPDATE_ENABLED",
            "loader_class": SpackCatalogLoader,
            "loader_kwargs": {
                "catalog_name": "Spack",
                "catalog_version": config.SOFTWARE_CATALOG_SPACK_VERSION or "auto",
                "data_url": config.SOFTWARE_CATALOG_SPACK_DATA_URL,
            },
            "catalog_type": "source_package",
            "metadata_markers": SPACK_METADATA_MARKERS,
        },
    ]


NAME_TO_CATALOG_TYPE = {
    "EESSI": "binary_runtime",
    "Spack": "source_package",
}


@shared_task(name="marketplace.import_software_catalog")
def import_software_catalog(name, catalog_type):
    """Import a new software catalog by creating the record and loading data.

    Args:
        name: Catalog name (e.g. "EESSI", "Spack")
        catalog_type: Catalog type (e.g. "binary_runtime", "source_package")
    """
    logger.info(f"Importing software catalog: {name} ({catalog_type})")

    catalog_configs = _get_catalog_configs()
    catalog_config = next(
        (
            c
            for c in catalog_configs
            if c["name"] == name and c["catalog_type"] == catalog_type
        ),
        None,
    )
    if catalog_config is None:
        raise ValueError(f"No loader configuration found for {name} ({catalog_type})")

    loader_class = catalog_config["loader_class"]
    loader_kwargs = catalog_config["loader_kwargs"]
    loader = loader_class(**loader_kwargs)

    # Defensive check: API already rejects an existing (name, type, version),
    # but the async task can race or be called directly.
    if models.SoftwareCatalog.objects.filter(
        name=name, catalog_type=catalog_type, version=loader.catalog_version, owner=None
    ).exists():
        raise ValueError(
            f"A catalog with name={name}, version={loader.catalog_version}, "
            f"and type={catalog_type} already exists."
        )

    catalog = models.SoftwareCatalog.objects.create(
        name=name,
        catalog_type=catalog_type,
        version=loader.catalog_version,
    )
    catalog.last_update_attempt = timezone.now()
    catalog.save(update_fields=["last_update_attempt"])

    try:
        update_existing = config.SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES
        loader.load_catalog(
            update_existing=update_existing, dry_run=False, catalog=catalog
        )

        catalog.last_successful_update = timezone.now()
        catalog.update_errors = ""
        catalog.save(update_fields=["last_successful_update", "update_errors"])
        logger.info(
            f"Successfully imported {name} v{catalog.version} catalog "
            f"(uuid={catalog.uuid})"
        )
    except Exception as e:
        error_msg = f"Catalog import failed: {e}"
        catalog.update_errors = error_msg
        catalog.save(update_fields=["update_errors"])
        logger.error(error_msg, exc_info=True)
        raise


@shared_task(name="marketplace.update_single_software_catalog")
def update_single_software_catalog(catalog_uuid_hex):
    """Trigger an async update for a single existing software catalog.

    Args:
        catalog_uuid_hex: Hex string of the catalog UUID
    """
    catalog = models.SoftwareCatalog.objects.get(uuid=uuid_mod.UUID(catalog_uuid_hex))
    logger.info(
        f"Updating single software catalog: {catalog.name} ({catalog.catalog_type})"
    )

    catalog_config = catalog_config_for(catalog)
    if catalog_config is None:
        raise ValueError(
            f"No loader configuration found for {catalog.name} ({catalog.catalog_type})"
        )

    loader_class = catalog_config["loader_class"]
    loader_kwargs = dict(catalog_config["loader_kwargs"])
    # Use the catalog's stored version instead of auto-detecting.
    # Without this, auto-detect picks the latest version (e.g. 2025.06)
    # and older catalogs (e.g. 2023.06) never get their data loaded.
    loader_kwargs["catalog_version"] = catalog.version
    loader = loader_class(**loader_kwargs)

    try:
        update_existing = config.SOFTWARE_CATALOG_UPDATE_EXISTING_PACKAGES
        catalog.last_update_attempt = timezone.now()
        catalog.save(update_fields=["last_update_attempt"])

        loader.load_catalog(
            update_existing=update_existing,
            dry_run=False,
            catalog=catalog,
            sync=True,
        )

        catalog.last_successful_update = timezone.now()
        catalog.update_errors = ""
        catalog.save(update_fields=["last_successful_update", "update_errors"])
    except Exception as e:
        error_msg = f"Catalog update failed: {e}"
        logger.error(error_msg, exc_info=True)
        catalog.update_errors = error_msg
        catalog.save(update_fields=["update_errors"])
        raise

    logger.info(f"Successfully updated catalog {catalog.name} (uuid={catalog.uuid})")


@shared_task(name="marketplace.load_pushed_software_catalog")
def load_pushed_software_catalog(catalog_uuid_hex):
    """Load the payloads pushed for a software catalog."""
    return push.load_pending_import(catalog_uuid_hex)


@shared_task(name="marketplace.cleanup_old_software_catalogs")
def cleanup_old_software_catalogs():
    """
    Periodic task to clean up old and duplicate software catalog data.

    This task performs two cleanup operations:
    1. Removes true duplicate catalogs — same (name, version, catalog_type,
       owner) — keeping only the newest row. Different versions of the same catalog
       (e.g. EESSI 2023.06 and 2026.06) are intentional and are never collapsed.
    2. Removes catalogs that haven't been updated within the retention period,
       but only those the daily update refreshes (their source's update setting
       is on and their auto_update_enabled is set), or pushed ones, which
       only pushes refresh, and only those no offering links to. A catalog
       nobody refreshes, or one in use, is kept.

    This task respects the SOFTWARE_CATALOG_CLEANUP_ENABLED setting.
    """
    if not config.SOFTWARE_CATALOG_CLEANUP_ENABLED:
        logger.info("Software catalog cleanup is disabled")
        return {"status": "disabled", "deleted_count": 0, "duplicates_deleted": 0}

    retention_days = config.SOFTWARE_CATALOG_RETENTION_DAYS
    cutoff_date = timezone.now() - timedelta(days=retention_days)

    logger.info(
        f"Starting software catalog cleanup (retention: {retention_days} days, "
        f"cutoff: {cutoff_date.date()})"
    )

    deleted_count = 0
    deleted_catalogs = []

    # Step 1: Remove true duplicates (same name + version + catalog_type + owner)
    duplicates_deleted = _cleanup_duplicate_catalogs()
    deleted_count += duplicates_deleted

    # Step 2: Find catalogs that haven't been updated within the retention period.
    # Age only means "stale" for a catalog something is meant to refresh: the
    # daily update for an upstream catalog, pushes for a pushed one. A catalog
    # nobody refreshes keeps its import date forever, and a linked one is in
    # use: deleting either would cascade to the offerings' catalog links.
    old_catalogs = _stale_catalogs(cutoff_date)

    for catalog in old_catalogs:
        if not _delete_if_unlinked(catalog, cutoff_date):
            continue
        catalog_info = {
            "name": catalog.name,
            "version": catalog.version,
            "reason": "retention_expired",
            "last_update": catalog.last_successful_update.isoformat()
            if catalog.last_successful_update
            else None,
        }

        logger.info(
            f"Deleted old catalog {catalog.name} v{catalog.version} "
            f"(exceeded {retention_days} day retention)"
        )

        deleted_count += 1
        deleted_catalogs.append(catalog_info)

    result = {
        "status": "success",
        "deleted_count": deleted_count,
        "duplicates_deleted": duplicates_deleted,
        "retention_days": retention_days,
        "cutoff_date": cutoff_date.isoformat(),
        "deleted_catalogs": deleted_catalogs,
    }

    if deleted_count > 0:
        logger.info(
            f"Software catalog cleanup completed: {deleted_count} catalogs deleted "
            f"({duplicates_deleted} duplicates)"
        )
    else:
        logger.info("Software catalog cleanup completed: no catalogs to delete")

    return result


def _stale_catalogs(cutoff_date):
    """Catalogs that retention cleanup may delete.

    Only catalogs that something refreshes, that no offering links to, and
    that have not been refreshed since ``cutoff_date``. Upstream catalogs are
    refreshed by the daily update when their source's update setting is on
    and their own ``auto_update_enabled`` is set. Pushed catalogs, with or
    without an owner, are refreshed by pushes: one is stale when no push has
    loaded since ``cutoff_date`` (or, if none ever loaded, it was created
    before) and none is waiting to.
    """
    refreshed_sources = Q(pk__in=[])
    for catalog_config in _get_catalog_configs():
        if getattr(config, catalog_config["enabled_setting"], False):
            refreshed_sources |= _source_catalogs_q(catalog_config)

    stale_upstream = refreshed_sources & Q(
        auto_update_enabled=True, last_successful_update__lt=cutoff_date
    )
    expired = models.SoftwareCatalog.objects.filter(
        stale_upstream | _stale_pushed_q(cutoff_date)
    ).distinct()
    for catalog in expired.filter(offerings__isnull=False).distinct():
        # A linked pushed catalog nobody pushes any more is the provider's
        # business; an upstream one falling behind is worth a warning.
        log = logger.info if catalog.pushed else logger.warning
        log(
            f"Keeping catalog {catalog.name} v{catalog.version}: it has not been "
            f"refreshed since {cutoff_date.date()}, but offerings still link to it"
        )
    return expired.filter(offerings__isnull=True)


def _stale_pushed_q(cutoff_date) -> Q:
    """Pushed catalogs no push has refreshed since ``cutoff_date``."""
    return Q(pushed=True, pending_imports__isnull=True) & (
        Q(last_successful_update__lt=cutoff_date)
        | Q(last_successful_update__isnull=True, created__lt=cutoff_date)
    )


def _delete_if_unlinked(catalog, cutoff_date) -> bool:
    """Delete a catalog unless an offering has linked to it since it was selected.

    Inserting a link, or staging a push, takes a key-share lock on the catalog
    row, which conflicts with this row lock, so neither can appear between
    the check and the delete. A pushed catalog is checked again for being
    stale, as a push may have loaded or been staged since it was selected.
    """
    with transaction.atomic():
        locked = (
            models.SoftwareCatalog.objects.select_for_update()
            .filter(pk=catalog.pk)
            .first()
        )
        if locked is None or locked.offerings.exists():
            return False
        if (
            locked.pushed
            and not models.SoftwareCatalog.objects.filter(
                _stale_pushed_q(cutoff_date), pk=locked.pk
            ).exists()
        ):
            return False
        locked.delete()
    return True


def _cleanup_duplicate_catalogs():
    """
    Remove true duplicate catalogs, keeping the newest per
    (name, version, catalog_type, owner).

    Multiple versions of the same catalog name/type (e.g. EESSI 2023.06 and
    2026.06) are valid and must not be collapsed. The model unique constraint
    already uses the same key; this is a safety net for legacy/corrupt rows.

    Updates OfferingSoftwareCatalog references before deletion to preserve
    relationships. Returns the count of deleted duplicate catalogs.
    """
    deleted_count = 0

    from django.db.models import Count

    duplicated_groups = (
        models.SoftwareCatalog.objects.values(
            "name", "version", "catalog_type", "owner"
        )
        .annotate(count=Count("id"))
        .filter(count__gt=1)
    )

    for group in duplicated_groups:
        # Get all catalogs for this group, newest first
        catalogs = list(
            models.SoftwareCatalog.objects.filter(
                name=group["name"],
                version=group["version"],
                catalog_type=group["catalog_type"],
                owner=group["owner"],
            ).order_by("-last_successful_update", "-created")
        )

        if len(catalogs) <= 1:
            continue

        # Keep the newest catalog
        newest_catalog = catalogs[0]
        catalogs_to_delete = catalogs[1:]

        logger.info(
            f"Found {len(catalogs_to_delete)} duplicate catalogs for "
            f"{group['name']}/{group['version']}/{group['catalog_type']}, "
            f"keeping uuid={newest_catalog.uuid}"
        )

        # Update OfferingSoftwareCatalog references to point to newest catalog
        # Skip offerings that already link to the newest catalog
        existing_offering_ids = models.OfferingSoftwareCatalog.objects.filter(
            catalog=newest_catalog
        ).values_list("offering_id", flat=True)

        for old_catalog in catalogs_to_delete:
            updated = (
                models.OfferingSoftwareCatalog.objects.filter(catalog=old_catalog)
                .exclude(offering_id__in=existing_offering_ids)
                .update(catalog=newest_catalog)
            )
            if updated:
                logger.info(
                    f"Migrated {updated} offering references from "
                    f"uuid={old_catalog.uuid} to uuid={newest_catalog.uuid} "
                    f"({old_catalog.name} v{old_catalog.version})"
                )

            logger.info(
                f"Deleting duplicate catalog {old_catalog.name} "
                f"v{old_catalog.version} (uuid={old_catalog.uuid})"
            )
            old_catalog.delete()
            deleted_count += 1

    return deleted_count
