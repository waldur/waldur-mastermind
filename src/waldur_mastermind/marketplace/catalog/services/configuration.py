"""Offering configuration commands: overview, integration settings and the order and resource option forms."""

from __future__ import annotations

import datetime
import logging
from collections.abc import Collection
from typing import Any, cast

import reversion
from django.core.files import File
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.checklist import models as checklist_models
from waldur_core.core import events as domain_events
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import User
from waldur_core.structure import models as structure_models
from waldur_core.structure.executors import ServiceSettingsCreateExecutor
from waldur_core.structure.serializers import get_options_serializer_class
from waldur_mastermind.marketplace import dependents, plugins
from waldur_mastermind.marketplace import option_registry as option_types
from waldur_mastermind.marketplace.catalog import (
    agent_configuration as agent_configuration_policy,
)
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_checks, releases
from waldur_mastermind.marketplace.catalog import (
    provider_accounts as provider_accounts_policy,
)
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    option_order,
)
from waldur_mastermind.marketplace.catalog.services._common import (
    OfferingActor,
    _lock_offering,
)
from waldur_mastermind.marketplace.enums import (
    SWAPPABLE_OFFERING_TYPES,
    normalize_offering_type,
)

logger = logging.getLogger(__name__)


def update_offering_overview(
    *, offering: catalog_models.Offering, changes: dict[str, Any]
) -> catalog_models.Offering:
    """Write the overview fields in ``changes`` (name, descriptions, links,
    slug, backend id) onto ``offering``; returns the offering as saved.

    Only those columns are written, onto the copy read under the lock, so a
    concurrent change to another column is kept.
    """
    return _write_columns(offering, changes)


def _write_columns(
    offering: catalog_models.Offering, changes: dict[str, Any]
) -> catalog_models.Offering:
    """Write ``changes`` onto the copy of ``offering`` read under the lock,
    and only those columns, so a concurrent change to another column is
    kept."""
    with transaction.atomic():
        offering = _lock_offering(offering)
        for field, value in changes.items():
            setattr(offering, field, value)
        offering.save(update_fields=sorted({*changes, "modified"}))
    return offering


def update_offering_location(
    *, offering: catalog_models.Offering, latitude: float, longitude: float
) -> catalog_models.Offering:
    """Place ``offering`` on the map."""
    return _write_columns(offering, {"latitude": latitude, "longitude": longitude})


def update_offering_category(
    *, offering: catalog_models.Offering, category: catalog_models.Category
) -> catalog_models.Offering:
    """File ``offering`` under ``category``."""
    return _write_columns(offering, {"category": category})


def change_offering_type(
    *, offering: catalog_models.Offering, offering_type: str
) -> catalog_models.Offering:
    """Swap ``offering`` between the basic and the site-agent type; the
    legacy site-agent name is stored as the canonical one."""
    offering_type = normalize_offering_type(offering_type)
    if offering_type not in SWAPPABLE_OFFERING_TYPES:
        raise serializers.ValidationError(
            {"type": _("Offering type %s cannot be swapped to.") % offering_type}
        )
    with transaction.atomic():
        offering = _lock_offering(offering)
        offering_checks.check_offering_type_swap(offering)
        offering.type = offering_type
        offering.save(update_fields=["type", "modified"])
    return offering


def set_offering_compliance_checklist(
    *,
    offering: catalog_models.Offering,
    checklist: checklist_models.Checklist | None,
) -> catalog_models.Offering:
    """Ask the offering's consumers to fill in ``checklist``; ``None`` asks
    for none."""
    return _write_columns(offering, {"compliance_checklist": checklist})


def update_offering_backend_id_rules(
    *, offering: catalog_models.Offering, backend_id_rules: dict[str, Any]
) -> catalog_models.Offering:
    """Replace the rules a resource backend id of ``offering`` must follow
    (format and uniqueness scope); the caller has validated them with
    ``catalog.offering_checks.check_backend_id_rules``."""
    return _write_columns(offering, {"backend_id_rules": backend_id_rules})


def set_offering_backend_metadata(
    *, offering: catalog_models.Offering, backend_metadata: dict[str, Any]
) -> catalog_models.Offering:
    """Replace what the backend (the site agent, say) reports about
    ``offering``."""
    return _write_columns(offering, {"backend_metadata": backend_metadata})


