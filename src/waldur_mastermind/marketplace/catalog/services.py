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
Creation
    ``create_offering`` creates an offering with its components, their
    limits and its plans, refusing a blocked or archived organization;
    ``create_plan`` adds a plan with a price row for each component.
Configuration
    ``update_offering_overview`` writes the fields the provider describes
    the offering with. ``update_offering_integration`` merges plugin and
    secret options, replaces the agent configuration (authorized against the
    caller's request, so it takes an ``OfferingActor``), keeps the backing
    service settings in step, and backs the offering's accounts with the
    provider's when it joins them.
Components and plans
    ``create_offering_component``, ``update_offering_component`` and
    ``remove_offering_component`` change the offering's custom components;
    a change passes ``COMPONENT_CHANGED`` or ``COMPONENT_REMOVED`` and carries
    a rename or removal into what names the type in the same transaction.
    ``switch_offering_billing_mode`` (``BILLING_MODE_SWITCHED``) rebills the
    components a plan governs and sets their plans' mode with them.
    ``update_plan`` (``PLAN_UNIT_CHANGED``) and ``archive_plan``
    (``PLAN_ARCHIVED``) change a plan; ``apply_article_codes`` rewrites
    article codes across offerings, all or none.
Options
    ``update_offering_options`` and ``update_offering_resource_options``
    write the order and resource report forms, pairing the resource options
    with the order options they follow, and publish
    ``catalog.events.OfferingResourceOptionsChanged``. Dropping a paired
    resource option passes ``dependents.Changes.OPTION_UNPAIRED``.
Locks
    Each command locks the ``Offering`` row first (a plan command its
    ``Plan``), the lock resource commands
    take before a ``Resource`` when they change option values
    (``orders.unique_options.lock_offering_for_unique_options``).

The others are helpers for apps that write offerings themselves.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import logging
from collections.abc import Collection
from typing import Any, Literal, cast

import reversion
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.request import Request

from waldur_core.core import events as domain_events
from waldur_core.core.enums import CoreStates
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.utils import get_permissions
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_core.structure.executors import ServiceSettingsCreateExecutor
from waldur_core.structure.serializers import get_options_serializer_class
from waldur_mastermind.marketplace import billing_mode, dependents, plugins
from waldur_mastermind.marketplace.catalog import (
    agent_configuration as agent_configuration_policy,
)
from waldur_mastermind.marketplace.catalog import events as catalog_events
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import offering_resources, releases
from waldur_mastermind.marketplace.catalog import (
    provider_accounts as provider_accounts_policy,
)
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    display_limits,
    k8s_egress,
    option_order,
)
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    PLAN_MODE_BY_SWITCH_MODE,
    BillingModes,
    BillingTypes,
    LimitPeriods,
    OfferingStates,
    SwitchBillingModes,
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


@dataclasses.dataclass(frozen=True)
class OfferingActor:
    """Who changes an offering, with the request for the checks that read it."""

    user: User
    call: Request | None = None

    @classmethod
    def from_request(cls, request: Request) -> OfferingActor:
        return cls(user=cast(User, request.user), call=request)

    @classmethod
    def system(cls, user: User) -> OfferingActor:
        return cls(user=user)

    @property
    def request(self) -> Request:
        if self.call is None:
            raise RuntimeError(
                "A check that reads the caller's request ran for a system actor."
            )
        return self.call


