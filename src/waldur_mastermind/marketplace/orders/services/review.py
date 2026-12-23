"""Review and control commands (#1490): moving an order through consumer,
project and provider review, cancelling and retrying it.
"""

from __future__ import annotations

import logging
from typing import Any, Literal

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import serializers

from waldur_core.core import events as domain_events
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_mastermind.marketplace.enums import (
    TERMINAL_ORDER_STATES,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_approval, order_checks
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.services import settlement
from waldur_mastermind.marketplace.resources import lifecycle as resources_lifecycle

logger = logging.getLogger(__name__)


class _UnsetType:
    pass


UNSET = _UnsetType()


def _transition_from_consumer_approval(
    order: orders_models.Order, reviewer: User | None
) -> str:
    orders_tasks.notify_about_new_order_on_commit(order)
    next_state = orders_utils.next_order_state(order)

    if next_state == OrderStates.PENDING_PROJECT:
        order.state = OrderStates.PENDING_PROJECT
        order.save(update_fields=["state"])
        return "pending_project"

    if next_state == OrderStates.PENDING_PROVIDER:
        order.state = OrderStates.PENDING_PROVIDER
        order.save(update_fields=["state"])
        order_uuid = order.uuid
        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
        )
        return "pending_provider"

    if next_state == OrderStates.PENDING_START_DATE:
        order.state = OrderStates.PENDING_START_DATE
        order.save(update_fields=["state"])
        logger.info(
            "Order %s (%s) is pending start date %s.",
            order,
            order.pk,
            order.start_date,
        )
        return "pending_start_date"

    order.set_state_executing()
    order.save(update_fields=["state"])
    logger.info(
        "Processing order %s (%s) after consumer approval, resource %s",
        order,
        order.pk,
        order.resource,
    )
    orders_tasks.process_order_on_commit(
        order, reviewer or orders_utils.get_order_processing_user(order)
    )
    return "executing"


def advance_new_order(*, order: orders_models.Order) -> str:
    """Route a newly placed order that skips consumer review."""
    if getattr(order, "consumer_reviewed_by_id", None) is None:
        order.review_by_consumer(order.created_by)
    next_state = orders_utils.next_order_state(order)
    if next_state in (OrderStates.PENDING_PROJECT, OrderStates.PENDING_START_DATE):
        order.state = next_state
        order.save(update_fields=["state"])
        return (
            "pending_project"
            if next_state == OrderStates.PENDING_PROJECT
            else "pending_start_date"
        )
    if next_state == OrderStates.EXECUTING:
        order.set_state_executing()
        order.save()
        logger.info(
            "Processing order %s (%s) without approvals, resource %s",
            order,
            order.pk,
            order.resource,
        )
        orders_tasks.process_order_on_commit(
            order, orders_utils.get_order_processing_user(order)
        )
        return "executing"

    order.state = OrderStates.PENDING_PROVIDER
    order.save(update_fields=["state"])
    order_uuid = order.uuid
    transaction.on_commit(
        lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
    )
    return "pending_provider"


def approve_by_consumer(*, order: orders_models.Order, reviewer: User) -> str:
    """Approve an order awaiting consumer review under a row lock."""
    if orders_permissions.order_is_held_for_purchase_order(order):
        raise serializers.ValidationError(_("Purchase order is required for approval."))

    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order, ("project", "offering", "plan")
        )
        if locked.state != OrderStates.PENDING_CONSUMER:
            raise serializers.ValidationError(
                _("Order is not pending consumer review.")
            )
        if orders_permissions.order_is_held_for_purchase_order(locked):
            raise serializers.ValidationError(
                _("Purchase order is required for approval.")
            )
        locked.review_by_consumer(reviewer)
        outcome = _transition_from_consumer_approval(locked, reviewer)
        settlement.sync_order_in_memory(order, locked)
        return outcome


def confirm_pending_terminate_order(
    order: orders_models.Order, reviewer: User
) -> orders_models.Order:
    """Confirm an existing pending-consumer termination order."""
    if order.type != OrderTypes.TERMINATE:
        raise serializers.ValidationError(_("Order is not a termination order."))
    if order.state != OrderStates.PENDING_CONSUMER:
        raise serializers.ValidationError(_("Order is not pending consumer review."))
    approve_by_consumer(order=order, reviewer=reviewer)
    return order


