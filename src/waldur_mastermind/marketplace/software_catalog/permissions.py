"""Who may push a software catalog and link a pushed one to an offering."""

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions

from waldur_core.core import access
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission_on_any_source
from waldur_mastermind.marketplace.catalog import models as catalog_models

# Where SOFTWARE_CATALOG.PUSH is held, relative to the offering a non-staff push
# names: the offering, its organization or its service provider.
PUSH_SOFTWARE_CATALOG_SOURCES = ["*", "customer", "customer.serviceprovider"]


@access.describes(
    access.any_of(
        access.staff(),
        access.permission(
            PermissionEnum.PUSH_SOFTWARE_CATALOG,
            [
                "offering" if source == "*" else f"offering.{source}"
                for source in PUSH_SOFTWARE_CATALOG_SOURCES
            ],
        ),
    )
)
def can_push_software_catalog(request, view, obj=None):
    """Staff, or SOFTWARE_CATALOG.PUSH on the offering the push names.

    The offering is the scope of a non-staff push: it is linked to the
    catalog, and its organization owns a catalog the push creates. The
    permission is held on the offering, its organization or its service
    provider, so offering managers and organization owners push for their
    own offerings. Which existing catalogs a push may write is decided by
    ownership in ``software_catalog.push.stage_import``.

    It runs before the payload is validated, so a caller without the
    permission learns nothing about the payload, and an offering that does
    not exist or is not theirs is the same 403.
    """
    if has_staff_access(request):
        return
    offering_uuid = (
        request.data.get("offering_uuid") if hasattr(request.data, "get") else None
    )
    if not offering_uuid:
        # The offering names the organization that owns the catalog.
        raise exceptions.ValidationError(
            {"offering_uuid": _("Required unless the caller is staff.")}
        )
    try:
        offering = catalog_models.Offering.objects.select_related(
            "customer__serviceprovider"
        ).get(uuid=offering_uuid)
    except (catalog_models.Offering.DoesNotExist, ValueError, DjangoValidationError):
        raise exceptions.PermissionDenied()
    if not has_permission_on_any_source(
        request,
        PermissionEnum.PUSH_SOFTWARE_CATALOG,
        offering,
        PUSH_SOFTWARE_CATALOG_SOURCES,
    ):
        raise exceptions.PermissionDenied()


# What stage_import adds to the push's own check: a push writes only into a
# catalog of the offering's organization. Change the two together.
PUSHES_TO_OWN_CATALOG = access.custom(
    "Into the catalog of that name owned by the offering's organization, "
    "created if missing and within SOFTWARE_CATALOG_PUSH_MAX_CATALOGS unless "
    "staff; a staff push without an offering, into a catalog with no owner."
)


# What may_link_catalog_to_offering adds to the offering check of the link
# actions. Change the two together.
LINKS_OWN_PUSHED_CATALOG = access.custom(
    "A pushed catalog only to an offering of the organization that owns it, "
    "unless staff."
)


def may_link_catalog_to_offering(request, catalog, offering) -> bool:
    """Whether ``catalog`` may be linked to ``offering`` by the caller.

    A pushed catalog is written by its owner's site agent, so linking it to
    another organization's offering would put that agent's list, and its
    later pushes, on an offering it does not run. Catalogs no push created
    (EESSI, Spack) are linked to any offering.
    """
    if not catalog.pushed or has_staff_access(request):
        return True
    return catalog.owner_id is not None and catalog.owner_id == offering.customer_id
