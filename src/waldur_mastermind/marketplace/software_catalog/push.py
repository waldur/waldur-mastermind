"""Software catalogs pushed through the API.

Staff, or holders of ``SOFTWARE_CATALOG.PUSH`` on the offering they name (or
its organization or service provider), push a whole catalog to
``push_catalog``, typically from a site agent that publishes the software its
cluster offers. A push names its catalog by name, version and type within the
organization of the push's offering (or, for a staff push without an
offering, among the catalogs with no owner). ``stage_import`` creates the
catalog if it is missing, owned by that organization, links it to the
offering if one is named, and stores the payload; ``load_pending_import``
then loads it in a Celery task with ``PushedCatalogLoader``. The outcome is
recorded on the catalog in ``last_update_attempt``,
``last_successful_update`` and ``update_errors``.

A push that names an offering may set the link's ``tracks_installation``. It
is applied when the payload loads, and on a tracking link the ``installed``
state of every pushed version is recorded in the same transaction, so the
link never tracks installation without the state of the versions it was
pushed with.

An organization owns at most ``SOFTWARE_CATALOG_PUSH_MAX_CATALOGS`` pushed
catalogs; staff pushes are not limited. A pushed catalog is refreshed only by
later pushes. ``cleanup_old_software_catalogs`` expires one that no push has
loaded within ``SOFTWARE_CATALOG_RETENTION_DAYS`` once no offering links it
and no push is waiting to load, and its owner may delete it.
"""

import logging
from collections import Counter, defaultdict

from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.software_catalog.settings_groups import (
    SoftwareCatalogSettings,
)

from . import availability, models, services
from .loaders.base import CatalogLoadError
from .loaders.pushed import PushedCatalogLoader

logger = logging.getLogger(__name__)


class UpstreamCatalogError(Exception):
    """The catalog a push names was not created by a push."""


class CatalogLimitError(Exception):
    """The push would create a catalog over the organization's limit."""

    def __init__(self, limit):
        super().__init__(limit)
        self.limit = limit


UPSTREAM_CATALOG_MESSAGE = _(
    "This catalog is loaded from an upstream source and cannot be pushed."
)
CATALOG_LIMIT_MESSAGE = _(
    "This organization already owns %(limit)s pushed catalogs. Push into an "
    "existing one, or delete one first."
)


def count_payload_entries(packages: list) -> int:
    """Number of packages, versions and targets in a catalog payload.

    Counts unvalidated request data, so entries of the wrong type are skipped.
    """
    count = 0
    for package in packages:
        count += 1
        versions = package.get("versions") if isinstance(package, dict) else None
        if not isinstance(versions, list):
            continue
        for version in versions:
            count += 1
            targets = version.get("targets") if isinstance(version, dict) else None
            if isinstance(targets, list):
                count += len(targets)
    return count


def stage_import(
    payload: dict,
    sync: bool,
    offering: catalog_models.Offering | None = None,
    tracks_installation: bool | None = None,
    limit_catalogs: bool = False,
) -> tuple[models.SoftwareCatalog, models.OfferingSoftwareCatalog | None]:
    """Store a validated payload for its catalog.

    The catalog is looked up by name, version and type among those owned by
    the offering's organization, or among those with no owner when no
    offering is given. It, and its link to the offering, are created if
    missing. The catalog row itself is not written when it exists, so
    staging never waits for a load of the same catalog that is in progress.

    Raises ``UpstreamCatalogError``, staging nothing, when the name, version
    and type are those of a catalog no push created: an upstream loader did,
    under whatever name, and the push would either overwrite the catalog
    every offering linking it shares or sit next to it under the same name.
    With ``limit_catalogs``, for anyone but staff, raises ``CatalogLimitError``
    when creating the catalog would take the organization over
    ``SOFTWARE_CATALOG_PUSH_MAX_CATALOGS``.
    """
    owner = offering.customer if offering is not None else None
    identity = {
        "name": payload["name"],
        "version": payload["version"],
        "catalog_type": payload["catalog_type"],
    }
    offering_catalog = None
    with transaction.atomic():
        catalog = models.SoftwareCatalog.objects.filter(**identity, owner=owner).first()
        if catalog is None:
            if owner is not None:
                if models.SoftwareCatalog.objects.filter(
                    **identity, owner=None, pushed=False
                ).exists():
                    raise UpstreamCatalogError(identity)
                if limit_catalogs:
                    ensure_below_catalog_limit(owner, identity)
            catalog, _ = models.SoftwareCatalog.objects.get_or_create(
                **identity,
                owner=owner,
                defaults={
                    "description": payload.get("description", ""),
                    "source_url": payload.get("source_url", ""),
                    # Only later pushes refresh it; there is no upstream to poll.
                    "auto_update_enabled": False,
                    "pushed": True,
                },
            )
        if not catalog.pushed:
            raise UpstreamCatalogError(identity)
        if offering is not None:
            offering_catalog, _ = models.OfferingSoftwareCatalog.objects.get_or_create(
                offering=offering, catalog=catalog
            )
        models.PendingSoftwareCatalogImport.objects.create(
            catalog=catalog,
            offering_catalog=offering_catalog,
            tracks_installation=tracks_installation,
            payload=payload,
            sync=sync,
        )
    return catalog, offering_catalog


