import logging

from django.contrib.contenttypes.models import ContentType
from django.db import transaction

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_core.structure.models import Project
from waldur_core.users import models as users_models
from waldur_core.users.enums import InvitationState
from waldur_core.users.tasks import process_invitation
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_approval
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.log import get_order_scopes
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.orders.permissions import (
    order_should_not_be_reviewed_by_consumer,
)
from waldur_mastermind.marketplace.resources import log as resources_log

logger = logging.getLogger(__name__)


ORDER_STATE_HANDLERS = {
    OrderStates.EXECUTING: (
        EventType.MARKETPLACE_ORDER_APPROVED,
        "Marketplace order for resource {resource_name} has been approved. Type: {type}",
    ),
    OrderStates.REJECTED: (
        EventType.MARKETPLACE_ORDER_REJECTED,
        "Marketplace order for resource {resource_name} has been rejected. Type: {type}",
    ),
    OrderStates.DONE: (
        EventType.MARKETPLACE_ORDER_COMPLETED,
        "Marketplace order for resource {resource_name} has been completed. Type: {type}",
    ),
    OrderStates.CANCELED: (
        EventType.MARKETPLACE_ORDER_TERMINATED,
        "Marketplace order for resource {resource_name} has been terminated. Type: {type}",
    ),
    OrderStates.ERRED: (
        EventType.MARKETPLACE_ORDER_FAILED,
        "Marketplace order for resource {resource_name} has been marked as failed. Type: {type}",
    ),
}

RESOURCE_TYPE_HANDLERS = {
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_REQUESTED,
        "Resource {resource_name} deletion has been requested.",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_REQUESTED,
        "Resource {resource_name} update has been requested.",
    ),
}


def log_order_events(sender, instance: Order, created=False, **kwargs):
    """Log order creation and state transition events."""
    order = instance

    if created:
        if (
            order.state
            not in (OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER)
            or not order.resource
        ):
            return

        if order.type in RESOURCE_TYPE_HANDLERS:
            event_type, message = RESOURCE_TYPE_HANDLERS[order.type]
            event_logger.emit(
                message,
                event_type=event_type,
                event_context={"resource": order.resource},
                scopes=resources_log.get_resource_scopes(order.resource),
            )

    elif order.tracker.has_changed("state") and order.state in ORDER_STATE_HANDLERS:
        event_type, message = ORDER_STATE_HANDLERS[order.state]
        event_logger.emit(
            message,
            event_type=event_type,
            event_context={
                "order": order,
                "type": order.get_type_display(),
                "resource_name": order.resource.name,
            },
            scopes=get_order_scopes(order),
        )


def notify_approvers_when_order_is_created(
    sender, instance: Order, created=False, **kwargs
):
    """Notify approvers when an order is created."""
    if get_skip_side_effects():
        return

    order: orders_models.Order = instance
    if created and order.state in (
        OrderStates.PENDING_CONSUMER,
        OrderStates.PENDING_PROVIDER,
    ):
        if order_should_not_be_reviewed_by_consumer(order):
            # An order can arrive with its consumer review already recorded --
            # proposal allocation stamps the call manager who accepted the
            # proposal. review_by_consumer overwrites both fields and saves
            # every column, so recording it again would discard that
            # timestamp and cost one extra UPDATE per granted resource.
            if order.consumer_reviewed_by_id is None:
                order.review_by_consumer(order.created_by)
            next_state = orders_utils.next_order_state(order)
            if next_state in (
                OrderStates.PENDING_PROJECT,
                OrderStates.PENDING_START_DATE,
            ):
                order.state = next_state
                order.save(update_fields=["state"])
                return
            if next_state == OrderStates.EXECUTING:
                order.set_state_executing()
                order.save()
                logger.info(
                    "Processing order %s (%s) without approvals, resource %s",
                    order,
                    order.id,
                    order.resource,
                )
                orders_tasks.process_order_on_commit(
                    order, orders_utils.get_order_processing_user(order)
                )
            else:
                order.state = OrderStates.PENDING_PROVIDER
                order.save(update_fields=["state"])
                transaction.on_commit(
                    lambda: orders_tasks.notify_provider_about_pending_order.delay(
                        order.uuid
                    )
                )
        else:
            transaction.on_commit(
                lambda: orders_tasks.notify_consumer_about_pending_order.delay(
                    order.uuid
                )
            )