def try_apply_auto_approval(order_pk: int) -> bool:
    """Lock the order and its project/organization auto-approval rule, re-check
    eligibility, and approve on the consumer side if eligible."""
    with transaction.atomic():
        try:
            order = order_checks.lock_resource_then_order(
                orders_models.Order.objects.only("pk", "resource").get(pk=order_pk),
                ("project", "project__customer", "offering", "plan"),
            )[0]
        except (orders_models.Order.DoesNotExist, IncorrectStateException):
            return False

        if order.state != OrderStates.PENDING_CONSUMER:
            return False

        rule, monthly = order_approval.eligible_rule(order)
        if rule is None or monthly is None:
            return False

        is_customer_rule = isinstance(rule, orders_models.CustomerOrderAutoApproval)
        locked_rule = (
            type(rule)
            .objects.select_for_update(of=("self",))
            .select_related(
                "created_by", "customer" if is_customer_rule else "project__customer"
            )
            .filter(pk=rule.pk, enabled=True)
            .first()
        )
        if locked_rule is None:
            return False

        current = order_approval.effective_rule(order.project)
        if (
            current is None
            or type(current) is not type(locked_rule)
            or current.pk != locked_rule.pk
        ):
            return False
        if monthly > locked_rule.monthly_cost_limit:
            return False
        if locked_rule.created_by is None:
            return False

        if isinstance(locked_rule, orders_models.CustomerOrderAutoApproval):
            setattr(order, "auto_approved_by_customer_rule", locked_rule)
        else:
            setattr(order, "auto_approved_by_rule", locked_rule)
        order.auto_approved_cost_limit_snapshot = locked_rule.monthly_cost_limit
        order.save(
            update_fields=[
                "auto_approved_by_rule",
                "auto_approved_by_customer_rule",
                "auto_approved_cost_limit_snapshot",
            ]
        )
        order.review_by_consumer(locked_rule.created_by)
        _transition_from_consumer_approval(order, locked_rule.created_by)
        return True


def approve_by_project(
    *,
    order: orders_models.Order,
    reviewer: User | None = None,
    system_robot: User | None = None,
) -> str | None:
    """Advance a ``PENDING_PROJECT`` order once its project becomes active."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order,
            ("project", "offering", "plan", "created_by", "consumer_reviewed_by"),
        )
        if locked.state != OrderStates.PENDING_PROJECT:
            return None

        next_state = orders_utils.next_order_state(locked)
        if next_state == OrderStates.PENDING_PROJECT:
            return "pending_project"

        if next_state == OrderStates.PENDING_START_DATE:
            locked.state = OrderStates.PENDING_START_DATE
            locked.save(update_fields=["state"])
            settlement.sync_order_in_memory(order, locked)
            return "pending_start_date"

        if next_state == OrderStates.EXECUTING:
            locked.set_state_executing()
            locked.save(update_fields=["state"])
            actor_user = reviewer or orders_utils.get_order_processing_user(
                locked, system_robot
            )
            orders_tasks.process_order_on_commit(locked, actor_user)
            settlement.sync_order_in_memory(order, locked)
            return "executing"

        locked.state = OrderStates.PENDING_PROVIDER
        locked.save(update_fields=["state"])
        order_uuid = locked.uuid
        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
        )
        settlement.sync_order_in_memory(order, locked)
        return "pending_provider"


def approve_by_provider(
    *,
    order: orders_models.Order,
    reviewer: User,
    provider_attributes: dict[str, Any] | None = None,
) -> str:
    """Approve a ``PENDING_PROVIDER`` order under a row lock, validating and
    applying any provider-supplied attributes."""
    with transaction.atomic():
        locked, locked_resource = order_checks.lock_resource_then_order(
            order, ("project", "offering", "plan", "resource")
        )
        if locked.state != OrderStates.PENDING_PROVIDER:
            raise IncorrectStateException(
                _("Order is no longer pending provider review.")
            )
        order_checks.check_creation_end_date_not_reached(locked, locked_resource)

        settlement.apply_provider_approval_attributes(locked, provider_attributes)
        locked.review_by_provider(reviewer)

        if (
            orders_utils.next_order_state(locked, provider_reviewed=True)
            == OrderStates.PENDING_START_DATE
        ):
            locked.state = OrderStates.PENDING_START_DATE
            locked.save(update_fields=["state"])
            logger.info(
                "Order %s (%s) is pending start date %s after provider approval.",
                locked,
                locked.pk,
                locked.start_date,
            )
            settlement.sync_order_in_memory(order, locked)
            return "pending_start_date"

        locked.set_state_executing()
        locked.save(update_fields=["state"])
        logger.info(
            "Processing order %s (%s) after provider approval, resource %s",
            locked,
            locked.pk,
            locked.resource,
        )
        orders_tasks.process_order_on_commit(locked, reviewer)
        settlement.sync_order_in_memory(order, locked)
        return "executing"


def reject_by_consumer(
    *,
    order: orders_models.Order,
    reviewer: User,
    comment: str = "",
    error_message: str = "",
    error_traceback: str = "",
) -> orders_models.Order:
    """Reject a ``PENDING_CONSUMER`` order under a row lock."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order,
            ("project", "project__customer", "offering", "created_by"),
        )
        if locked.state != OrderStates.PENDING_CONSUMER:
            raise IncorrectStateException(
                _("Order is no longer pending consumer review.")
            )
        if orders_permissions.order_should_not_be_reviewed_by_consumer(locked):
            raise serializers.ValidationError(
                "Review of order by consumer is not required."
            )
        if locked.consumer_reviewed_by is not None:
            raise serializers.ValidationError("Order is already reviewed by consumer.")
        locked.error_message = error_message
        locked.error_traceback = error_traceback
        locked.consumer_rejection_comment = comment
        locked.review_by_consumer(reviewer)
        locked.reject()
        locked.save()
        settlement.sync_order_in_memory(order, locked)
    return locked


