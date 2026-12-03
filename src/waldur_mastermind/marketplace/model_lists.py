"""A resource's model selection: which of its offering's models it may call.

A resource's ``models`` option takes three forms: ``["*"]`` is every model,
``[]`` none, and anything else those names. An API key's ``allowed_models``
takes the same forms and is narrowed by its resource's selection
(``api_keys.key_models``). See docs/resource-api-keys.md.

A ``models`` option of multiple choice is a model selection on any offering:
it takes ``*``, a new resource starts on it, and an empty one means none, so an
offering that later turns on ``enable_api_key_provisioning`` finds its resources
already on every model. It narrows keys only under key management. A
single-choice ``models`` option has no room for ``*`` and narrows nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

if TYPE_CHECKING:
    # tach-ignore(type-only: annotations name the offering; nothing is imported at runtime)
    from waldur_mastermind.marketplace.catalog import models as catalog_models

# Alone in a list, it stands for every model, including ones the offering adds
# later.
ALL_MODELS = "*"
EVERY_MODEL = [ALL_MODELS]
# The resource option that holds the resource's selection.
OPTION = "models"


def models_option_in(resource_options: dict | None) -> dict | None:
    """The ``models`` option of these offering settings, when it is a model selection."""
    option = ((resource_options or {}).get("options") or {}).get(OPTION)
    if isinstance(option, dict) and option.get("type") == "select_string_multi":
        return option
    return None


def models_option(offering: catalog_models.Offering) -> dict | None:
    """The offering's ``models`` option, when it is a model selection."""
    return models_option_in(offering.resource_options)


def offered(resource_options: dict | None) -> list[str] | None:
    """The models these offering settings list, or None when they list none."""
    option = ((resource_options or {}).get("options") or {}).get(OPTION)
    choices = option.get("choices") if isinstance(option, dict) else None
    return choices if isinstance(choices, list) else None


def offered_models(offering: catalog_models.Offering) -> list[str] | None:
    """The models the offering lists, or None when it lists none."""
    return offered(offering.resource_options)


def selection(options: dict | None) -> list[str]:
    """The model selection held in a resource's option values.

    A resource that never chose, ordered before the option existed, is on every
    model, as it was when an empty selection still meant that.
    """
    value = (options or {}).get(OPTION)
    # An unset single choice may be stored as an empty string.
    if value is None or value == "":
        return list(EVERY_MODEL)
    if isinstance(value, str):
        return [value]
    return list(value)


def selection_options(offering: catalog_models.Offering, options: dict) -> dict:
    """Option metadata to validate values with: ``*`` is a choice too.

    ``options`` is the offering's resource or ordering option metadata; its own
    ``models`` entry gains ``*`` when the offering has a model selection, so an
    order form asking for the models takes ``*`` as the resource does.
    validate_selection refuses ``*`` next to a name, which a multiple choice
    cannot express.
    """
    if models_option(offering) is None:
        return options
    option = models_option_in({"options": options})
    if option is None or not isinstance(option.get("choices"), list):
        return options
    return {**options, OPTION: {**option, "choices": [*option["choices"], ALL_MODELS]}}


def validate_selection(offering: catalog_models.Offering, values: dict | None) -> None:
    """Refuse ``*`` anywhere but alone in a resource's model selection."""
    if models_option(offering) is None:
        return
    value = (values or {}).get(OPTION)
    if isinstance(value, list) and ALL_MODELS in value and value != EVERY_MODEL:
        raise serializers.ValidationError(
            {
                OPTION: _("%s stands for every model and must be the only entry.")
                % ALL_MODELS
            }
        )


def with_default_selection(offering: catalog_models.Offering, values: dict) -> dict:
    """A new resource's option values: on every model unless it chose."""
    if models_option(offering) is None or OPTION in values:
        return values
    return {**values, OPTION: list(EVERY_MODEL)}