def _lock_offering(offering: catalog_models.Offering) -> catalog_models.Offering:
    """Re-read ``offering`` under a row lock. The caller holds a transaction."""
    return catalog_models.Offering.objects.select_for_update(of=("self",)).get(
        pk=offering.pk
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


def validate_plan_billing_mode(offering, mode, plan=None) -> None:
    """A plan mode other than inherit needs builtin components to act on,
    and it is frozen while resources use the plan."""
    error = billing_mode.check_plan_billing_mode(offering, mode, plan)
    if error:
        raise rf_exceptions.ValidationError({"billing_mode": _(error)})


def create_plan(
    offering: catalog_models.Offering, plan_data: dict[str, Any]
) -> catalog_models.Plan:
    """Add a plan to ``offering``, with a price row for each component."""
    validate_plan_billing_mode(offering, plan_data.get("billing_mode"))
    with transaction.atomic():
        plan = catalog_models.Plan.objects.create(offering=offering, **plan_data)
        for component in offering.components.all():
            catalog_models.PlanComponent.objects.create(plan=plan, component=component)
    return plan


# The plan fields update_plan writes, less those the offering type fixes.
PLAN_FIELDS = frozenset(
    {"name", "description", "unit", "max_amount", "article_code", "billing_mode"}
)


def _lock_plan(plan: catalog_models.Plan) -> catalog_models.Plan:
    return catalog_models.Plan.objects.select_for_update(of=("self",)).get(pk=plan.pk)


def validate_plan_unit_in_use(plan, changes, user=None) -> None:
    """Refuse a new unit for a plan that resources use.

    Resources on the plan are billed by its unit, so it stays as it is while
    they exist; validate_plan_billing_mode holds the billing mode the same way.
    Name, description, article code and max amount do not touch billing. A unit
    sent with its current value, as the edit dialog does, is no change, and a
    unit the offering type does not let anyone edit is ignored anyway.
    """
    if "unit" in plugins.manager.get_plan_fields_that_cannot_be_edited(
        plan.offering.type
    ):
        return
    if "unit" not in changes or changes["unit"] == plan.unit:
        return
    refusing = dependents.refusals(dependents.Changes.PLAN_UNIT_CHANGED, plan, user)
    if refusing:
        raise rf_exceptions.ValidationError({"unit": [dependents.summary(refusing)]})


def update_plan(
    *, plan: catalog_models.Plan, changes: dict[str, Any], user: User | None = None
) -> catalog_models.Plan:
    """Set ``changes`` on ``plan``; returns the plan as saved.

    Fields the offering type does not let anyone edit are left alone. A new
    unit passes ``dependents.Changes.PLAN_UNIT_CHANGED``, and a billing mode is
    held while resources use the plan.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        validate_plan_unit_in_use(plan, changes, user)
        if "billing_mode" in changes:
            validate_plan_billing_mode(
                plan.offering, changes["billing_mode"], plan=plan
            )
        editable = PLAN_FIELDS.difference(
            plugins.manager.get_plan_fields_that_cannot_be_edited(plan.offering.type)
        )
        for key in editable:
            if key in changes:
                setattr(plan, key, changes[key])
        plan.save()
    return plan


def archive_plan(*, plan: catalog_models.Plan, user: User) -> catalog_models.Plan:
    """Stop ``plan`` from being ordered; resources on it keep being billed by it.

    Passes ``dependents.Changes.PLAN_ARCHIVED``; a plan already archived is
    refused.
    """
    with transaction.atomic():
        plan = _lock_plan(plan)
        if plan.archived:
            raise rf_exceptions.ValidationError(_("Plan is already archived."))
        dependents.guard(dependents.Changes.PLAN_ARCHIVED, plan, user)
        with reversion.create_revision():
            plan.archived = True
            plan.save(update_fields=["archived"])
            reversion.set_user(user)
            reversion.set_comment("Plan has been archived.")
    return plan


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


def update_offering_overview(
    *, offering: catalog_models.Offering, changes: dict[str, Any]
) -> catalog_models.Offering:
    """Write the overview fields in ``changes`` (name, descriptions, links,
    slug, backend id) onto ``offering``; returns the offering as saved.

    Only those columns are written, onto the copy read under the lock, so a
    concurrent change to another column is kept.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        for field, value in changes.items():
            setattr(offering, field, value)
        offering.save(update_fields=sorted({*changes, "modified"}))
    return offering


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


def _lock_component(
    component: catalog_models.OfferingComponent,
) -> catalog_models.OfferingComponent:
    return catalog_models.OfferingComponent.objects.select_for_update(of=("self",)).get(
        pk=component.pk
    )


def create_offering_component(
    *, offering: catalog_models.Offering, data: dict[str, Any]
) -> catalog_models.OfferingComponent:
    """Add a custom component to ``offering`` from ``data``, as
    ``OfferingComponentSerializer`` validated it.

    A type the offering's plugin provides, or one the offering has already,
    is refused, as is a precision the offering type cannot bill.
    """
    catalog_limits.validate_component_precision_is_supported(
        offering.type, data.get("limit_decimal_places")
    )
    component_type = data["type"]
    if component_type in plugins.manager.get_component_types(offering.type):
        raise serializers.ValidationError(
            _("Cannot create a component of built-in type: %s") % component_type
        )
    with transaction.atomic():
        offering = _lock_offering(offering)
        if offering.components.filter(type=component_type).exists():
            raise serializers.ValidationError(
                _("Component %s already exists.") % component_type
            )
        return catalog_models.OfferingComponent.objects.create(
            offering=offering, **data
        )


def update_offering_component(
    *,
    component: catalog_models.OfferingComponent,
    changes: dict[str, Any],
    user: User | None = None,
) -> catalog_models.OfferingComponent:
    """Set ``changes`` on ``component``, as ``UpdateOfferingComponent``
    validated them; returns the component as saved.

    What other apps built on the component passes
    ``dependents.Changes.COMPONENT_CHANGED``, asked of the component as it
    would be after the change. A new type is carried into what names the old
    one (resource limits, spending limits, invoice items) in the same
    transaction, so a failing rename leaves the component as it was.
    """
    with transaction.atomic():
        _lock_offering(component.offering)
        component = _lock_component(component)
        candidate = copy.copy(component)
        for field, value in changes.items():
            setattr(candidate, field, value)
        dependents.guard(dependents.Changes.COMPONENT_CHANGED, candidate, user)

        old_type = component.type
        for field, value in changes.items():
            setattr(component, field, value)
        component.save()
        if component.type != old_type:
            logger.info(
                "Component type change detected: %s -> %s", old_type, component.type
            )
            dependents.component_renamed(component.offering, old_type, component.type)
            logger.info(
                "Successfully migrated component %s -> %s", old_type, component.type
            )
    return component


def remove_offering_component(
    *, component: catalog_models.OfferingComponent, user: User | None = None
) -> None:
    """Delete a custom ``component``, with the agent configuration entries
    and the rest of what names its type.

    Passes ``dependents.Changes.COMPONENT_REMOVED``. A component the plugin
    provides, or one an order or resource option refers to, is refused.
    """
    with transaction.atomic():
        offering = _lock_offering(component.offering)
        component = _lock_component(component)
        dependents.guard(dependents.Changes.COMPONENT_REMOVED, component, user)

        # The stored flag also covers components a plugin creates rather than
        # declares, such as the OpenStack per-volume-type quotas.
        if (
            component.is_builtin
            or component.type in plugins.manager.get_component_types(offering.type)
        ):
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %s cannot be removed because it is builtin"
                    )
                    % component.type
                }
            )

        option = derived_limits.referenced_components(
            (offering.options or {}).get("options")
        ).get(component.type)
        if option:
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %(component)s is used by order option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": component.type, "option": option}
                }
            )

        option = display_limits.display_limit_options(offering.resource_options).get(
            component.type
        )
        if option:
            raise rf_exceptions.ValidationError(
                {
                    "details": _(
                        "The component %(component)s is used by resource option "
                        "%(option)s; change or remove that option first."
                    )
                    % {"component": component.type, "option": option}
                }
            )

        dependents.components_removed(offering, [component.type])
        component.delete()


