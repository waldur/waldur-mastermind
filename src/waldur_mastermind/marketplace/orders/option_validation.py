"""Unified validation pipeline for offering order and resource option sets.

Orders, resources, cart items, and calls/proposals all validate option values
against an offering's ``options`` or ``resource_options``. Before this module,
each caller assembled the same multi-step pipeline by hand (hidden options,
model-list ``*`` injection and validation, ``validate_options``, secret
extraction and stripping, project-scoped option-type checks, resource
references, and uniqueness checks).

Centralizing the pipeline here gives every caller one domain service so new
cross-cutting option rules are wired in one place.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.common import option_types
from waldur_mastermind.common.serializers import (
    get_hidden_options,
    get_submitted_secrets,
    validate_options,
)
from waldur_mastermind.marketplace import model_lists
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog.options import secret_options
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.resources import option_references

if TYPE_CHECKING:
    from waldur_core.core.models import User
    from waldur_core.structure import models as structure_models
    from waldur_mastermind.marketplace.catalog import models as catalog_models


@dataclass(frozen=True)
class ValidatedOptions:
    """Cleaned option values, extracted secrets, and hidden option names."""

    values: Any
    secrets: dict[str, str]
    hidden: frozenset[str] = frozenset()


def strip_option_secrets(offering: catalog_models.Offering, attributes: Any) -> Any:
    """Return ``attributes`` with every secret option of ``offering`` removed."""
    return secret_options.strip_secrets(offering, attributes)


def _check_project_options(
    offering: catalog_models.Offering,
    options: dict[str, Any],
    values: Any,
    project: structure_models.Project,
    *,
    user: User | None = None,
    enforce_limits: bool = True,
    stored: dict[str, Any] | None = None,
) -> Any:
    values = option_types.run_project_checks(
        options, values, project, enforce_limits=enforce_limits
    )
    return option_references.check_resource_references(
        options,
        values,
        project,
        provider=offering.customer,
        user=user,
        stored=stored,
    )


def _validate_option_set(
    offering: catalog_models.Offering,
    options: dict[str, Any],
    values: Any,
    *,
    optional: bool = False,
    base_values: dict[str, Any] | None = None,
    stored: dict[str, Any] | None = None,
    project: structure_models.Project | None = None,
    user: User | None = None,
    enforce_limits: bool = True,
    trust_provider_end: bool = False,
    strip_secrets: bool = True,
) -> ValidatedOptions:
    if base_values is not None:
        merged = {**base_values, **(values if isinstance(values, dict) else {})}
        hidden = get_hidden_options(options, merged)
    else:
        hidden = get_hidden_options(options, values)

    cleaned = validate_options(
        model_lists.selection_options(offering, options),
        values,
        optional=optional,
        hidden=hidden,
        stored=stored,
        trust_provider_end=trust_provider_end,
    )
    model_lists.validate_selection(offering, cleaned)
    secrets = get_submitted_secrets(options, values, hidden)

    if project is not None:
        reference_stored = base_values if base_values is not None else stored
        cleaned = _check_project_options(
            offering,
            options,
            cleaned,
            project,
            user=user,
            enforce_limits=enforce_limits,
            stored=reference_stored,
        )

    if strip_secrets:
        cleaned = secret_options.strip_secrets(offering, cleaned)

    return ValidatedOptions(values=cleaned, secrets=secrets, hidden=frozenset(hidden))


def check_order_project_options(
    offering: catalog_models.Offering,
    attributes: dict[str, Any],
    project: structure_models.Project,
    *,
    user: User | None = None,
    enforce_limits: bool = True,
    stored: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run project-scoped option checks on already-cleaned order ``attributes``."""
    options = (offering.options or {}).get("options") or {}
    if not options:
        return attributes
    return _check_project_options(
        offering,
        options,
        attributes,
        project,
        user=user,
        enforce_limits=enforce_limits,
        stored=stored,
    )


def validate_order_options(
    offering: catalog_models.Offering,
    attributes: Any,
    *,
    optional: bool = False,
    base_values: dict[str, Any] | None = None,
    stored: dict[str, Any] | None = None,
    project: structure_models.Project | None = None,
    user: User | None = None,
    enforce_limits: bool = True,
    strip_secrets: bool = True,
) -> ValidatedOptions:
    """Validate submitted values against ``offering.options``."""
    options = (offering.options or {}).get("options") or {}
    if not options:
        cleaned = (
            secret_options.strip_secrets(offering, attributes)
            if strip_secrets
            else attributes
        )
        return ValidatedOptions(values=cleaned, secrets={})
    return _validate_option_set(
        offering,
        options,
        attributes,
        optional=optional,
        base_values=base_values,
        stored=stored,
        project=project,
        user=user,
        enforce_limits=enforce_limits,
        strip_secrets=strip_secrets,
    )


def validate_resource_options(
    offering: catalog_models.Offering,
    values: dict[str, Any],
    *,
    project: structure_models.Project,
    current_options: dict[str, Any] | None = None,
    resource_attributes: dict[str, Any] | None = None,
    user: User | None = None,
    trust_provider_end: bool = False,
    check_unique: bool = True,
    lock_unique: bool = False,
    exclude_resource: Any = None,
) -> ValidatedOptions:
    """Validate submitted values against ``offering.resource_options``."""
    resource_options = offering.resource_options
    if not resource_options or not resource_options.get("options"):
        raise serializers.ValidationError(
            _("Metadata for resource options is not defined.")
        )
    options = resource_options["options"]
    current = current_options or {}
    result = _validate_option_set(
        offering,
        options,
        values,
        optional=True,
        base_values=current,
        stored={**(resource_attributes or {}), **current},
        project=project,
        user=user,
        trust_provider_end=trust_provider_end,
        strip_secrets=True,
    )
    if check_unique:
        if lock_unique:
            orders_unique_options.lock_offering_for_unique_options(offering, options)
        changed = {
            key: value
            for key, value in result.values.items()
            if current.get(key) != value
        }
        orders_unique_options.validate_unique_options(
            offering,
            options,
            changed,
            "options",
            exclude_resource=exclude_resource,
        )
    return result


def validate_deferred_order_options(
    offering: catalog_models.Offering,
    attributes: Any,
) -> Any:
    """Validate order option values when no ordering project exists yet.

    Used by calls, proposals, and resource templates: types, patterns, and
    transforms are checked and applied, required flags are left for ordering,
    unpublished releases are dropped, secrets are stripped, and options that
    require an ordering project (project-checked types and resource references)
    are refused.
    """
    options = (offering.options or {}).get("options") or {}
    if not options or not attributes:
        return secret_options.strip_secrets(offering, attributes)
    try:
        values = validate_order_options(offering, attributes, optional=True).values
    except serializers.ValidationError as error:
        raise serializers.ValidationError({"attributes": error.detail})
    if not catalog_releases.ReleaseSettings.of(offering).enabled:
        values = catalog_releases.without_release(values)
    for name in option_types.project_checked_options(options):
        if values.get(name) is not None:
            raise serializers.ValidationError(
                {
                    "attributes": {
                        name: _(
                            "A cluster on sites or VPCs the customer picks cannot "
                            "be requested through a call."
                        )
                    }
                }
            )
    for name in option_references.get_resource_reference_options(options):
        if values.get(name) or options[name].get("required"):
            raise serializers.ValidationError(
                {
                    "attributes": {
                        name: _(
                            "A reference to existing resources cannot be "
                            "requested through a call."
                        )
                    }
                }
            )
    return values
