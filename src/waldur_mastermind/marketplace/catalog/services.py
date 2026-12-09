"""Catalog commands.

Request-free functions that own changes to an offering. A view checks
permissions and parses the request, then calls one of these; the command
locks the offering, runs the ``dependents`` guards against the copy it
locked, and writes. Programmatic callers get the same refusals as the API.

Lifecycle
    ``change_offering_state`` moves an offering through its state machine
    (``OFFERING_STATE_ACTIONS``); the actions that stop it from taking
    orders (``WITHDRAWING_ACTIONS``) pass ``dependents.Changes.OFFERING_WITHDRAWN``
    first. ``delete_offering`` passes ``OFFERING_DELETED`` and, for anyone but
    staff, refuses an offering that has live resources or has left draft.
    ``move_offering`` hands the offering to another organization and
    publishes ``catalog.events.OfferingMoved``.
Options
    ``update_offering_options`` and ``update_offering_resource_options``
    write the order and resource report forms, pairing the resource options
    with the order options they follow, and publish
    ``catalog.events.OfferingResourceOptionsChanged``. Dropping a paired
    resource option passes ``dependents.Changes.OPTION_UNPAIRED``.
Locks
    Each command locks the ``Offering`` row first, the lock resource commands
    take before a ``Resource`` when they change option values
    (``orders.unique_options.lock_offering_for_unique_options``).

The others are helpers for apps that write offerings themselves.
"""

import logging
from typing import Any, Literal

import reversion
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions

from waldur_core.core import events as domain_events
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources, releases
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    k8s_egress,
    option_order,
)
from waldur_mastermind.marketplace.enums import OfferingStates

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


def _lock_offering(offering: catalog_models.Offering) -> catalog_models.Offering:
    """Re-read ``offering`` under a row lock. The caller holds a transaction."""
    return catalog_models.Offering.objects.select_for_update(of=("self",)).get(
        pk=offering.pk
    )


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
        removed = derived_limits.paired_resource_options(
            offering.resource_options, order_options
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
        offering.resource_options = resource_options
        offering.save()
        # Resources created before a k8s_egress_rules option was added get
        # the rules they were ordered with.
        domain_events.publish(
            catalog_events.OfferingResourceOptionsChanged(offering=offering)
        )
    return offering


def _paired(resource_options, order_options):
    """``resource_options`` with the options that follow ``order_options``."""
    return k8s_egress.pair_resource_options(
        derived_limits.pair_resource_options(resource_options, order_options),
        order_options,
    )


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