def ensure_below_catalog_limit(owner, identity: dict) -> None:
    """Raise ``CatalogLimitError`` if ``owner`` may not own one more pushed catalog.

    Locks the organization row until the caller's transaction ends, so two
    pushes creating catalogs at once cannot both take the last place.
    """
    limit = SoftwareCatalogSettings.load().push_max_catalogs
    if not limit:
        return
    # Without the key lock, so rows referencing the organization can still be
    # written meanwhile.
    structure_models.Customer.objects.select_for_update(no_key=True).filter(
        pk=owner.pk
    ).first()
    # A concurrent push may have created this very catalog meanwhile; the
    # push then writes into it and needs no new place.
    owned = models.SoftwareCatalog.objects.filter(owner=owner, pushed=True)
    if owned.exclude(**identity).count() >= limit:
        raise CatalogLimitError(limit)


def pushed_installation(payload: dict) -> dict[tuple[str, str], bool]:
    """The ``installed`` state of the top-level versions of a payload.

    Keyed like availability items, by package name and the version's storage
    key: its module_version, or its version without one. Extension packages
    are left out, as availability never matches them.
    """
    return {
        (
            package["name"],
            version.get("module_version") or version["version"],
        ): version.get("installed", True)
        for package in payload["packages"]
        if not package.get("is_extension", False)
        for version in package.get("versions", [])
    }


def record_pushed_installation(
    row: models.PendingSoftwareCatalogImport, catalog: models.SoftwareCatalog
) -> None:
    """Apply a loaded push's tracking and installed state to its offering link.

    Runs in the transaction of the load, which holds the catalog lock, and
    locks the link after it, in the order ``set_availability`` takes them.
    """
    offering_catalog = (
        # Without the key, so a push staged meanwhile, whose pending row only
        # references the link, does not wait for the load.
        models.OfferingSoftwareCatalog.objects.select_for_update(no_key=True)
        .filter(pk=row.offering_catalog_id, catalog=catalog)
        .first()
    )
    if offering_catalog is None:
        # Unlinked, or moved to another catalog, since the push.
        return
    if (
        row.tracks_installation is not None
        and offering_catalog.tracks_installation != row.tracks_installation
    ):
        offering_catalog.tracks_installation = row.tracks_installation
        offering_catalog.save(update_fields=["tracks_installation", "modified"])
        if not row.tracks_installation:
            services.forget_installation(offering_catalog)
    if not offering_catalog.tracks_installation:
        return

    installed = pushed_installation(row.payload)
    # Matched exactly on the storage key the loader wrote the versions under,
    # without the fallback of availability items to every build of a release.
    versions = models.SoftwareVersion.objects.filter(
        package__catalog=catalog,
        package__is_extension=False,
        package__name__in={name for name, _ in installed},
    ).values_list("id", "package__name", "version", "module_version")
    availability.record_installed(
        offering_catalog,
        {
            version_id: installed[key]
            for version_id, package_name, version, module_version in versions
            if (key := (package_name, module_version or version)) in installed
        },
        sync=row.sync,
    )


def dropped_installation_by_link(
    dropped: list[models.PendingSoftwareCatalogImport],
) -> dict[int, list[models.PendingSoftwareCatalogImport]]:
    """The pushes a sync push replaced, by the offering link they name.

    A sync push replaces the content pushed before it, not the offering link
    state those pushes carried, so their ``tracks_installation`` and
    ``installed`` state is still recorded, oldest first, against the content
    that loads.
    """
    by_link = defaultdict(list)
    for row in dropped:
        if row.offering_catalog_id:
            by_link[row.offering_catalog_id].append(row)
    return by_link


def record_installation_rows(
    rows: list[models.PendingSoftwareCatalogImport], catalog: models.SoftwareCatalog
) -> None:
    for row in rows:
        record_pushed_installation(row, catalog)


