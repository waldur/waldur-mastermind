"""The models a resource's API keys may call.

A key's ``allowed_models`` narrows its resource's selection (``model_lists``):
``["*"]`` on a key is every model the resource allows, and the site agent
receives the effective list, the resource's selection and then the key's, less
any name the offering no longer lists, while the key keeps its own list as
chosen. A resource's selection narrows its keys only under key management.
See docs/resource-api-keys.md.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import TYPE_CHECKING

from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace.model_lists import EVERY_MODEL

from .options import ApiKeysPluginOptions

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog import models as catalog_models
    from waldur_mastermind.marketplace.resources import models as resources_models

    from . import models


def narrows(plugin_options: dict | None, resource_options: dict | None) -> bool:
    """Whether resource selections narrow keys under these offering settings."""
    return (
        ApiKeysPluginOptions.from_dict(plugin_options).enable_api_key_provisioning
        and model_lists.models_option_in(resource_options) is not None
    )


def narrows_keys(offering: catalog_models.Offering) -> bool:
    """Whether a resource's selection narrows its keys: under key management."""
    return narrows(offering.plugin_options, offering.resource_options)


def same(first: list[str], second: list[str]) -> bool:
    """Whether two model lists allow the same models; order does not count."""
    return sorted(first) == sorted(second)


def same_choices(first: list[str] | None, second: list[str] | None) -> bool:
    """Whether two offered lists (None: the offering lists none) are the same."""
    if first is None or second is None:
        return first is second
    return set(first) == set(second)


def allowed(
    plugin_options: dict | None, resource_options: dict | None, options: dict | None
) -> list[str]:
    """What a resource with these option values allows its keys under these
    offering settings: its selection under key management, every model otherwise.
    """
    if not narrows(plugin_options, resource_options):
        return list(EVERY_MODEL)
    return model_lists.selection(options)


def resource_models(resource: resources_models.Resource) -> list[str]:
    """The models a resource allows its keys."""
    offering = resource.offering
    return allowed(offering.plugin_options, offering.resource_options, resource.options)


def narrow(resource_list: list[str], key_list: list[str]) -> list[str]:
    """A key's list narrowed by its resource's: what the key can call."""
    if resource_list == EVERY_MODEL:
        return list(key_list)
    if key_list == EVERY_MODEL:
        return list(resource_list)
    return [model for model in key_list if model in resource_list]


def still_offered(names: list[str], choices: list[str] | None) -> list[str]:
    """``names`` less those the offering no longer lists.

    Every model stays every model: it covers what the offering lists now.
    Names are kept as stored, so a model the provider lists again comes back.
    """
    if names == EVERY_MODEL or choices is None:
        return list(names)
    return [model for model in names if model in choices]


def key_models(
    resource_list: list[str], key_list: list[str], choices: list[str] | None
) -> list[str]:
    """What a key can call: its list narrowed by its resource's, and by what
    the offering (``choices``) still lists.
    """
    return still_offered(narrow(resource_list, key_list), choices)


def effective_models(api_key: models.ResourceApiKey) -> list[str]:
    """The list the site agent applies for a key."""
    resource = api_key.resource
    return key_models(
        resource_models(resource),
        api_key.allowed_models,
        model_lists.offered_models(resource.offering),
    )


def disallowed_models(
    resource: resources_models.Resource,
    names: list[str],
    kept: Collection[str] = (),
) -> list[str]:
    """Those of ``names`` the resource does not allow, sorted.

    A resource on every model allows what the offering lists, or any name when
    the offering lists none; a name the offering no longer lists is allowed by
    no resource. ``kept`` are names the key already holds: a key
    keeps its list as chosen, so one the resource has since stopped allowing
    may be sent back unchanged.
    """
    choices = model_lists.offered_models(resource.offering)
    allowed_names = resource_models(resource)
    if allowed_names == EVERY_MODEL:
        if choices is None:
            return []
        allowed_names = choices
    return sorted(set(names) - set(still_offered(allowed_names, choices)) - set(kept))
