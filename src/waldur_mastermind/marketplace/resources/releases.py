"""Moving a resource to another release of its offering.

The rules for which release may replace which live in ``catalog.releases``;
this module applies them to a resource, under its lock, so that two calls
cannot both pass them and order a change each. The release a resource runs is
its ``release_version`` option, and a change is an option change that holds
only the release (``catalog.releases.release_change_attributes``).
"""

from collections.abc import Callable
from typing import TypeVar

from django.db import transaction
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.core.exceptions import IncorrectStateException
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.enums import (
    PENDING_ORDER_STATES,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models

T = TypeVar("T")


def current_release(resource: resources_models.Resource) -> str:
    """The release ``resource`` runs, empty for none."""
    return catalog_releases.release_of(resource.options)


def unfinished_option_changes(resource: resources_models.Resource):
    """The orders changing ``resource``'s options, its release included, that
    are not finished yet."""
    return orders_models.Order.objects.filter(
        resource=resource,
        type=OrderTypes.UPDATE,
        state__in=(*PENDING_ORDER_STATES, OrderStates.EXECUTING),
    ).filter(
        Q(attributes__new_options__isnull=False)
        | Q(attributes__old_options__isnull=False)
    )


def unfinished_change(resource: resources_models.Resource):
    """The orders changing ``resource``'s release that are not finished yet."""
    return unfinished_option_changes(resource).filter(
        attributes__new_options__has_key=catalog_releases.RELEASE_ATTRIBUTE
    )


def _settings_refusal(offering, settings) -> str | None:
    if not settings.enabled:
        return str(_("This offering has no releases."))
    unsupported = catalog_releases.integration_change_refusal(offering)
    if unsupported:
        return str(unsupported)
    if settings.upgrade_policy == catalog_releases.UPGRADE_NONE:
        return str(_("This offering does not allow changing the release."))
    return None


def _state_refusal(resource: resources_models.Resource) -> str | None:
    # An unfinished change is named first: it is usually why the resource is
    # not OK, and says what to wait for.
    if unfinished_change(resource).exists():
        return str(_("An order changing the release of this resource is not finished."))
    if unfinished_option_changes(resource).exists():
        return str(_("An order changing the options of this resource is not finished."))
    if resource.state != resources_models.Resource.States.OK:
        return str(_("The release can be changed only when the resource is OK."))
    return None


def change_refusal(resource: resources_models.Resource) -> str | None:
    """Why ``resource`` cannot move to another release now, whatever the
    release; None when it may move to any release the rules allow."""
    offering = resource.offering
    settings = catalog_releases.ReleaseSettings.of(offering)
    return _settings_refusal(offering, settings) or _state_refusal(resource)


def change_release[T](
    resource: resources_models.Resource,
    version: str,
    place: Callable[[resources_models.Resource, catalog_models.OfferingRelease], T],
) -> T:
    """Check that ``resource`` may move to release ``version`` and have
    ``place`` order the move, with the resource locked throughout.

    ``place`` gets the locked resource and the release, and places the order.
    """
    offering = resource.offering
    settings = catalog_releases.ReleaseSettings.of(offering)
    reason = _settings_refusal(offering, settings)
    if reason:
        raise ValidationError({"release_version": reason})
    with transaction.atomic():
        locked = resources_models.Resource.objects.select_for_update().get(
            pk=resource.pk
        )
        reason = _state_refusal(locked)
        if reason:
            raise IncorrectStateException(reason)
        release = catalog_releases.find(offering.releases.all(), version)
        if release is None:
            raise ValidationError(
                {"release_version": _("This offering has no release %s.") % version}
            )
        reason = catalog_releases.refusal(settings, current_release(locked), release)
        if reason:
            raise ValidationError({"release_version": reason})
        catalog_releases.lock_release(offering, release.version)
        return place(locked, release)