def update_offering_attributes(
    *,
    offering: catalog_models.Offering,
    attributes: dict[str, Any],
    user: User,
) -> catalog_models.Offering:
    """Replace the category attributes of ``offering``, recording a revision
    by ``user``; the caller has validated them against the category."""
    with transaction.atomic(), reversion.create_revision():
        offering = _lock_offering(offering)
        offering.attributes = attributes
        offering.save(update_fields=["attributes", "modified"])
        reversion.set_user(user)
        reversion.set_comment("Offering attributes have been updated via REST API")
    return offering


OFFERING_IMAGE_FIELDS = frozenset({"thumbnail", "image"})


def set_offering_image(
    *, offering: catalog_models.Offering, field: str, image: File
) -> catalog_models.Offering:
    """Store ``image`` as the offering's ``thumbnail`` or main ``image``."""
    _check_image_field(field)
    return _write_columns(offering, {field: image})


def remove_offering_image(
    *, offering: catalog_models.Offering, field: str
) -> catalog_models.Offering:
    """Clear the offering's ``thumbnail`` or main ``image``; the file leaves
    storage once the change is committed."""
    _check_image_field(field)
    with transaction.atomic():
        offering = _lock_offering(offering)
        stored = getattr(offering, field)
        if stored:
            storage, name = stored.storage, stored.name
            transaction.on_commit(lambda: storage.delete(name))
        setattr(offering, field, None)
        offering.save(update_fields=[field, "modified"])
    return offering


def _check_image_field(field: str) -> None:
    if field not in OFFERING_IMAGE_FIELDS:
        raise ValueError(f"{field} is not an image of an offering.")


def set_offering_organization_groups(
    *, offering: catalog_models.Offering, organization_groups
) -> None:
    """Make ``offering`` available to these organization groups only; none
    makes it available to all."""
    with transaction.atomic():
        offering = _lock_offering(offering)
        offering.organization_groups.clear()
        if organization_groups:
            offering.organization_groups.add(*organization_groups)


def set_offering_profile(
    *,
    offering: catalog_models.Offering,
    profile: catalog_models.OfferingProfile | None,
) -> catalog_models.Offering:
    """Make the roles of ``profile`` assignable on ``offering``; ``None``
    unbinds it. Returns the offering as saved."""
    return _write_columns(offering, {"profile": profile})


