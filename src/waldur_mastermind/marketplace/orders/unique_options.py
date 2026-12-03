"""Unique option values: a value one resource of an offering holds, or one of its
resources' create or pending update orders claims, no other may take.
"""

from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes, ResourceStates
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.resources import models as resources_models


def get_unique_options(options):
    """Names of the options whose values must be unique across the offering."""
    return [
        name
        for name, option in (options or {}).items()
        if isinstance(option, dict) and option.get("unique")
    ]


def _unique_option_candidates(option, value):
    """Stored forms of a value that count as the same value.

    Attributes are stored as submitted, so an integer option may hold 5 or "5".
    """
    if option.get("type") == "integer":
        try:
            number = int(value)
        except (TypeError, ValueError):
            return [value]
        return [number, str(number)]
    return [value]


# Update orders whose new_options have not been written to the resource yet.
PENDING_UPDATE_ORDER_STATES = (
    OrderStates.PENDING_CONSUMER,
    OrderStates.PENDING_PROVIDER,
    OrderStates.PENDING_PROJECT,
    OrderStates.PENDING_START_DATE,
    OrderStates.EXECUTING,
)


def validate_unique_options(
    offering, options, values, field, exclude_resource=None, exclude_order=None
):
    """Reject option values that another live resource of the offering holds.

    `field` is "attributes" for the order form options and "options" for the
    resource options. A resource counts until it is terminated. That includes
    an ERRED one, which may still exist in the backend; a create order that
    errs before the backend created anything, and a rejected or canceled one,
    terminates its resource and so frees the value.

    For "attributes" the create orders of live resources are checked as well:
    an edited create order copies its attributes onto its resource (see
    copy_order_attributes_to_resource), but orders edited before that did not.
    For "options" the pending update orders of live resources are checked too:
    their new_options are written only when they complete, and until then
    they must reserve the value.

    Callers that write the values must hold a lock on the offering row (see
    lock_offering_for_unique_options), or two requests can both pass.
    """
    if not isinstance(values, dict):
        return
    options = options or {}
    resources = resources_models.Resource.objects.filter(offering=offering).exclude(
        state=ResourceStates.TERMINATED
    )
    orders = orders_models.Order.objects.filter(
        offering=offering, type=OrderTypes.CREATE, resource__in=resources
    )
    update_orders = orders_models.Order.objects.filter(
        offering=offering,
        type=OrderTypes.UPDATE,
        state__in=PENDING_UPDATE_ORDER_STATES,
        resource__in=resources,
    )
    if exclude_resource is not None:
        resources = resources.exclude(pk=exclude_resource.pk)
        orders = orders.exclude(resource=exclude_resource)
        update_orders = update_orders.exclude(resource=exclude_resource)
    if exclude_order is not None:
        orders = orders.exclude(pk=exclude_order.pk)
        update_orders = update_orders.exclude(pk=exclude_order.pk)

    errors = {}
    for name in get_unique_options(options):
        value = values.get(name)
        if value is None or value == "":
            continue
        candidates = _unique_option_candidates(options[name], value)
        query = Q()
        for candidate in candidates:
            query |= Q(**{f"{field}__contains": {name: candidate}})
        taken = resources.filter(query).exists()
        if not taken and field == "attributes":
            taken = orders.filter(query).exists()
        if not taken and field == "options":
            pending = Q()
            for candidate in candidates:
                pending |= Q(attributes__new_options__contains={name: candidate})
            taken = update_orders.filter(pending).exists()
        if taken:
            errors[name] = _(
                "This value is already used by another resource of this offering."
            )
    if errors:
        raise rf_exceptions.ValidationError(errors)


def lock_offering_for_unique_options(offering, *option_sets):
    """Serialise writers of unique option values for one offering.

    Takes a row lock only when one of the option sets has a unique option, so
    offerings without them are not slowed down. Must run inside a transaction.
    """
    if any(get_unique_options(options) for options in option_sets):
        catalog_models.Offering.objects.select_for_update().filter(
            pk=offering.pk
        ).first()
