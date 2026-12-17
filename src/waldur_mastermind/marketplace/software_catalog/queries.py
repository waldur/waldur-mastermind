"""Software catalog queries for other apps.

Filters over the software catalog's rows that a backend integration, such as
FirecREST's software listing, applies to its own querysets.
"""

from django.db.models import Exists, OuterRef, Q

from . import models


def installed_on_link_q(offering_catalog: models.OfferingSoftwareCatalog) -> Q:
    """SoftwareVersion rows installed for a link that tracks installation.

    An extension has no state of its own: its versions count as installed
    when a parent package has a version installed for the link.
    """
    rows = models.OfferingSoftwareAvailability.objects.filter(
        offering_catalog_id=offering_catalog.pk, installed=True
    )
    return Q(Exists(rows.filter(version_id=OuterRef("pk")))) | Q(
        Q(package__is_extension=True)
        & Q(Exists(rows.filter(version__package__extensions=OuterRef("package_id"))))
    )