def set_offering_group(
    *,
    offering: catalog_models.Offering,
    offering_group: catalog_models.OfferingGroup | None,
) -> catalog_models.Offering:
    """File ``offering`` under ``offering_group``; ``None`` takes it out.
    Returns the offering as saved.

    The group must belong to the offering's organization, checked on the
    copy read under the lock.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        if offering_group is not None and offering_group.customer != offering.customer:
            raise rf_exceptions.ValidationError(
                {
                    "offering_group": _(
                        "Offering group must belong to the same customer as the offering."
                    )
                }
            )
        offering.offering_group = offering_group
        offering.save(update_fields=["offering_group", "modified"])
    return offering


def set_offering_tags(*, offering: catalog_models.Offering, tags) -> None:
    """Tag ``offering`` with ``tags`` and nothing else."""
    with transaction.atomic():
        offering = _lock_offering(offering)
        offering.tags.clear()
        if tags:
            offering.tags.add(*tags)


def save_offering_user_attribute_config(
    *, offering: catalog_models.Offering, changes: dict[str, Any]
) -> catalog_models.OfferingUserAttributeConfig:
    """Write ``changes`` onto which user attributes ``offering`` shares with
    its provider, creating the configuration on first write.

    A new configuration starts from the deployment's default exposure flags,
    so a partial first write does not expose what the defaults hide. The
    offering lock makes two first writes create one configuration.
    """
    model = catalog_models.OfferingUserAttributeConfig
    with transaction.atomic():
        offering = _lock_offering(offering)
        config = model.objects.filter(offering=offering).first()
        if config is None:
            return model.objects.create(
                **{**model.get_default_exposure_flags(), **changes},
                offering=offering,
            )
        for field, value in changes.items():
            setattr(config, field, value)
        config.save()
    return config


def update_offering_integration(
    *,
    offering: catalog_models.Offering,
    changes: dict[str, Any],
    actor: OfferingActor,
    joining_offerings: Collection[catalog_models.Offering] | None = None,
) -> catalog_models.Offering:
    """Merge the integration settings in ``changes`` into ``offering``;
    returns the offering as saved.

    ``changes`` holds what ``OfferingIntegrationUpdateSerializer`` validated:
    ``plugin_options`` and ``secret_options`` merged key by key,
    ``agent_configuration`` replaced whole, ``service_attributes`` for the
    backing service settings, and plain fields such as ``backend_id``.
    ``joining_offerings``, when the offering moves into its provider's shared
    accounts, are the offerings sharing them afterwards; their accounts are
    backed with the provider's.

    The options columns are re-read under the lock, so what is merged into
    and checked against is what is stored now; only the columns this call
    changes are written.
    """
    changes = dict(changes)
    with transaction.atomic():
        offering = _lock_offering(offering)
        update_fields = {"modified"}
        agent_configuration_changed = False
        if "agent_configuration" in changes:
            agent_configuration = changes.pop("agent_configuration")
            stored = offering.agent_configuration
            policy = agent_configuration_policy.get()
            policy.authorize(actor.request, offering, None, stored, agent_configuration)
            agent_configuration_changed = agent_configuration != stored
            policy.validate(
                offering.type,
                agent_configuration,
                offering.components.values_list("type", flat=True),
            )
            offering.agent_configuration = agent_configuration
            update_fields.add("agent_configuration")
        _update_service_attributes(offering, changes)
        update_fields |= _merge_secret_options(offering, changes)
        update_fields |= _merge_plugin_options(offering, changes)
        for attr, value in changes.items():
            setattr(offering, attr, value)
            update_fields.add(attr)
        offering.save(update_fields=sorted(update_fields))
        if agent_configuration_changed:
            agent_configuration_policy.get().record_change(offering, actor.user)
        if joining_offerings:
            # Validation refused an ambiguous switch; a clean one still has to
            # back the offering's existing accounts, or they would stay
            # per-offering while only new ones share the provider account.
            adopted = provider_accounts_policy.get().adopt(
                offering.service_provider, offerings=list(joining_offerings)
            )
            logger.info(
                "Offering %s joined its provider's accounts; adopted %s",
                offering,
                adopted,
            )
    return offering


def _update_service_attributes(offering, changes) -> None:
    service_attributes = changes.pop("service_attributes", {})
    # Only a change that names the certificate changes it.
    certificate = changes.get("secret_options", {}).get("openstack_api_tls_certificate")
    update_or_create_service_settings_for_offering(
        offering, service_attributes, certificate
    )
    if offering.scope and offering.scope.state == CoreStates.CREATION_SCHEDULED:
        scope = offering.scope
        transaction.on_commit(lambda: ServiceSettingsCreateExecutor.execute(scope))


def _merge_secret_options(offering, changes) -> set[str]:
    """Merge the sent secret options; returns the columns to save."""
    secret_options = changes.pop("secret_options", {})
    for key, value in secret_options.items():
        offering.secret_options[key] = value
    return {"secret_options"} if secret_options else set()


def _merge_plugin_options(offering, changes) -> set[str]:
    """Merge the sent plugin options; returns the columns to save."""
    plugin_options = changes.pop("plugin_options", {})
    for key, value in plugin_options.items():
        if value == "" and key in catalog_models.Offering.ACCOUNT_SETTING_DEFAULTS:
            # Options are merged key by key, so leaving a key out keeps it;
            # a blank account setting is how its override is removed and
            # the provider value inherited again.
            offering.plugin_options.pop(key, None)
            continue
        if key == "grace_period_days" and value is None:
            # Null clears the offering length so the project clock is
            # inherited again. Storing JSON null would look set.
            offering.plugin_options.pop(key, None)
            continue
        if isinstance(value, datetime.date | datetime.datetime):
            value = value.isoformat()
        offering.plugin_options[key] = value
    if "grace_period_days" in plugin_options:
        # The new key replaces the legacy flag. Left behind, a true flag
        # would keep the offering at 0 once the length is cleared, while
        # the length reads as inherited.
        offering.plugin_options.pop("disable_grace_period", None)
    return {"plugin_options"} if plugin_options else set()


def update_or_create_service_settings_for_offering(
    offering: catalog_models.Offering,
    service_attributes: dict,
    certificate: str | None = None,
):
    """Create the service settings backing ``offering`` if its type has a
    service and it has none, and write ``service_attributes`` and the API
    ``certificate`` onto them."""
    service_type = plugins.manager.get_service_type(offering.type)

    if not service_type:
        return

    if not offering.scope:
        offering.scope = structure_models.ServiceSettings.objects.create(
            name=offering.name,
            customer=offering.customer,
            type=service_type,
            shared=offering.shared,
        )
        # The scope only: a whole-row save would put back the caller's copy of
        # every other column.
        offering.save(update_fields=["content_type", "object_id", "modified"])

    scope = cast(structure_models.ServiceSettings, offering.scope)
    # A JSON field, which the model stubs type as text.
    scope_options = cast(dict[str, Any], scope.options)
    # None leaves the certificate alone: the integration form edits one field
    # at a time, and an edit of any other field used to clear it.
    if certificate:
        scope_options["certificate"] = certificate
    elif certificate is not None:
        scope_options.pop("certificate", None)

    scope.save()

    if not service_attributes:
        return

    options_serializer_class = get_options_serializer_class(service_type)
    options_serializer = options_serializer_class(
        instance=scope, data=service_attributes
    )
    for field in options_serializer.fields.values():
        field.required = False
        field.default = serializers.empty
    options_serializer.is_valid(raise_exception=True)
    update_fields = set()
    for key in (
        "backend_url",
        "username",
        "password",
        "domain",
        "token",
        "options",
    ):
        if key not in service_attributes and key != "options":
            continue
        value = options_serializer.validated_data.get(key)
        if value == serializers.empty:
            continue
        if key == "options":
            if isinstance(value, dict):
                scope_options.update(value)
        else:
            setattr(scope, key, value)
        update_fields.add(key)
    if update_fields:
        scope.save(update_fields=update_fields)


def update_offering_options(
    *, offering: catalog_models.Offering, options: dict[str, Any]
) -> catalog_models.Offering:
    """Replace the order form ``options`` of ``offering``; returns the
    offering as saved.

    Resource options that follow an order option (a formula input, egress
    rules) are paired with the new order options in the same write.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        resource_options = _paired(offering.resource_options, options.get("options"))
        if resource_options is not None:
            offering.resource_options = resource_options
        offering.options = options
        offering.save()
        domain_events.publish(
            catalog_events.OfferingResourceOptionsChanged(offering=offering)
        )
    return offering