def notify_recipients_when_order_needs_no_consumer_approval(
    sender, instance: Order, created=False, **kwargs
):
    """Notify the offering's configured recipients about an order needing no consumer review.

    The recipients are told about an order once the consumer side has cleared
    it, because that is when the provider can act on it. An order which still
    waits for consumer review is announced by
    order_approval.transition_order_from_consumer_approval when it is approved,
    and never if it is rejected. Every other order has nothing left to wait for
    on the consumer side, so it is announced now: offerings which auto-approve
    are covered too. The task re-reads the order after commit, so state changes
    made later in the creating transaction are irrelevant.

    Import commands and the orphan-resource reconciliation sweep insert orders
    directly in a terminal state, as audit records for work that already
    happened, so those are skipped as well. The remaining guards against orders
    nobody placed live in tasks.order_is_announced_as_new.
    """
    if not created:
        return

    if instance.state in OrderStates.TERMINAL_STATES:
        return

    # Rule out offerings without recipients before the consumer-review check
    # below, which costs permission queries on every order creation.
    if not orders_tasks.order_is_announced_as_new(instance):
        return

    if (
        instance.state == OrderStates.PENDING_CONSUMER
        and not order_should_not_be_reviewed_by_consumer(instance)
    ):
        return

    orders_tasks.notify_about_new_order_on_commit(instance)


def maybe_auto_approve_order_for_project(
    sender, instance: Order, created=False, **kwargs
):
    """Auto-approve a newly created PENDING_CONSUMER order if the project has
    an enabled auto-approval rule (its own or, without one, its organization's)
    and the order qualifies.
    """
    if get_skip_side_effects():
        return
    if not created:
        return
    if instance.state != OrderStates.PENDING_CONSUMER:
        return

    order_pk = instance.pk
    transaction.on_commit(lambda: order_approval.try_apply_auto_approval(order_pk))


def process_invitations_and_orders_when_project_start_date_is_unset(
    sender, instance: Project, created=False, **kwargs
):
    """Process pending invitations and orders when a project's start date is unset."""
    if created:
        return

    project = instance

    if not project.tracker.has_changed("start_date"):
        return

    if project.start_date:
        return

    project_content_type = ContentType.objects.get_for_model(structure_models.Project)
    invitations = users_models.Invitation.objects.filter(
        state=InvitationState.PENDING_PROJECT,
        object_id=project.id,
        content_type=project_content_type,
    )
    for invitation in invitations:
        invitation.state = InvitationState.PENDING
        invitation.save()
        sender = invitation.created_by and (
            invitation.created_by.full_name or invitation.created_by.username
        )
        # Bind the values now. The lambda runs after the loop when the
        # project save is inside a transaction, and would otherwise mail
        # the last invitation once per row.
        transaction.on_commit(
            lambda invitation_uuid=invitation.uuid.hex, sender=sender: (
                process_invitation.delay(invitation_uuid, sender)
            )
        )

    orders = orders_models.Order.objects.filter(
        state=OrderStates.PENDING_PROJECT, project=project
    )
    for order in orders:
        orders_tasks.continue_order_processing(order)


