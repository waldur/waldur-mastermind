"""Which versions of a software catalog are installed for an offering.

Installation state is recorded per catalog link (``OfferingSoftwareCatalog``)
and version, so a shared upstream catalog such as EESSI can be linked and only
the locally installed versions marked. It is read only when the link has
``tracks_installation``; otherwise every version counts as available and
``installed`` is null. On a tracking link, a version without a row is not
installed. Switching tracking off deletes the link's rows
(``services.forget_installation``). Extension
packages (a Python package bundled with Python) are never matched, so their
state is null too: it follows the parent's.

Items name a version either as ``{package, version}`` or as an Lmod module
name ``{module}`` (``GROMACS/2024.1-foss-2023b``). Both are matched among the
top-level packages of the link's catalog: on package name and
``module_version``, falling back to ``version``.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import BooleanField, Case, Exists, OuterRef, Value, When
from django.utils import timezone

from . import models, services
from .managers import SoftwareCatalogQuerySet


def split_module_name(module_name: str) -> tuple[str, str]:
    """Split an Lmod module name into package name and module version.

    ``GROMACS/2024.1-foss-2023b`` → (``GROMACS``, ``2024.1-foss-2023b``).
    """
    name, _, version = module_name.partition("/")
    return name, version


def item_key(item: dict) -> tuple[str, str]:
    """Package name and version string named by an availability item."""
    if item.get("module"):
        return split_module_name(item["module"])
    return item["package"], item["version"]


def match_versions(
    catalog: models.SoftwareCatalog, keys: set[tuple[str, str]]
) -> dict[tuple[str, str], list[int]]:
    """Map (package name, version string) keys to version ids of the catalog.

    A key matches the version whose ``module_version`` equals the string. When
    there is none, it matches every version whose ``version`` does, so
    ``GROMACS 2024.1`` names all builds of that release. Keys without a match
    are left out.
    """
    if not keys:
        return {}

    by_module_version = {}
    by_version = defaultdict(list)
    rows = models.SoftwareVersion.objects.filter(
        package__catalog=catalog,
        package__is_extension=False,
        package__name__in={name for name, _ in keys},
    ).values_list("id", "package__name", "version", "module_version")
    for version_id, package_name, version, module_version in rows:
        if module_version:
            by_module_version[(package_name, module_version)] = version_id
        by_version[(package_name, version)].append(version_id)

    matches = {}
    for key in keys:
        if key in by_module_version:
            matches[key] = [by_module_version[key]]
        elif key in by_version:
            matches[key] = sorted(by_version[key])
    return matches


class InstallationNotTrackedError(Exception):
    """The catalog link does not track installation."""


@dataclass
class AvailabilityResult:
    installed: int = 0
    not_installed: int = 0
    unmatched: list[dict] = field(default_factory=list)


def record_installed(
    offering_catalog: models.OfferingSoftwareCatalog,
    installed_by_version: dict[int, bool],
    sync: bool = False,
) -> AvailabilityResult:
    """Write the installed state of versions of a tracking link.

    The caller holds the locks of the link's catalog and of the link. With
    ``sync``, versions of the link not given become not installed.
    """
    result = AvailabilityResult()
    now = timezone.now()
    models.OfferingSoftwareAvailability.objects.bulk_create(
        [
            models.OfferingSoftwareAvailability(
                offering_catalog=offering_catalog,
                version_id=version_id,
                installed=installed,
                created=now,
                modified=now,
            )
            for version_id, installed in installed_by_version.items()
        ],
        update_conflicts=True,
        unique_fields=["offering_catalog", "version"],
        update_fields=["installed", "modified"],
        batch_size=1000,
    )
    result.installed = sum(installed_by_version.values())
    result.not_installed = len(installed_by_version) - result.installed

    if sync:
        stale_ids = [
            row_id
            for row_id, version_id in offering_catalog.availability.filter(
                installed=True
            ).values_list("id", "version_id")
            if version_id not in installed_by_version
        ]
        if stale_ids:
            result.not_installed += models.OfferingSoftwareAvailability.objects.filter(
                id__in=stale_ids
            ).update(installed=False, modified=now)
    return result


def set_availability(
    offering_catalog: models.OfferingSoftwareCatalog,
    items: list[dict],
    sync: bool = False,
    tracks_installation: bool = False,
) -> AvailabilityResult:
    """Record whether the named versions are installed for the link.

    A later item wins over an earlier one naming the same version. With
    ``sync``, versions of the link not named by any matched item become not
    installed. Items without a match are returned, not raised. With
    ``tracks_installation``, tracking is switched on for the link first, in the
    same transaction. Raises ``InstallationNotTrackedError`` when the link does
    not track installation, ``OfferingSoftwareCatalog.DoesNotExist`` when it
    has been removed and ``services.CatalogLinkMovedError`` when it was moved to another
    catalog meanwhile.
    """
    with transaction.atomic():
        # Waiting for a load of the catalog also keeps versions it deletes
        # from being matched and then written. The link lock serializes
        # writers of the same link, so two syncs cannot interleave.
        offering_catalog = services.lock_link(offering_catalog)
        catalog = offering_catalog.catalog
        if tracks_installation and not offering_catalog.tracks_installation:
            offering_catalog.tracks_installation = True
            offering_catalog.save(update_fields=["tracks_installation", "modified"])
        if not offering_catalog.tracks_installation:
            raise InstallationNotTrackedError
        matches = match_versions(catalog, {item_key(item) for item in items})

        installed_by_version = {}
        unmatched = []
        for item in items:
            version_ids = matches.get(item_key(item))
            if not version_ids:
                unmatched.append(item)
                continue
            for version_id in version_ids:
                installed_by_version[version_id] = item["installed"]

        result = record_installed(offering_catalog, installed_by_version, sync=sync)
        result.unmatched = unmatched
    return result


def _tracking_links(offering_uuid, catalog_ref):
    return models.OfferingSoftwareCatalog.objects.filter(
        offering__uuid=offering_uuid,
        catalog_id=catalog_ref,
        tracks_installation=True,
    )


def _installed_rows(offering_uuid, catalog_ref):
    # Rows are read through a link to the version's own catalog only: a link
    # moved to another catalog may still carry rows of its old one.
    return models.OfferingSoftwareAvailability.objects.filter(
        offering_catalog__offering__uuid=offering_uuid,
        offering_catalog__catalog_id=catalog_ref,
        offering_catalog__tracks_installation=True,
        installed=True,
    )


def offering_visible(request, offering_uuid) -> bool:
    """Whether the caller may read the installation state of an offering.

    Only for an offering they can order or manage: anyone else gets the
    answer a nonexistent offering gets, so a private offering's installed
    software, and whether it exists, stays hidden. The answer is kept on the
    request, which the filters, the facets and the serializer all ask.
    """
    key = uuid.UUID(str(offering_uuid)).hex
    cache = request.__dict__.setdefault("_software_visible_offerings", {})
    if key not in cache:
        cache[key] = (
            SoftwareCatalogQuerySet.visible_offerings(request.user)
            .filter(uuid=key)
            .exists()
        )
    return cache[key]


def version_installed(offering_uuid) -> Case:
    """Whether a SoftwareVersion row is installed for the offering.

    Null for extension packages, and when the offering has no link to the
    version's catalog that tracks installation.
    """
    return Case(
        When(package__is_extension=True, then=Value(None)),
        When(
            Exists(_tracking_links(offering_uuid, OuterRef("package__catalog_id"))),
            then=Exists(
                _installed_rows(offering_uuid, OuterRef("package__catalog_id")).filter(
                    version_id=OuterRef("pk")
                )
            ),
        ),
        default=Value(None),
        output_field=BooleanField(null=True),
    )


def package_installed(offering_uuid) -> Case:
    """Whether any version of a SoftwarePackage row is installed for the offering.

    Null for extension packages, and when the offering has no link to the
    package's catalog that tracks installation.
    """
    return Case(
        When(is_extension=True, then=Value(None)),
        When(
            Exists(_tracking_links(offering_uuid, OuterRef("catalog_id"))),
            then=Exists(
                _installed_rows(offering_uuid, OuterRef("catalog_id")).filter(
                    version__package_id=OuterRef("pk")
                )
            ),
        ),
        default=Value(None),
        output_field=BooleanField(null=True),
    )