def update_offering_resource_options(
    *,
    offering: catalog_models.Offering,
    resource_options: dict[str, Any],
    actor: User | None = None,
) -> catalog_models.Offering:
    """Replace the resource report form ``resource_options`` of ``offering``;
    returns the offering as saved.

    A paired resource option may be dropped only while nothing depending on
    it forbids it for ``actor`` (resources holding a value changed since
    ordering, say).
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        order_options = (offering.options or {}).get("options")
        resource_options = _paired(resource_options, order_options)
        _check_options_stay_paired(offering, resource_options, order_options, actor)
        offering.resource_options = resource_options
        offering.save()
        # Resources created before a k8s_egress_rules option was added get
        # the rules they were ordered with.
        domain_events.publish(
            catalog_events.OfferingResourceOptionsChanged(offering=offering)
        )
    return offering


def _check_options_stay_paired(offering, resource_options, order_options, actor):
    """Refuse forms that end a pairing ``offering`` has while something
    depending on it forbids that for ``actor``."""
    removed = derived_limits.paired_resource_options(
        offering.resource_options, (offering.options or {}).get("options")
    ) - derived_limits.paired_resource_options(resource_options, order_options)
    for name in sorted(removed):
        refusing = dependents.refusals(
            dependents.Changes.OPTION_UNPAIRED,
            dependents.OfferingOption(offering, name),
            actor,
        )
        if refusing:
            raise rf_exceptions.ValidationError(
                {"resource_options": [dependents.summary(refusing)]}
            )


def _paired(resource_options, order_options):
    """``resource_options`` with the options that follow ``order_options``."""
    return option_types.pair_resource_options(resource_options, order_options)


def normalize_offering_options(data: dict[str, Any]) -> dict[str, Any]:
    """``data`` with its ``options`` and ``resource_options`` normalized.

    For offering fields copied from elsewhere (another Waldur, a preset)
    without going through ``OfferingOptionsSerializer``: each field gets the
    ``order`` that ``option_order.normalize_options_order`` gives it.
    """
    return {
        **data,
        **{
            key: option_order.normalize_options_order(data[key])
            for key in option_order.OPTION_FIELDS
            if key in data
        },
    }


def without_unpublished_release(offering, values: dict[str, Any]) -> dict[str, Any]:
    """Option ``values`` without a release while ``offering`` publishes none.

    For values kept to order later, such as a resource request made through
    a call: the order would refuse a release the offering does not publish.
    """
    if releases.ReleaseSettings.of(offering).enabled:
        return values
    return releases.without_release(values)
