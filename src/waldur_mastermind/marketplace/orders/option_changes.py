"""The option values an option-change order sets on its resource."""

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import get_hidden_options, validate_options
from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.resources import option_references


def clean_option_change(order, new_options, lock=True, user=None):
    """``new_options`` of an option-change order, checked as update_options
    checks a change: known options, values offered and not hidden, and unique
    ones free. Returns them transformed, as stored.

    ``new_options`` carries the resource's full option set, so uniqueness is
    checked only for what changes: a value the resource already held, even one
    it shares with another resource from before the option was made unique,
    must not block an unrelated change. Pending update orders reserve their
    values, so with ``lock`` the check runs under the offering lock, which the
    caller's transaction holds until the order is saved.
    """
    if not isinstance(new_options, dict):
        raise serializers.ValidationError(
            {"new_options": _("Expected an object of option values.")}
        )
    # The release an order moves to was checked by switch_release, under the
    # offering's rules: an edit may repeat it, not change it, and it is no
    # resource option of the offering's to validate. Another option change
    # may repeat the release the resource runs, as a client sending the whole
    # option set does, and leaves it out.
    placed = (order.attributes or {}).get("new_options") or {}
    current_options = (order.resource.options if order.resource else None) or {}
    if catalog_releases.is_release_change(order.attributes):
        new_options = catalog_releases.check_options_keep_release(placed, new_options)
        # A release change holds only the release.
        if new_options:
            raise serializers.ValidationError(
                {
                    "new_options": _(
                        "A release change cannot change other options. Order "
                        "them separately."
                    )
                }
            )
        return {catalog_releases.RELEASE_ATTRIBUTE: catalog_releases.release_of(placed)}
    new_options = catalog_releases.check_options_keep_release(
        current_options, new_options
    )
    resource_options = order.offering.resource_options
    if not resource_options or not resource_options.get("options"):
        raise serializers.ValidationError(
            _("Metadata for resource options is not defined.")
        )
    options = resource_options["options"]
    hidden = get_hidden_options(options, {**current_options, **new_options})
    cleaned = validate_options(
        model_lists.selection_options(order.offering, options),
        new_options,
        optional=True,
        hidden=hidden,
        stored={
            **((order.resource.attributes if order.resource else None) or {}),
            **current_options,
        },
    )
    model_lists.validate_selection(order.offering, new_options)
    cleaned = option_references.check_resource_references(
        options,
        cleaned,
        order.project,
        provider=order.offering.customer,
        # The customer's edit refers only to resources its user can see.
        user=user,
        stored=current_options,
    )
    if lock:
        orders_unique_options.lock_offering_for_unique_options(order.offering, options)
    orders_unique_options.validate_unique_options(
        order.offering,
        options,
        {
            key: value
            for key, value in cleaned.items()
            if current_options.get(key) != value
        },
        "options",
        exclude_resource=order.resource,
    )
    return cleaned