def switch_offering_billing_mode(
    *, offering: catalog_models.Offering, mode: str, user: User | None = None
) -> catalog_models.Offering:
    """Switch the components a plan governs to monthly (limit), prepaid
    (one-time and prepaid) or usage-based billing, and their plans with them.

    ``mode`` is one of ``SwitchBillingModes``. Passes
    ``dependents.Changes.BILLING_MODE_SWITCHED``; an offering with no
    components is refused.
    """
    with transaction.atomic():
        offering = _lock_offering(offering)
        if not offering.components.exists():
            raise rf_exceptions.ValidationError(
                {"detail": _("Billing mode switching requires at least one component.")}
            )
        refusing = dependents.refusals(
            dependents.Changes.BILLING_MODE_SWITCHED, offering, user
        )
        if refusing:
            raise rf_exceptions.ValidationError(
                {"detail": dependents.summary(refusing)}
            )

        plans_follow = billing_mode.offering_has_builtin_components(offering)

        # Switch the components that defer to the plan -- for OpenStack that is
        # cores, ram, storage and the per-volume-type quotas. An offering whose
        # components all carry their own accounting type, such as a site agent
        # offering, has none, and there every component is switched.
        target_components = offering.components.filter(billed_per_plan=True)
        if not target_components.exists() and not plugins.manager.get_component_types(
            offering.type
        ):
            # A generic offering, such as a site agent one, provides no
            # components of its own, so the switch acts on all of them. An
            # offering type that does provide them but has none marked is not
            # such a case, and sweeping in the provider's own components there
            # would rewrite accounting the plan was never meant to govern.
            target_components = offering.components.all()

        if mode == SwitchBillingModes.PREPAID:
            billing_type = BillingTypes.ONE_TIME
            target_components.update(billing_type=billing_type, is_prepaid=True)
            offering.plugin_options["is_resource_termination_date_required"] = True
            offering.save(update_fields=["plugin_options"])
        elif mode == SwitchBillingModes.USAGE:
            billing_type = BillingTypes.USAGE
            target_components.update(billing_type=billing_type, is_prepaid=False)
        else:
            billing_type = BillingTypes.LIMIT
            target_components.update(
                billing_type=billing_type,
                is_prepaid=False,
                limit_period=LimitPeriods.MONTH,
            )

        if offering.type == OPENSTACK_TENANT_OFFERING:
            if mode != SwitchBillingModes.PREPAID:
                # Clear the termination date requirement prepaid mode set. For
                # generic offerings the provider may have set it independently,
                # so it is left alone there.
                offering.plugin_options.pop(
                    "is_resource_termination_date_required", None
                )
                offering.save(update_fields=["plugin_options"])
            # Usage mode tracks component-hours; limit and prepaid raw units.
            for component in target_components:
                component.measured_unit = billing_mode.measured_unit_for(
                    offering.type, component.type, billing_type, component.measured_unit
                )
                component.save(update_fields=["measured_unit"])

        # A plan carrying an explicit mode overrides the components, so changing
        # only the components would leave the switch doing nothing to what is
        # billed. The mode goes to the plans as well, decided against the
        # components as they now are: a switch to prepaid leaves them on inherit,
        # because prepaid lives on the component and inherit is what defers to it.
        if plans_follow:
            plan_mode = PLAN_MODE_BY_SWITCH_MODE[mode]
            if billing_mode.check_plan_billing_mode(offering, plan_mode):
                plan_mode = BillingModes.INHERIT
            offering.plans.update(billing_mode=plan_mode)
    return offering


ARTICLE_CODE_MAX_LENGTH = 30


def apply_article_codes(
    *, search: str, replace: str, component_uuids: Collection[Any]
) -> int:
    """Replace ``search`` with ``replace`` in the article codes of the named
    components; returns how many were changed.

    All of them change, or none: a component whose code no longer contains
    ``search``, or whose new code would be too long, refuses the lot.
    """
    with transaction.atomic():
        components = list(
            catalog_models.OfferingComponent.objects.select_for_update().filter(
                uuid__in=component_uuids, article_code__contains=search
            )
        )
        if len(components) != len(component_uuids):
            raise rf_exceptions.ValidationError(
                _(
                    "Some components no longer match the search string. "
                    "Please refresh the preview."
                )
            )
        for component in components:
            new_code = component.article_code.replace(search, replace)
            if len(new_code) > ARTICLE_CODE_MAX_LENGTH:
                raise rf_exceptions.ValidationError(
                    _(
                        "Replacement would exceed maximum article code length "
                        "for component '%(name)s' (%(type)s)."
                    )
                    % {"name": component.name, "type": component.type}
                )
            component.article_code = new_code
        catalog_models.OfferingComponent.objects.bulk_update(
            components, ["article_code"]
        )
    return len(components)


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
