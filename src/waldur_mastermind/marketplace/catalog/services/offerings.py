"""Offering lifecycle commands: create, change state, delete and move an offering."""

from __future__ import annotations

import logging
from typing import Any, Literal

import reversion
from django.db import transaction
from django.db.models import QuerySet
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import events as domain_events
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.marketplace import dependents, plugins
from waldur_mastermind.marketplace.catalog import (
    agent_configuration as agent_configuration_policy,
)
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.services._common import (
    OfferingActor,
    _lock_offering,
)
from waldur_mastermind.marketplace.catalog.services.plans import create_plan
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
)

logger = logging.getLogger(__name__)


OfferingStateAction = Literal[
    "activate",
    "draft",
    "pause",
    "unpause",
    "make_unavailable",
    "make_available",
    "archive",
]


OFFERING_STATE_ACTIONS: tuple[OfferingStateAction, ...] = (
    "activate",
    "draft",
    "pause",
    "unpause",
    "make_unavailable",
    "make_available",
    "archive",
)


# The state changes that stop an offering from taking orders.
WITHDRAWING_ACTIONS: frozenset[OfferingStateAction] = frozenset(
    {"archive", "pause", "draft", "make_unavailable"}
)


def create_offering(
    *, data: dict[str, Any], actor: OfferingActor
) -> catalog_models.Offering:
    """Create an offering from ``data``, as ``OfferingCreateSerializer``
    validated it, with its components, their limits and its plans.

    ``components`` in ``data`` that the offering type provides are its
    plugin components, the rest custom ones; ``limits`` set the bounds of the
    plugin components. An agent configuration is recorded as set by
    ``actor``. All of it is created, or none.
    """
    data = dict(data)
    structure_utils.check_customer_blocked_or_archived(data["customer"])
    plans = data.pop("plans", [])
    limits = data.pop("limits", {})
    if not limits:
        custom_components = []
        limits = {}
        plugin_types = {
            component.type for component in plugins.manager.get_components(data["type"])
        }
        for component in data.pop("components", []):
            if component["type"] in plugin_types:
                limits[component["type"]] = component
            else:
                custom_components.append(component)
    else:
        custom_components = data.pop("components", [])

    agent_configuration = data.pop("agent_configuration", None)
    plugin_options = data.get("plugin_options")
    if plugin_options and "grace_period_days" in plugin_options:
        # The new key replaces the legacy flag; null means inherit.
        plugin_options.pop("disable_grace_period", None)
        if plugin_options["grace_period_days"] is None:
            plugin_options.pop("grace_period_days")
    with transaction.atomic():
        offering = catalog_models.Offering.objects.create(**data)
        if agent_configuration is not None:
            offering.agent_configuration = agent_configuration
            offering.save(update_fields=["agent_configuration"])
            if agent_configuration:
                agent_configuration_policy.get().record_change(offering, actor.user)
        catalog_utils.create_offering_components(offering, custom_components)
        if limits:
            _set_plugin_component_limits(offering, limits)
        for plan_data in plans:
            create_plan(offering, plan_data)
    return offering


def _set_plugin_component_limits(offering, limits) -> None:
    for key, values in limits.items():
        min_value = values.get("min_value") or values.get("min")
        max_value = values.get("max_value") or values.get("max")
        max_available_limit = values.get("max_available_limit")

        limit_decimal_places = values.get("limit_decimal_places", 0)
        # A component whose type matches a plugin fixed component is routed
        # here rather than through create_offering_component, so without
        # this the precision a provider asked for was dropped in silence.
        catalog_limits.validate_component_precision_is_supported(
            offering.type, limit_decimal_places
        )

        catalog_models.OfferingComponent.objects.filter(
            offering=offering, type=key
        ).update(
            min_value=min_value,
            max_value=max_value,
            max_available_limit=max_available_limit,
            limit_decimal_places=limit_decimal_places,
            article_code=values.get("article_code", ""),
        )


def save_offering_from_admin(*, offering: catalog_models.Offering) -> None:
    """Save ``offering`` as the Django admin's change form edited it.

    Staff edit any field there, so the whole row is saved, as
    ``ModelAdmin.save_model`` saves it; the admin's revision wraps the save.
    """
    offering.save()


def delete_offering_from_admin(*, offering: catalog_models.Offering) -> None:
    """Delete ``offering`` as the Django admin's delete view deletes it.

    Unlike ``delete_offering`` it runs no ``dependents`` guard: the admin
    never has.
    """
    offering.delete()