def reject_by_provider(
    *,
    order: orders_models.Order,
    reviewer: User,
    comment: str = "",
) -> orders_models.Order:
    """Reject a ``PENDING_PROVIDER`` order under a row lock."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        if locked.state != OrderStates.PENDING_PROVIDER:
            raise IncorrectStateException(
                _("Order is no longer pending provider review.")
            )
        locked.provider_rejection_comment = comment
        locked.review_by_provider(reviewer)
        locked.reject()
        locked.save()
        settlement.sync_order_in_memory(order, locked)
    return locked


def cancel_order(
    *,
    order: orders_models.Order,
    actor: User | None = None,
    termination_comment: str | None = None,
) -> orders_models.Order:
    """Cancel a pending or executing order under a row lock."""
    del actor
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        if locked.state in TERMINAL_ORDER_STATES:
            raise IncorrectStateException(_("Order is already finished."))
        locked.cancel(termination_comment=termination_comment)
        update_fields = ["state"]
        if termination_comment:
            update_fields.append("termination_comment")
        locked.save(update_fields=update_fields)
        settlement.sync_order_in_memory(order, locked)
    return locked


def retry_order(*, order: orders_models.Order, actor: User) -> orders_models.Order:
    """Reset an erred order and its resource (locking Resource then Order) and
    re-dispatch processing on commit."""
    with transaction.atomic():
        locked, resource = order_checks.lock_resource_then_order(order)
        if resource is None:
            raise serializers.ValidationError(_("Order has no resource to retry."))
        if locked.state != OrderStates.ERRED:
            raise serializers.ValidationError(
                _("Order must be in erred state to retry.")
            )
        try:
            if locked.type == OrderTypes.CREATE:
                resource.set_state_creating()
            elif locked.type == OrderTypes.UPDATE:
                resource.set_state_updating()
            elif locked.type == OrderTypes.TERMINATE:
                resource.set_state_terminating()
            else:
                raise serializers.ValidationError(
                    _("Retry is not supported for %(type)s orders.")
                    % {"type": locked.get_type_display()}
                )
        except TransitionNotAllowed:
            raise serializers.ValidationError(
                _("Cannot retry: resource state %(state)s does not allow transition.")
                % {"state": resource.get_state_display()}
            )

        resource.error_message = ""
        resource.error_traceback = ""
        resources_lifecycle.save_and_publish(
            resource, update_fields=["state", "error_message", "error_traceback"]
        )

        locked.set_state_executing()
        locked.error_message = ""
        locked.error_traceback = ""
        locked.completed_at = None
        locked.save(
            update_fields=[
                "state",
                "error_message",
                "error_traceback",
                "completed_at",
            ]
        )
        orders_tasks.process_order_on_commit(locked, actor)
        settlement.sync_resource_in_memory(order.resource, resource)
        settlement.sync_order_in_memory(order, locked)
    return locked


def _set_order_party_info(
    order: orders_models.Order,
    updates: list[tuple[str, Any]],
    attachment_field: str,
    notify_task: Any,
    action: Literal["provider_info_set", "consumer_info_set"],
) -> orders_models.Order:
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        update_fields: list[str] = []
        for field, value in updates:
            if isinstance(value, _UnsetType):
                continue
            if field == attachment_field and getattr(locked, attachment_field):
                getattr(locked, attachment_field).delete(save=False)
            setattr(locked, field, value)
            update_fields.append(field)
        if update_fields:
            locked.save(update_fields=update_fields)
        order_uuid_hex = locked.uuid.hex
        domain_events.publish(orders_events.OrderInfoSet(order=locked, action=action))
        transaction.on_commit(lambda: notify_task.delay(order_uuid_hex))
        settlement.sync_order_in_memory(order, locked)
    return locked


def set_order_provider_info(
    *,
    order: orders_models.Order,
    provider_message: str | _UnsetType = UNSET,
    provider_message_url: str | _UnsetType = UNSET,
    provider_message_attachment: Any = UNSET,
) -> orders_models.Order:
    """Save provider-to-consumer message fields and schedule consumer notification."""
    return _set_order_party_info(
        order,
        [
            ("provider_message", provider_message),
            ("provider_message_url", provider_message_url),
            ("provider_message_attachment", provider_message_attachment),
        ],
        "provider_message_attachment",
        orders_tasks.notify_consumer_about_provider_info,
        "provider_info_set",
    )


def set_order_consumer_info(
    *,
    order: orders_models.Order,
    consumer_message: str | _UnsetType = UNSET,
    consumer_message_attachment: Any = UNSET,
) -> orders_models.Order:
    """Save consumer-to-provider message fields and schedule provider notification."""
    return _set_order_party_info(
        order,
        [
            ("consumer_message", consumer_message),
            ("consumer_message_attachment", consumer_message_attachment),
        ],
        "consumer_message_attachment",
        orders_tasks.notify_provider_about_consumer_info,
        "consumer_info_set",
    )
