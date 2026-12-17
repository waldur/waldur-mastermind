"""Catalog link commands.

Transactional functions that own changes to an offering's link to a software
catalog (``OfferingSoftwareCatalog``) and to the installation state recorded
for it. A view or serializer validates the request, then calls one of these.

A link that does not track installation has no installation state, and a
link moved to another catalog keeps none of the old catalog's: both delete
the link's ``OfferingSoftwareAvailability`` rows, so switching tracking back
on starts from nothing installed.
"""

from django.db import transaction

from . import models


class CatalogLinkMovedError(Exception):
    """The catalog link was moved to another catalog during the call."""


def forget_installation(offering_catalog: models.OfferingSoftwareCatalog) -> None:
    """Delete the installation state recorded for the link."""
    offering_catalog.availability.all().delete()


def lock_link(
    offering_catalog: models.OfferingSoftwareCatalog,
) -> models.OfferingSoftwareCatalog:
    """Lock the link's catalog, then the link, and return the link as it is now.

    Call inside a transaction before writing the link or its installation
    state. A load of a pushed catalog locks the catalog, then deletes versions,
    and with them installation state, before it locks the link; a writer
    taking the link first would deadlock with it. ``set_availability`` takes
    them in this order too.

    Raises ``OfferingSoftwareCatalog.DoesNotExist`` when the link has been
    removed and ``CatalogLinkMovedError`` when it was moved to another catalog
    meanwhile.
    """
    catalog_id = (
        models.OfferingSoftwareCatalog.objects.filter(pk=offering_catalog.pk)
        .values_list("catalog_id", flat=True)
        .get()
    )
    catalog = (
        models.SoftwareCatalog.objects.select_for_update(no_key=True)
        .filter(pk=catalog_id)
        .first()
    )
    if catalog is None:
        # Deleted meanwhile, and its links with it.
        raise models.OfferingSoftwareCatalog.DoesNotExist
    locked = models.OfferingSoftwareCatalog.objects.select_for_update(no_key=True).get(
        pk=offering_catalog.pk
    )
    if locked.catalog_id != catalog_id:
        raise CatalogLinkMovedError
    locked.catalog = catalog
    return locked


@transaction.atomic
def update_link(
    offering_catalog: models.OfferingSoftwareCatalog, fields: dict
) -> models.OfferingSoftwareCatalog:
    """Change the given fields of the link and return it as it is now.

    Forgets the link's installation state when the catalog changes or
    tracking is switched off. Raises as ``lock_link``.
    """
    offering_catalog = lock_link(offering_catalog)
    catalog_changed = (
        "catalog" in fields and fields["catalog"].pk != offering_catalog.catalog_id
    )
    tracking_stopped = (
        fields.get("tracks_installation") is False
        and offering_catalog.tracks_installation
    )
    for field, value in fields.items():
        setattr(offering_catalog, field, value)
    offering_catalog.save(update_fields=[*fields, "modified"])
    if catalog_changed or tracking_stopped:
        forget_installation(offering_catalog)
    return offering_catalog


@transaction.atomic
def remove_link(offering_catalog: models.OfferingSoftwareCatalog) -> None:
    """Delete the link and its installation state. Raises as ``lock_link``."""
    lock_link(offering_catalog).delete()


@transaction.atomic
def delete_catalog(catalog: models.SoftwareCatalog) -> None:
    """Delete the catalog with its links, content and pending pushes.

    Locks the catalog first, so the delete waits for a load in progress
    rather than deadlocking with it over the rows both delete.
    """
    locked = models.SoftwareCatalog.objects.select_for_update().filter(pk=catalog.pk)
    locked = locked.first()
    if locked is not None:
        locked.delete()
