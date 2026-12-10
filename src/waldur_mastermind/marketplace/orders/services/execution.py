"""Execution and unified settlement commands (#1490): starting an order,
completing, failing or cancelling it, and syncing order and resource state.
"""

from __future__ import annotations

import logging
from collections.abc import Collection
from typing import Any

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import serializers

from waldur_core.core import events as domain_events
from waldur_core.core.enums import CoreStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.marketplace import hooks
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models

logger = logging.getLogger(__name__)


def check_creation_end_date_not_reached(
    order: orders_models.Order,
    resource: resources_models.Resource | None,
) -> None:
    """Refuse to provision a resource whose end date has already passed.

    Called under the ``lock_resource_then_order`` lock by every command that
    takes a creation out of pending review: ``approve_by_provider``, and
    ``start_order_execution`` for the site agent's ``set_state_executing`` and
    the start-date release. The consumer side
    refuses through ``check_project_end_date``, which cannot be used here: it
    would also refuse the terminate orders the end-date sweeps place in expired
    projects, which a provider has to approve. So only creation is checked,
    against the date the sweeps terminate on, which is also when they cancel
    the order. Restore keeps the end date the resource was terminated for, so
    it is not refused.
    """
    if order.type != OrderTypes.CREATE or resource is None:
        return
    end = resource.effective_end_date
    if end and end <= timezone.localdate():
        raise serializers.ValidationError(
            _(
                "The end date of this resource or its project passed on "
                "%(date)s, so it can no longer be provisioned."
            )
            % {"date": end}
        )


def start_order_execution(
    *,
    order: orders_models.Order,
    actor: User | None = None,
    dispatch: bool = False,
    update_resource_state: bool = False,
    from_states: Collection[int] | None = None,
    refuse_expired_creation: bool = False,
) -> orders_models.Order:
    """Transition an order to ``EXECUTING`` (locking Resource then Order) and
    optionally queue processor execution.

    ``from_states`` narrows the states the order may start from, re-checked
    under the lock; an order outside them, or one the transition does not
    allow, is refused with ``IncorrectStateException``.

    ``refuse_expired_creation`` refuses, with ``ValidationError``, a creation
    whose resource end date has passed (``check_creation_end_date_not_reached``).
    It is for callers that release a creation from pending review. Callers that
    only mirror a state reached elsewhere, such as a remote order already
    executing, leave it off.
    """
    with transaction.atomic():
        locked, locked_resource = order_checks.lock_resource_then_order(order)
        try:
            if from_states is not None and locked.state not in from_states:
                raise TransitionNotAllowed()
            locked.set_state_executing()
        except TransitionNotAllowed:
            raise IncorrectStateException(
                _("Order in state %(state)s cannot start executing.")
                % {"state": getattr(locked, "get_state_display")()}
            )
        if refuse_expired_creation:
            check_creation_end_date_not_reached(locked, locked_resource)
        locked.save(update_fields=["state"])

        if update_resource_state and locked_resource is not None:
            if locked.type == OrderTypes.UPDATE:
                locked_resource.set_state_updating()
                locked_resource.save(update_fields=["state"])
            elif locked.type == OrderTypes.TERMINATE:
                locked_resource.set_state_terminating()
                locked_resource.save(update_fields=["state"])
            order_checks.sync_resource_in_memory(order.resource, locked_resource)

        if dispatch:
            orders_tasks.process_order_on_commit(
                locked, actor or orders_utils.get_order_processing_user(locked)
            )
        order_checks.sync_order_in_memory(order, locked)
    return locked


def complete_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    output: str | None = None,
    actor: User | None = None,
    validate: bool = False,
) -> orders_models.Order | None:
    """Single settlement coordinator for ``CREATE``, ``RESTORE``, ``UPDATE`` and
    ``TERMINATE`` orders across sync processors and async callbacks."""
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource, order_type, validate
        )
        if resolved_type == OrderTypes.UPDATE:
            settled = _complete_update_order(resource, order, output, actor)
        elif resolved_type == OrderTypes.TERMINATE:
            settled = _complete_terminate_order(resource, order, output)
        elif resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            settled = _complete_create_or_restore_order(
                resource, order, resolved_type, output
            )
        else:
            raise ValueError(f"Unsupported order type: {resolved_type}")

        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, settled)
        return settled