def update_resource_state_on_order_creation(
    sender, instance: Order, created=False, **kwargs
):
    """Update resource state when an order is created."""
    if not created:
        return

    if get_skip_side_effects():
        return

    order = instance
    if order.state in OrderStates.TERMINAL_STATES:
        return

    if order.resource.state == ResourceStates.ERRED:
        return

    resource = order.resource

    if order.type == OrderTypes.UPDATE and resource.state != ResourceStates.UPDATING:
        resource.set_state_updating()
        resource.save(update_fields=["state"])
    elif order.type == OrderTypes.TERMINATE:
        resource.set_state_terminating()
        resource.save(update_fields=["state"])


def update_resource_state_on_order_rejection_error_or_cancellation(
    sender, instance: Order, created=False, **kwargs
):
    """Update resource state when an order is rejected, erred or canceled."""
    order: orders_models.Order = instance
    if not order.tracker.has_changed("state"):
        return
    resource = order.resource
    if order.state in (OrderStates.REJECTED, OrderStates.CANCELED):
        # CREATE and RESTORE both mean the resource never came up, so a refused
        # one goes back to TERMINATED — which is also what restore_validators
        # require, so the user can ask again. RESTORE needs saying explicitly:
        # the restore view moves the resource TERMINATED -> CREATING before the
        # order exists, so without this branch a refused restore would fall
        # through to set_state_ok() and leave a resource that was never
        # restored looking alive.
        if order.type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            resource.set_state_terminated()
            resource.save(update_fields=["state"])

        elif resource.state != ResourceStates.OK:
            resource.set_state_ok()
            resource.save(update_fields=["state"])

    elif order.state == OrderStates.ERRED:
        if resource.state != ResourceStates.CREATING:
            return
        if resource.backend_id in [None, ""]:
            logger.info("Terminating %s", resource)
            resource.set_state_terminated()
        else:
            logger.info("Setting state of %s to Erred", resource)
            resource.set_state_erred()

        resource.save(update_fields=["state"])


def sync_resource_limit_when_order(sender, instance: Order, created=False, **kwargs):
    """Synchronize resource limits when an order is created."""
    order = instance
    if order.type != OrderTypes.CREATE:
        return
    if order.resource.state != ResourceStates.CREATING:
        return
    update_fields = set()
    for prop in ("limits", "attributes", "plan_id"):
        if order.tracker.has_changed(prop):
            setattr(order.resource, prop, getattr(order, prop))
            update_fields.add(prop)
    if update_fields:
        order.resource.save(update_fields=update_fields)


def notify_user_about_rejected_order(sender, instance: Order, created=False, **kwargs):
    """Notify user about rejected order."""
    if created:
        return

    order = instance

    if order.completed_at is not None:
        return

    if (
        order.tracker.has_changed("state")
        and order.state in OrderStates.TERMINAL_STATES
    ):
        if order.state == OrderStates.REJECTED:
            orders_tasks.notify_user_that_order_been_rejected.delay(order.uuid.hex)


def trigger_user_action_recalculation_on_order_state_change(
    sender, instance: Order, created=False, **kwargs
):
    """
    Trigger immediate UserAction recalculation when Order state changes.

    This ensures that when an order is approved, rejected, cancelled, or completed,
    the related UserActions are immediately cleaned up for all affected users
    rather than waiting for the next periodic update.
    """
    if created:
        return

    if not instance.tracker.has_changed("state"):
        return

    previous_state = instance.tracker.previous("state")
    current_state = instance.state

    # Only trigger recalculation when transitioning out of pending states
    pending_states = (
        OrderStates.PENDING_CONSUMER,
        OrderStates.PENDING_PROVIDER,
        OrderStates.PENDING_PROJECT,
        OrderStates.PENDING_START_DATE,
    )

    if previous_state not in pending_states:
        return

    logger.info(
        f"Order {instance.uuid} state changed from {previous_state} to {current_state}, "
        "triggering UserAction recalculation"
    )

    # Import here to avoid circular imports
    from waldur_core.user_actions.tasks import update_actions_for_provider

    # Schedule recalculation for the pending_order provider
    transaction.on_commit(lambda: update_actions_for_provider.delay("pending_order"))
