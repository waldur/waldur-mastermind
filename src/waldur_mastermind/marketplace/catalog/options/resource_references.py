"""The offerings a resource_reference input may name.

Only the provider's own offerings: a reference shows the provider the name
of the customer's resource, which another provider's offering would leak.
Which resources an order refers to is checked where its project is known
(marketplace.resources.option_references).
"""

import uuid

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common.serializers import RESOURCE_REFERENCE_FIELD_TYPE
from waldur_mastermind.marketplace.catalog import models as catalog_models


def _hex(value):
    try:
        return uuid.UUID(str(value)).hex
    except (TypeError, ValueError, AttributeError):
        return None


def _refuse(name, message):
    raise serializers.ValidationError(
        {"options": {name: {"resource_reference_config": {"offering_uuids": message}}}}
    )


def check_offering_references(options, customer):
    """Every offering a resource_reference option names must be one of
    ``customer``'s. ``options`` is an offering's options or resource_options,
    possibly imported as given, so the settings are read defensively and the
    UUIDs stored normalized; errors are keyed as the option serializer keys
    them."""
    fields = (options or {}).get("options") or {}
    for name, option in fields.items():
        if (
            not isinstance(option, dict)
            or option.get("type") != RESOURCE_REFERENCE_FIELD_TYPE
        ):
            continue
        config = option.get("resource_reference_config")
        if not isinstance(config, dict) or not isinstance(
            config.get("offering_uuids"), list
        ):
            _refuse(name, _("Choose the offerings whose resources this input accepts."))
        normalized = [_hex(value) for value in config["offering_uuids"]]
        if not normalized or None in normalized:
            _refuse(name, _("Each offering must be given by its UUID."))
        own = (
            {
                value.hex
                for value in catalog_models.Offering.objects.filter(
                    uuid__in=normalized, customer=customer
                ).values_list("uuid", flat=True)
            }
            if customer
            else set()
        )
        foreign = [value for value in normalized if value not in own]
        if foreign:
            _refuse(
                name,
                _("Offering %s is not one of this service provider's offerings.")
                % foreign[0],
            )
        config["offering_uuids"] = list(dict.fromkeys(normalized))