def _mark_order_done(order: orders_models.Order | None, output: str | None) -> None:
    if order is None:
        return
    update_fields = ["state"]
    if output is not None:
        order.output = output
        update_fields.append("output")
    order.complete()
    order.save(update_fields=update_fields)


def _complete_create_or_restore_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    resolved_type: int,
    output: str | None,
) -> orders_models.Order | None:
    _mark_order_done(order, output)
    update_fields: list[str] = []
    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        update_fields.append("state")
    if update_fields:
        resource.save(update_fields=update_fields)

    domain_events.publish(
        orders_events.ResourceProvisioned(
            resource=resource, order=order, order_type=resolved_type
        )
    )
    message = (
        "Resource {resource_name} has been restored."
        if resolved_type == OrderTypes.RESTORE
        else "Resource {resource_name} has been created."
    )
    event_logger.emit(
        message,
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def _complete_terminate_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    output: str | None,
) -> orders_models.Order | None:
    _mark_order_done(order, output)
    if resource.state != ResourceStates.TERMINATED:
        resource.set_state_terminated()
        resource.save(update_fields=["state"])

    deleted, _ = getattr(resource, "api_keys").all().delete()
    if deleted:
        logger.info(
            "Deleted %s API key row(s) of terminated resource %s", deleted, resource
        )

    event_logger.emit(
        "Resource {resource_name} has been deleted.",
        event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def _complete_update_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    output: str | None,
    actor: User | None,
) -> orders_models.Order | None:
    if resource.state != ResourceStates.OK:
        resource.set_state_ok()

    limits_changed = False
    renewal_history: list[dict[str, Any]] | None = None
    if order is not None:
        limits_changed, renewal_history = (
            order_checks.prepare_resource_for_update_completion(resource, order, actor)
        )

    resource.save()

    if order is not None:
        if renewal_history is not None:
            hooks.handle_resource_renewal(resource, order)
            renewal_history[-1]["cost"] = (
                float(order.cost) if order.cost is not None else None
            )
            resource.save(update_fields=["attributes"])

        order.refresh_from_db(fields=["attributes", "cost", "old_cost"])
        _mark_order_done(order, output)

    emit_limits_updated = limits_changed or (
        order is not None
        and ("old_limits" in (order.attributes or {}) or renewal_history is not None)
    )
    if emit_limits_updated:
        resources_log.log_resource_limit_update_succeeded(resource)
        domain_events.publish(
            orders_events.ResourceLimitsApplied(resource=resource, order=order)
        )

    return order


def fail_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    error_message: str | None = None,
    error_traceback: str | None = None,
    validate: bool = False,
    terminate_never_provisioned: bool = False,
    mark_completed: bool = False,
    limit_update: bool = False,
    skip_if_finished: bool = False,
    resource_erred: bool = False,
) -> orders_models.Order | None:
    """Settle a failed order and its resource (locking Resource then Order).

    Given an ``Order`` that has already finished, this raises
    ``IncorrectStateException`` -- the answer a late failure report over the API
    gets. Internal callers that may race a concurrent settlement (sweeps,
    processor error paths, backend signal handlers) pass ``skip_if_finished``:
    the finished order and its resource are then left untouched and ``None`` is
    returned.

    ``resource_erred`` leaves the resource ERRED whatever the order type -- for a
    crash in Waldur's own processing, where nothing says a terminate order's
    resource is still intact (``mark_completed`` implies it).
    """
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource,
            order_type,
            validate,
            allow_pending_order=caller_order is not None,
            skip_finished=skip_if_finished,
        )
        if caller_order is not None and order is None:
            logger.info(
                "Order %s has already finished; leaving it and its resource as they are.",
                caller_order.pk,
            )
            return None
        if order is not None:
            _fail_locked_order(
                order,
                resource,
                resolved_type,
                error_message=error_message,
                error_traceback=error_traceback,
                mark_completed=mark_completed,
            )
            resource.refresh_from_db(fields=["state"])

        if not limit_update:
            order_checks.settle_failed_resource_state(
                resource,
                resolved_type,
                terminate_never_provisioned=terminate_never_provisioned,
                force_erred=mark_completed or resource_erred,
            )
        order_checks.emit_failure_event(
            resource,
            resolved_type,
            reason=(order.error_message if order else error_message)
            if terminate_never_provisioned
            else None,
            limit_update=limit_update,
        )
        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, order)
        return order


