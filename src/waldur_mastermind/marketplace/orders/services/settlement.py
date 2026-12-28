"""What an order does to its resource, and what it records, once it is decided.

The write half of the order rules: the provider's approval attributes saved on
the order, the options, end date, plan and limits an update order brings to
its resource, the resource's state when an order fails or is canceled, the
events those failures log, and the copies of a locked row kept in step with the
caller's instances. The commands of ``review`` and ``execution`` call these
under the order's lock; the rules they apply are in ``orders.order_checks``.
"""

from __future__ import annotations

import logging
from typing import Any

from django.core import exceptions as django_exceptions
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.fields import get_error_detail

from waldur_core.core.models import User
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import OrderTypes, ResourceStates
from waldur_mastermind.marketplace.option_registry import (
    OptionSchema,
    strip_hidden_options,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import lifecycle as resources_lifecycle
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.utils import parse_date

logger = logging.getLogger(__name__)


def apply_provider_approval_attributes(
    order: orders_models.Order, provider_attributes: dict[str, Any] | None
) -> None:
    """Validate and persist provider attributes, clusters, references and
    derived limits on a locked ``PENDING_PROVIDER`` order."""
    attributes: dict[str, Any] | None = None
    if provider_attributes:
        if not isinstance(provider_attributes, dict):
            raise serializers.ValidationError(
                {"attributes": _("Expected an object of attributes.")}
            )
        try:
            attributes = order_checks.clean_submitted_provider_attributes(
                order, provider_attributes
            )
        except DRFValidationError as exc:
            # These checks ran as the approval serializer's validate_attributes
            # before #1490, and DRF reported them under "attributes"; callers
            # (Homeport, site agents) read them there.
            raise DRFValidationError({"attributes": exc.detail})
        except django_exceptions.ValidationError as exc:
            raise DRFValidationError({"attributes": get_error_detail(exc)})

    if order.type == OrderTypes.CREATE:
        attributes = order_checks.clean_references_on_approval(order, attributes)

    if not attributes:
        return

    order.attributes.update(
        orders_utils.keep_renewal_order_attributes(order, attributes)
    )
    update_fields = ["attributes"]
    if order.type == OrderTypes.CREATE:
        limits = catalog_limits.apply_derived_limits(
            order.limits or {},
            order.offering,
            order.attributes,
            plan=order.plan,
        )
        if limits != (order.limits or {}):
            validate_limits(limits, order.offering, is_creation=True, plan=order.plan)
            order.limits = limits
            order.init_cost()
            update_fields += ["limits", "cost"]
        orders_utils.copy_order_options_to_resource(order)
        orders_utils.copy_order_attributes_to_resource(order)
    elif (
        order.type == OrderTypes.UPDATE
        and "old_limits" in order.attributes
        and order.attributes.get("new_options")
        and order.resource
    ):
        limits = validate_limits(
            order.limits or {},
            order.offering,
            order.resource,
            plan=order.plan,
            attributes=catalog_limits.derived_limit_inputs(
                order.resource, order.attributes["new_options"]
            ),
            fallback=order.resource.limits,
        )
        if limits != (order.limits or {}):
            order.limits = limits
            order.init_cost()
            update_fields += ["limits", "cost", "old_cost"]
    order.save(update_fields=update_fields)


def apply_new_options(
    resource: resources_models.Resource, new_options: dict[str, Any]
) -> None:
    """Merge an order's new option values into the resource's options."""
    current_options = dict(resource.options or {})
    current_options.update(new_options)
    resource_schema = OptionSchema.of_resource(resource.offering)
    if resource_schema:
        current_options = strip_hidden_options(resource_schema.options, current_options)
    setattr(resource, "options", current_options)


def prepare_resource_for_update_completion(
    resource: resources_models.Resource,
    order: orders_models.Order,
    actor: User | None = None,
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Mutate ``resource`` in memory with ``order``'s options, end_date, plan,
    limits and renewal history entry, scheduling change emails on commit.

    Returns ``(limits_changed, renewal_history)`` so the caller can save the
    resource, invoke renewal billing, and update the final billed cost on the
    renewal history entry.
    """
    site_settings = SiteSettings.load()
    email_context: dict[str, Any] = {
        "resource_name": resource.name,
        "support_email": site_settings.site_email,
        "support_phone": site_settings.site_phone,
        "order_user": order.created_by.get_full_name() if order.created_by else "",
    }
    plan_changed = bool(order.plan and resource.plan != order.plan)
    limits_changed = bool(order.limits and resource.limits != order.limits)
    is_renewal = order.attributes.get("action") == "renew"

    new_options = order.attributes.get("new_options")
    if new_options:
        apply_new_options(resource, new_options)
        logger.info(
            "Updated options for resource %s (UUID: %s) from order %s",
            resource.name,
            resource.uuid.hex,
            order.uuid.hex,
        )

    new_end_date = (
        None
        if order.is_quoted_limit_change
        else parse_date(order.attributes.get("new_end_date"))
    )
    if new_end_date and resource.end_date != new_end_date:
        resource.end_date = new_end_date
        resource.end_date_requested_by = (
            actor or order.consumer_reviewed_by or order.created_by
        )
        logger.info(
            "Updated end date for resource %s (UUID: %s) to %s from order %s",
            resource.name,
            resource.uuid.hex,
            new_end_date,
            order.uuid.hex,
        )

    if plan_changed and order.plan is not None:
        _apply_plan_switch(resource, order.plan, email_context)

    if limits_changed:
        _apply_limit_change(resource, order, email_context)

    if plan_changed or limits_changed:
        resource.init_cost()

    renewal_history: list[dict[str, Any]] | None = None
    if is_renewal:
        renewal_history = list(resource.attributes.get("renewal_history", []))
        renewal_history.append(
            {
                "date": timezone.now().isoformat(),
                "type": "renewal",
                "order_uuid": order.uuid.hex,
                "old_limits": order.attributes.get("old_limits"),
                "new_limits": resource.limits,
                "old_end_date": order.attributes.get("old_end_date"),
                "new_end_date": order.attributes.get("new_end_date"),
                "cost": float(order.cost) if order.cost is not None else None,
            }
        )
        resource.attributes["renewal_history"] = renewal_history
    elif limits_changed:
        order.forget_quoted_end_date()

    return limits_changed, renewal_history


def _apply_plan_switch(
    resource: resources_models.Resource,
    new_plan: catalog_models.Plan,
    email_context: dict[str, Any],
) -> None:
    old_plan = resource.plan
    old_billing = billing_mode.describe_plan_billing(old_plan)
    new_billing = billing_mode.describe_plan_billing(new_plan)
    plan_ctx = {
        **email_context,
        "resource_old_plan": old_plan.name if old_plan else "",
        "resource_plan": new_plan.name,
        "billing_consequence": billing_mode.describe_switch_consequence(
            old_billing, new_billing
        ),
    }
    resource.plan = new_plan
    if old_plan is not None:
        resources_log.log_resource_plan_switched(
            resource, old_plan, new_plan, old_billing or "", new_billing or ""
        )
    resource_uuid = resource.uuid
    transaction.on_commit(
        lambda: resources_tasks.notify_about_resource_change.delay(
            "marketplace_resource_update_succeeded",
            plan_ctx,
            resource_uuid,
        )
    )


def _apply_limit_change(
    resource: resources_models.Resource,
    order: orders_models.Order,
    email_context: dict[str, Any],
) -> None:
    components_map = order.offering.get_limit_components(order.plan or resource.plan)
    limits_ctx = {
        **email_context,
        "resource_old_limits": orders_utils.format_limits_list(
            components_map, resource.limits
        ),
        "resource_limits": orders_utils.format_limits_list(
            components_map, order.limits
        ),
    }
    resource.limits = order.limits
    resource_uuid = resource.uuid
    transaction.on_commit(
        lambda: resources_tasks.notify_about_resource_change.delay(
            "marketplace_resource_update_limits_succeeded",
            limits_ctx,
            resource_uuid,
        )
    )


_ORDER_SYNC_FIELDS = (
    "state",
    "completed_at",
    "approved_at",
    "output",
    "output_updated_at",
    "error_message",
    "error_traceback",
    "error_updated_at",
    "consumer_reviewed_by",
    "consumer_reviewed_at",
    "provider_reviewed_by",
    "provider_reviewed_at",
    "consumer_rejection_comment",
    "provider_rejection_comment",
    "termination_comment",
    "provider_message",
    "provider_message_url",
    "provider_message_attachment",
    "provider_message_updated_at",
    "consumer_message",
    "consumer_message_attachment",
    "consumer_message_updated_at",
    "auto_approved_by_rule",
    "auto_approved_by_customer_rule",
    "auto_approved_cost_limit_snapshot",
    "attributes",
    "limits",
    "cost",
    "old_cost",
)


_RESOURCE_SYNC_FIELDS = (
    "state",
    "plan",
    "limits",
    "options",
    "attributes",
    "cost",
    "end_date",
    "end_date_requested_by",
    "error_message",
    "error_traceback",
)


def sync_order_in_memory(
    caller_order: orders_models.Order | None, locked_order: orders_models.Order | None
) -> None:
    if (
        caller_order is None
        or locked_order is None
        or caller_order is locked_order
        or caller_order.pk != locked_order.pk
    ):
        return
    for field in _ORDER_SYNC_FIELDS:
        setattr(caller_order, field, getattr(locked_order, field))
    caller_order.tracker.set_saved_fields()


def sync_resource_in_memory(
    caller_resource: resources_models.Resource | None,
    locked_resource: resources_models.Resource | None,
) -> None:
    if (
        caller_resource is None
        or locked_resource is None
        or caller_resource is locked_resource
        or caller_resource.pk != locked_resource.pk
    ):
        return
    for field in _RESOURCE_SYNC_FIELDS:
        setattr(caller_resource, field, getattr(locked_resource, field))
    caller_resource.tracker.set_saved_fields()


_FAILURE_EVENTS = {
    OrderTypes.CREATE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        "Resource {resource_name} creation has failed.",
    ),
    OrderTypes.RESTORE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        "Resource {resource_name} restoration has failed.",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
        "Resource {resource_name} update has failed.",
    ),
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        "Resource {resource_name} deletion has failed.",
    ),
}


_CANCELED_EVENTS = {
    OrderTypes.CREATE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        "Resource {resource_name} creation has been canceled.",
        "info",
    ),
    OrderTypes.RESTORE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        "Resource {resource_name} restoration has been canceled.",
        "info",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_CANCELED,
        "Resource {resource_name} update has canceled.",
        "error",
    ),
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_CANCELED,
        "Resource {resource_name} terminate has canceled.",
        "error",
    ),
}


def settle_failed_resource_state(
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    terminate_never_provisioned: bool,
    force_erred: bool,
) -> None:
    if force_erred:
        if resource.state != ResourceStates.ERRED:
            resource.set_state_erred()
            resources_lifecycle.save_and_publish(resource, update_fields=["state"])
        return
    if resolved_type == OrderTypes.TERMINATE:
        if resource.state not in (ResourceStates.OK, ResourceStates.TERMINATED):
            resource.set_state_ok()
            resources_lifecycle.save_and_publish(resource, update_fields=["state"])
        return
    if terminate_never_provisioned and resource.state == ResourceStates.TERMINATED:
        return
    if resource.state != ResourceStates.ERRED:
        resource.set_state_erred()
        resources_lifecycle.save_and_publish(resource, update_fields=["state"])


def emit_failure_event(
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    reason: str | None = None,
    limit_update: bool = False,
) -> None:
    if limit_update:
        event_logger.emit(
            "Updating limits of resource {resource_name} has failed.",
            event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED,
            event_context={"resource": resource},
            scopes=resources_log.get_resource_scopes(resource),
        )
        return
    event_info = _FAILURE_EVENTS.get(resolved_type)
    if not event_info:
        return
    event_type, message = event_info
    context: dict[str, Any] = {"resource": resource}
    if reason:
        message = f"{message.rstrip('.')}: {{error_message}}"
        context["error_message"] = reason
    event_logger.emit(
        message,
        event_type=event_type,
        event_context=context,
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )


def emit_canceled_event(
    resource: resources_models.Resource, resolved_type: int
) -> None:
    event_info = _CANCELED_EVENTS.get(resolved_type)
    if not event_info:
        return
    event_type, message, level = event_info
    emit_kwargs: dict[str, Any] = {
        "event_type": event_type,
        "event_context": {"resource": resource},
        "scopes": resources_log.get_resource_scopes(resource),
    }
    if level != "info":
        emit_kwargs["level"] = level
    event_logger.emit(message, **emit_kwargs)


def resource_erred_on_backend(resource: resources_models.Resource) -> None:
    if resource.state == ResourceStates.ERRED:
        return
    resource.set_state_erred()
    resources_lifecycle.save_and_publish(resource, update_fields=["state"])
    event_logger.emit(
        "Resource {resource_name} got error on backend.",
        event_type=EventType.MARKETPLACE_RESOURCE_ERRED_ON_BACKEND,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )


def resource_recovered_on_backend(resource: resources_models.Resource) -> None:
    if resource.state != ResourceStates.ERRED:
        return
    resource.set_state_ok()
    resources_lifecycle.save_and_publish(resource, update_fields=["state"])