def delete_offerings_from_admin(
    *, offerings: QuerySet[catalog_models.Offering]
) -> None:
    """Delete ``offerings`` as the Django admin's "delete selected" action
    deletes them, with one queryset delete and no ``dependents`` guard."""
    offerings.delete()


def restore_offering_state(*, offering_id: int, state: int) -> catalog_models.Offering:
    """Write back a state of an offering that an undo recorded, as recorded;
    returns the offering as saved.

    For the undo of an offering merge, which restores the state it archived
    a source from. The recorded state is written as it is, without the state
    machine or the withdrawal guard, and saved so that the state handlers
    see it, as they saw the archive (``change_offering_state``).
    """
    offering = catalog_models.Offering.objects.get(pk=offering_id)
    offering.state = state
    offering.save(update_fields=["state"])
    return offering


def change_offering_state(
    *,
    offering: catalog_models.Offering,
    action: OfferingStateAction,
    actor: User,
    paused_reason: str | None = None,
) -> catalog_models.Offering:
    """Run the state transition ``action`` on ``offering`` and save it with a
    revision naming ``actor``; returns the offering as saved.

    ``paused_reason``, when given, is saved with the new state.
    """
    if action not in OFFERING_STATE_ACTIONS:
        raise ValueError(f"Unknown offering state action: {action}")
    with transaction.atomic():
        offering = _lock_offering(offering)
        if action in WITHDRAWING_ACTIONS:
            dependents.guard(dependents.Changes.OFFERING_WITHDRAWN, offering, actor)
        try:
            getattr(offering, action)()
        except TransitionNotAllowed:
            raise rf_exceptions.ValidationError(_("Offering state is invalid."))
        update_fields = ["state"]
        if paused_reason is not None:
            offering.paused_reason = paused_reason
            update_fields.append("paused_reason")
        with reversion.create_revision():
            offering.save(update_fields=update_fields)
            reversion.set_user(actor)
            reversion.set_comment(
                f"Offering state has been updated using method {action}"
            )
    return offering


def delete_offering(
    *, offering: catalog_models.Offering, actor: User, as_staff: bool
) -> None:
    """Delete ``offering`` and log it against its organization.

    Anyone but staff may delete only a draft offering without live resources;
    the refusal is a ``PermissionDenied``, as the API has always answered it.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        dependents.guard(dependents.Changes.OFFERING_DELETED, offering, actor)
        if not as_staff:
            if offering_resources.get().live_resource_count(offering):
                raise rf_exceptions.PermissionDenied(
                    _("Offering was not deleted since it has resources.")
                )
            if offering.state != OfferingStates.DRAFT:
                raise rf_exceptions.PermissionDenied(
                    _("Offering was not deleted since offering is not in draft state.")
                )
        customer = offering.customer
        offering.delete()
    # Logged here rather than from post_delete: a customer deletion cascades
    # to its offerings after the customer row is gone, and cleanup commands
    # delete offerings that nobody removed by hand.
    event_logger.emit(
        "Offering {offering_name} has been deleted.",
        event_type=EventType.MARKETPLACE_OFFERING_DELETED,
        event_context={"offering": offering},
        scopes=[customer],
    )


def move_offering(
    *,
    offering: catalog_models.Offering,
    customer: structure_models.Customer,
    actor: User | None = None,
    preserve_permissions: bool = False,
) -> catalog_models.Offering:
    """Hand ``offering`` to ``customer``, the organization of another service
    provider; returns the offering as saved.

    Unless ``preserve_permissions``, the offering's team loses its roles on
    it, which passes ``dependents.Changes.OFFERING_TEAM_DROPPED`` first.
    """
    if customer.blocked:
        raise rf_exceptions.ValidationError(
            _("Target provider's customer can not be blocked.")
        )
    with transaction.atomic():
        offering = _lock_offering(offering)
        if offering.customer == customer:
            raise rf_exceptions.ValidationError(
                _("Offering is already assigned to the target provider.")
            )
        dependents.guard(dependents.Changes.OFFERING_MOVED, offering, actor)
        if not preserve_permissions:
            dependents.guard(dependents.Changes.OFFERING_TEAM_DROPPED, offering, actor)
        old_customer = offering.customer
        offering.customer = customer
        offering.save(update_fields=["customer"])
        # Cached from the old customer, by the guard among others.
        offering.__dict__.pop("service_provider", None)
        if not preserve_permissions:
            for permission in get_permissions(offering):
                permission.revoke(actor, reason="Offering moved to different provider")
                logger.info("Permission %s has been revoked", permission)
        domain_events.publish(
            catalog_events.OfferingMoved(offering=offering, old_customer=old_customer)
        )
    logger.info("Offering %s has been moved to provider %s", offering, customer)
    return offering