def _fail_locked_order(
    order: orders_models.Order,
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    error_message: str | None,
    error_traceback: str | None,
    mark_completed: bool,
) -> None:
    if mark_completed:
        order.fail()
    else:
        order.set_state_erred()

    update_fields = ["state"]
    if error_message is not None:
        order.error_message = error_message
        update_fields.append("error_message")
    if error_traceback is not None:
        order.error_traceback = error_traceback
        update_fields.append("error_traceback")

    if (
        error_message is None
        and error_traceback is None
        and resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE)
        and resource.scope is not None
    ):
        for field in ("error_message", "error_traceback"):
            scope_val = getattr(resource.scope, field, "")
            if scope_val != getattr(order, field, ""):
                setattr(order, field, scope_val)
                update_fields.append(field)

    order.save(update_fields=update_fields)


def cancel_executing_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    validate: bool = False,
) -> orders_models.Order | None:
    """Cancel an executing order and settle its resource state (Resource then Order)."""
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource, order_type, validate
        )
        if order is not None:
            order.cancel()
            order.save(update_fields=["state"])

        if resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            if resource.state != ResourceStates.TERMINATED:
                resource.set_state_terminated()
                resource.save(update_fields=["state"])
        elif resource.state != ResourceStates.OK:
            resource.set_state_ok()
            resource.save(update_fields=["state"])

        order_checks.emit_canceled_event(resource, resolved_type)
        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, order)
        return order


def sync_order_state(
    order: orders_models.Order, new_state: int
) -> orders_models.Order | None:
    if new_state == OrderStates.DONE:
        return complete_order(order_or_resource=order.resource, order_type=order.type)
    if new_state == OrderStates.ERRED:
        return fail_order(order_or_resource=order.resource, order_type=order.type)
    if new_state == OrderStates.CANCELED:
        return cancel_executing_order(
            order_or_resource=order.resource, order_type=order.type
        )
    return None


def sync_resource_state(instance: Any, resource: resources_models.Resource) -> None:
    transition_pair = (instance.tracker.previous("state"), instance.state)
    if transition_pair == (CoreStates.CREATING, CoreStates.OK):
        complete_order(order_or_resource=resource, order_type=OrderTypes.CREATE)
    elif transition_pair in (
        (CoreStates.CREATING, CoreStates.ERRED),
        (CoreStates.CREATION_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.CREATE)
    elif transition_pair == (CoreStates.UPDATING, CoreStates.OK):
        complete_order(order_or_resource=resource, order_type=OrderTypes.UPDATE)
    elif transition_pair in (
        (CoreStates.UPDATING, CoreStates.ERRED),
        (CoreStates.UPDATE_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.UPDATE)
    elif transition_pair in (
        (CoreStates.DELETING, CoreStates.ERRED),
        (CoreStates.DELETION_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.TERMINATE)
    elif transition_pair == (CoreStates.OK, CoreStates.ERRED):
        order_checks.resource_erred_on_backend(resource)
    elif transition_pair == (CoreStates.ERRED, CoreStates.OK):
        order_checks.resource_recovered_on_backend(resource)