def load_pending_import(catalog_uuid: str) -> dict | None:
    """Load the pending payloads of a pushed catalog, oldest first.

    A payload with ``sync`` replaces everything pushed before it, so pending
    payloads older than the newest such one are dropped unloaded. When that
    sync payload fails to load, it replaces nothing: the newest sync payload
    before it is tried instead, or, with none, loading starts from the oldest
    payload. The offering link state a dropped payload carries is still
    recorded: with the first loaded payload of the same link, after its
    content and before its own state, so the newer push wins; or after the
    loads, when no payload of the link loads. Payloads without ``sync``
    merge into the catalog and are all loaded in order. Each load is rolled
    back on its own when it fails; its error is recorded and the rest still
    load. Loads of one catalog are serialized by a lock on its row; staging a
    new payload meanwhile does not wait for it. Returns the summed loader
    statistics, or None when there was nothing to load.
    """
    with transaction.atomic():
        catalog = (
            models.SoftwareCatalog.objects.select_for_update(no_key=True)
            .filter(uuid=catalog_uuid)
            .first()
        )
        if catalog is None:
            logger.info(f"Software catalog {catalog_uuid} no longer exists.")
            return None

        pending = list(catalog.pending_imports.order_by("id"))
        if not pending:
            # An earlier run already loaded every payload.
            return None
        if not catalog.pushed:
            # An upstream load took the catalog over after these were staged;
            # staging checked the flag without this lock.
            catalog.pending_imports.filter(id__in=[row.id for row in pending]).delete()
            catalog.last_update_attempt = timezone.now()
            catalog.update_errors = (
                f"{len(pending)} pushed payload(s) dropped: the catalog is now "
                "loaded from an upstream source."
            )
            catalog.save(update_fields=["last_update_attempt", "update_errors"])
            logger.warning(
                f"Dropped {len(pending)} pushed payload(s) of software catalog "
                f"{catalog} (uuid={catalog.uuid}): it is not a pushed catalog."
            )
            return None
        # Delete exactly the rows read: one committed meanwhile with a lower
        # id is left for its own task rather than dropped unloaded.
        catalog.pending_imports.filter(id__in=[row.id for row in pending]).delete()

        catalog.last_update_attempt = timezone.now()
        catalog.save(update_fields=["last_update_attempt"])

        stats = Counter()
        errors = []
        succeeded = 0

        def load(row, dropped) -> bool:
            nonlocal succeeded
            try:
                # A savepoint: a failed load is rolled back together with its
                # installation state, and the error below is still recorded.
                with transaction.atomic():
                    load_stats = PushedCatalogLoader(row.payload).load_catalog(
                        update_existing=True, catalog=catalog, sync=row.sync
                    )
                    if row.offering_catalog_id:
                        record_installation_rows(
                            dropped.get(row.offering_catalog_id, []), catalog
                        )
                        record_pushed_installation(row, catalog)
            except (CatalogLoadError, DatabaseError) as e:
                logger.error(
                    f"Import of software catalog {catalog} (uuid={catalog.uuid}) "
                    f"pushed at {row.created} failed: {e}",
                    exc_info=True,
                )
                errors.append(f"Catalog import pushed at {row.created} failed: {e}")
                # Drop the in-memory changes of the rolled back load.
                catalog.refresh_from_db()
                return False
            # Counted, and the replaced pushes released, only once the
            # savepoint holds; they are kept for the next load otherwise.
            stats.update(load_stats)
            dropped.pop(row.offering_catalog_id, None)
            succeeded += 1
            return True

        # The newest sync push that loads replaces the pushes before it. When
        # it fails, the pushes it would have replaced are still the catalog's
        # content, so the one before it is tried, down to the oldest push.
        failed = set()
        start = 0
        dropped = {}
        for index in reversed([index for index, row in enumerate(pending) if row.sync]):
            dropped = dropped_installation_by_link(pending[:index])
            if load(pending[index], dropped):
                start = index + 1
                break
            failed.add(index)
            dropped = {}
        for index in range(start, len(pending)):
            if index not in failed:
                load(pending[index], dropped)

        for row in (row for rows in dropped.values() for row in rows):
            try:
                with transaction.atomic():
                    record_pushed_installation(row, catalog)
            except DatabaseError as e:
                logger.error(
                    f"Installation state of software catalog {catalog} "
                    f"(uuid={catalog.uuid}) pushed at {row.created} failed: {e}",
                    exc_info=True,
                )
                errors.append(f"Installation state pushed at {row.created} failed: {e}")

        catalog.update_errors = "\n".join(errors)
        update_fields = ["update_errors"]
        if succeeded:
            catalog.last_successful_update = timezone.now()
            update_fields.append("last_successful_update")
        catalog.save(update_fields=update_fields)

    logger.info(f"Imported software catalog {catalog} (uuid={catalog.uuid}): {stats}")
    return dict(stats)
