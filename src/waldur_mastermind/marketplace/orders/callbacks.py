import logging

from django.core import exceptions as django_exceptions
from django.db import transaction
from django.utils.timezone import now
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.configuration import config
from waldur_core.core.enums import CoreStates
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_mastermind.common.serializers import strip_hidden_options
from waldur_mastermind.marketplace import billing_mode, hooks, signals
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes, ResourceStates
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders.utils import format_limits_list
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.utils import parse_date

logger = logging.getLogger(__name__)


def create_resource_plan_period(resource: resources_models.Resource):
    resources_models.ResourcePlanPeriod.objects.create(
        resource=resource,
        plan=resource.plan,
        start=now(),
        end=None,
    )


def close_resource_plan_period(resource: resources_models.Resource):
    resources_models.ResourcePlanPeriod.objects.filter(
        resource=resource,
        plan=resource.plan,
        end=None,
    ).update(end=now())


def resource_creation_succeeded(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.CREATE,
        OrderStates.DONE,
        validate,
    )

    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        resource.save(update_fields=["state"])

    signals.resource_creation_succeeded.send(
        sender=resources_models.Resource, instance=resource
    )
    event_logger.emit(
        "Resource {resource_name} has been created.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def resource_creation_failed(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.CREATE,
        OrderStates.ERRED,
        validate,
    )
    resource.set_state_erred()
    resource.save(update_fields=["state"])

    if order:
        copy_error_from_resource_to_order(resource, order)

    event_logger.emit(
        "Resource {resource_name} creation has failed.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )
    return order


def copy_error_from_resource_to_order(resource, order):
    update_fields = set()
    for field in ("error_message", "error_traceback"):
        new_value = getattr(resource.scope, field, "")
        current_value = getattr(order, field, "")
        if new_value != current_value:
            setattr(order, field, new_value)
            update_fields.add(field)
    if update_fields:
        order.save(update_fields=update_fields)


def resource_creation_canceled(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.CREATE,
        OrderStates.CANCELED,
        validate,
    )

    if resource.state != ResourceStates.TERMINATED:
        resource.set_state_terminated()
        resource.save(update_fields=["state"])

    event_logger.emit(
        "Resource {resource_name} creation has been canceled.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def resource_restore_succeeded(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.RESTORE,
        OrderStates.DONE,
        validate,
    )

    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        resource.save(update_fields=["state"])

    signals.resource_creation_succeeded.send(
        sender=resources_models.Resource, instance=resource
    )
    event_logger.emit(
        "Resource {resource_name} has been restored.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def resource_restore_failed(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.RESTORE,
        OrderStates.ERRED,
        validate,
    )
    resource.set_state_erred()
    resource.save(update_fields=["state"])

    if order:
        copy_error_from_resource_to_order(resource, order)

    event_logger.emit(
        "Resource {resource_name} restoration has failed.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )
    return order


def resource_restore_canceled(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.RESTORE,
        OrderStates.CANCELED,
        validate,
    )

    if resource.state != ResourceStates.TERMINATED:
        resource.set_state_terminated()
        resource.save(update_fields=["state"])

    event_logger.emit(
        "Resource {resource_name} restoration has been canceled.",
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def apply_new_options(resource, new_options):
    """Merge an order's new option values into the resource's options."""
    current_options = resource.options or {}
    current_options.update(new_options)
    resource_options = (resource.offering.resource_options or {}).get("options")
    if resource_options:
        # Options hidden by the new values lose their stored values.
        current_options = strip_hidden_options(resource_options, current_options)
    resource.options = current_options


def resource_update_succeeded(resource: resources_models.Resource, validate=False):
    """
    Handle successful resource update completion.

    This function is called either:
    1. From process_order flow (via _process_options_update, etc.)
    2. From set_state_done API endpoint (via sync_order_state)

    Uses select_for_update() to prevent race conditions when multiple
    processes try to update the resource simultaneously.
    """
    with transaction.atomic():
        # Lock the resource row to prevent concurrent modifications
        locked_resource = resources_models.Resource.objects.select_for_update().get(
            pk=resource.pk
        )

        # Completed once the resource is saved: billing reads the order being
        # applied as the one still executing.
        order = find_executing_order(locked_resource, OrderTypes.UPDATE, validate)

        email_context = {
            "resource_name": locked_resource.name,
            "support_email": config.SITE_EMAIL,
            "support_phone": config.SITE_PHONE,
        }

        if locked_resource.state != ResourceStates.OK:
            locked_resource.set_state_ok()

        limits_changed = False
        if order:
            email_context.update(
                {
                    "order_user": order.created_by.get_full_name(),
                }
            )

            plan_changed = bool(order.plan and locked_resource.plan != order.plan)
            limits_changed = bool(
                order.limits and locked_resource.limits != order.limits
            )

            # Handle options updates from order attributes
            new_options = order.attributes.get("new_options")
            if new_options:
                apply_new_options(locked_resource, new_options)
                logger.info(
                    "Updated options for resource %s (UUID: %s) from order %s",
                    locked_resource.name,
                    locked_resource.uuid.hex,
                    order.uuid.hex,
                )

            # Handle end date changes from order attributes. This is the single
            # place an approved order writes an end date, so it covers both
            # completion routes: processors that finish synchronously delegate
            # here, and offerings whose backend call is asynchronous arrive here
            # when the backend reports back. Renewal orders carry new_end_date
            # too, so keying on the attribute rather than on the action also
            # applies renewals that finish asynchronously — those used to be
            # marked done with no end date ever written.
            # A quoted limit change records the end date it was quoted with only
            # to show it: billing moves the end date when the limits are saved,
            # and writing it here first would stretch the term twice.
            new_end_date = (
                None
                if order.is_quoted_limit_change
                else parse_date(order.attributes.get("new_end_date"))
            )
            if new_end_date and locked_resource.end_date != new_end_date:
                locked_resource.end_date = new_end_date
                locked_resource.end_date_requested_by = (
                    order.consumer_reviewed_by or order.created_by
                )
                logger.info(
                    "Updated end date for resource %s (UUID: %s) to %s from order %s",
                    locked_resource.name,
                    locked_resource.uuid.hex,
                    new_end_date,
                    order.uuid.hex,
                )

            if plan_changed:
                old_plan = locked_resource.plan
                old_billing = billing_mode.describe_plan_billing(old_plan)
                new_billing = billing_mode.describe_plan_billing(order.plan)
                email_context.update(
                    {
                        "resource_old_plan": old_plan.name,
                        "resource_plan": order.plan.name,
                        "billing_consequence": billing_mode.describe_switch_consequence(
                            old_billing, new_billing
                        ),
                    }
                )
                locked_resource.plan = order.plan
                resources_log.log_resource_plan_switched(
                    locked_resource, old_plan, order.plan, old_billing, new_billing
                )
                transaction.on_commit(
                    lambda: resources_tasks.notify_about_resource_change.delay(
                        "marketplace_resource_update_succeeded",
                        email_context,
                        locked_resource.uuid,
                    )
                )
            if limits_changed:
                components_map = order.offering.get_limit_components(
                    order.plan or locked_resource.plan
                )
                email_context.update(
                    {
                        "resource_old_limits": format_limits_list(
                            components_map, locked_resource.limits
                        ),
                        "resource_limits": format_limits_list(
                            components_map, order.limits
                        ),
                    }
                )
                locked_resource.limits = order.limits
                transaction.on_commit(
                    lambda: resources_tasks.notify_about_resource_change.delay(
                        "marketplace_resource_update_limits_succeeded",
                        email_context,
                        locked_resource.uuid,
                    )
                )

            if plan_changed or limits_changed:
                locked_resource.init_cost()

        if order and limits_changed:
            # Billing prices the change as this save applies it, and records
            # the end date it moved to. Limits the backend already reported
            # were billed and recorded with that save.
            order.forget_quoted_end_date()
        locked_resource.save()
        if order:
            # Billing may have replaced a stale quote on the order with the one
            # it billed; completing saves the order in full.
            order.refresh_from_db(fields=["attributes", "cost", "old_cost"])
            getattr(order, OrderStateRouter[OrderStates.DONE])()
            order.save(update_fields=["state"])

        # Renewals that finish asynchronously are billed here; synchronous ones by the processor.
        if order and order.attributes.get("action") == "renew":
            hooks.handle_resource_renewal(locked_resource, order)

        if limits_changed:
            resources_log.log_resource_limit_update_succeeded(locked_resource)

        if limits_changed and (locked_resource.downscaled or locked_resource.paused):
            resource_uuid = str(locked_resource.uuid)
            offering_id = locked_resource.offering_id
            transaction.on_commit(
                lambda: _trigger_slurm_policy_reevaluation(resource_uuid, offering_id)
            )

        return order


def _trigger_slurm_policy_reevaluation(resource_uuid, offering_id):
    """Trigger immediate SLURM policy re-evaluation after limit changes.

    When resource limits increase on a downscaled/paused resource,
    the policy system needs to re-evaluate usage percentages so that
    QoS restrictions are lifted promptly instead of waiting for the
    next periodic evaluation cycle.
    """
    hooks.schedule_slurm_policy_evaluation(offering_id, resource_uuid)


def resource_update_failed(resource: resources_models.Resource, validate=False):
    """
    Handle failed resource update.

    Uses select_for_update() to prevent race conditions when multiple
    processes try to update the resource simultaneously.
    """
    with transaction.atomic():
        # Lock the resource row to prevent concurrent modifications
        locked_resource = resources_models.Resource.objects.select_for_update().get(
            pk=resource.pk
        )

        order = set_order_state(
            locked_resource,
            OrderTypes.UPDATE,
            OrderStates.ERRED,
            validate,
        )
        if locked_resource.state != ResourceStates.ERRED:
            locked_resource.set_state_erred()
            locked_resource.save(update_fields=["state"])
        else:
            logger.info(
                "Resource %s is already in erred state, skip transition",
                locked_resource,
            )

        event_logger.emit(
            "Resource {resource_name} update has failed.",
            event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
            event_context={"resource": locked_resource},
            scopes=resources_log.get_resource_scopes(locked_resource),
            level="error",
        )
        return order


def resource_update_canceled(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.UPDATE,
        OrderStates.CANCELED,
        validate,
    )

    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        resource.save(update_fields=["state"])
    else:
        logger.info("Resource %s is already in OK state, skip transition", resource)

    event_logger.emit(
        "Resource {resource_name} update has canceled.",
        event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_CANCELED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )
    return order


def resource_deletion_succeeded(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.TERMINATE,
        OrderStates.DONE,
        validate,
    )
    if resource.state != ResourceStates.TERMINATED:
        resource.set_state_terminated()
        resource.save(update_fields=["state"])
    else:
        logger.info(
            "Resource %s is already in terminated state, skip transition", resource
        )

    # Terminated resources keep their row, so the ResourceApiKey FK cascade never
    # fires. Delete the key rows explicitly (the agent's delete_resource already
    # removed the gateway Secret entries) so no orphan OK keys remain revealable.
    deleted, _ = resource.api_keys.all().delete()
    if deleted:
        logger.info(
            "Deleted %s API key row(s) of terminated resource %s", deleted, resource
        )

    signals.resource_deletion_succeeded.send(
        resources_models.Resource, instance=resource
    )
    event_logger.emit(
        "Resource {resource_name} has been deleted.",
        event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def resource_deletion_failed(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.TERMINATE,
        OrderStates.ERRED,
        validate,
    )
    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        resource.save(update_fields=["state"])
    else:
        logger.info("Resource %s is already in OK state, skip transition", resource)

    event_logger.emit(
        "Resource {resource_name} deletion has failed.",
        event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )
    return order


def resource_deletion_canceled(resource: resources_models.Resource, validate=False):
    order = set_order_state(
        resource,
        OrderTypes.TERMINATE,
        OrderStates.CANCELED,
        validate,
    )

    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        resource.save(update_fields=["state"])

    event_logger.emit(
        "Resource {resource_name} terminate has canceled.",
        event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_CANCELED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )
    return order


def resource_erred_on_backend(resource: resources_models.Resource, validate=False):
    if resource.state == ResourceStates.ERRED:
        return

    resource.set_state_erred()
    resource.save(update_fields=["state"])

    event_logger.emit(
        "Resource {resource_name} got error on backend.",
        event_type=EventType.MARKETPLACE_RESOURCE_ERRED_ON_BACKEND,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )


def resource_recovered_on_backend(resource: resources_models.Resource, validate=False):
    if resource.state != ResourceStates.ERRED:
        return

    resource.set_state_ok()
    resource.save(update_fields=["state"])


def set_order_state(
    resource: resources_models.Resource, order_type, new_state, validate=False
):
    order = find_executing_order(resource, order_type, validate)
    if order:
        getattr(order, OrderStateRouter[new_state])()
        order.save(update_fields=["state"])
    return order


def find_executing_order(
    resource: resources_models.Resource, order_type, validate=False
):
    """The resource's one executing order of the type, or None."""
    try:
        order = orders_models.Order.objects.get(
            resource=resource,
            type=order_type,
            state=OrderStates.EXECUTING,
        )
    except django_exceptions.ObjectDoesNotExist:
        if validate:
            raise ValidationError(
                _("Unable to complete action because related order is not found.")
            )
        logger.debug(
            "Skipping order synchronization for marketplace resource "
            "because order is not found. Resource ID: %s",
            resource.id,
        )
    except django_exceptions.MultipleObjectsReturned:
        if validate:
            raise ValidationError(
                _(
                    "Unable to complete action because multiple related orders are found."
                )
            )
        logger.debug(
            "Skipping order synchronization for marketplace resource "
            "because there are multiple active orders are found. "
            "Resource ID: %s",
            resource.id,
        )
    else:
        return order
    return None


StateRouter = {
    (CoreStates.CREATING, CoreStates.OK): resource_creation_succeeded,
    (CoreStates.CREATING, CoreStates.ERRED): resource_creation_failed,
    (CoreStates.CREATION_SCHEDULED, CoreStates.ERRED): resource_creation_failed,
    (CoreStates.UPDATING, CoreStates.OK): resource_update_succeeded,
    (CoreStates.UPDATING, CoreStates.ERRED): resource_update_failed,
    (CoreStates.UPDATE_SCHEDULED, CoreStates.ERRED): resource_update_failed,
    (CoreStates.DELETING, CoreStates.ERRED): resource_deletion_failed,
    (CoreStates.DELETION_SCHEDULED, CoreStates.ERRED): resource_deletion_failed,
    (CoreStates.OK, CoreStates.ERRED): resource_erred_on_backend,
    (CoreStates.ERRED, CoreStates.OK): resource_recovered_on_backend,
}


OrderStateRouter = {
    OrderStates.EXECUTING: "set_state_executing",
    OrderStates.DONE: "complete",
    OrderStates.ERRED: "set_state_erred",
    OrderStates.CANCELED: "cancel",
}


OrderHandlers = {
    (
        OrderTypes.CREATE,
        OrderStates.DONE,
    ): resource_creation_succeeded,
    (
        OrderTypes.CREATE,
        OrderStates.ERRED,
    ): resource_creation_failed,
    (
        OrderTypes.CREATE,
        OrderStates.CANCELED,
    ): resource_creation_canceled,
    (
        OrderTypes.UPDATE,
        OrderStates.DONE,
    ): resource_update_succeeded,
    (
        OrderTypes.UPDATE,
        OrderStates.ERRED,
    ): resource_update_failed,
    (
        OrderTypes.UPDATE,
        OrderStates.CANCELED,
    ): resource_update_canceled,
    (
        OrderTypes.TERMINATE,
        OrderStates.DONE,
    ): resource_deletion_succeeded,
    (
        OrderTypes.TERMINATE,
        OrderStates.ERRED,
    ): resource_deletion_failed,
    (
        OrderTypes.TERMINATE,
        OrderStates.CANCELED,
    ): resource_deletion_canceled,
    (
        OrderTypes.RESTORE,
        OrderStates.DONE,
    ): resource_restore_succeeded,
    (
        OrderTypes.RESTORE,
        OrderStates.ERRED,
    ): resource_restore_failed,
    (
        OrderTypes.RESTORE,
        OrderStates.CANCELED,
    ): resource_restore_canceled,
}


def sync_resource_state(instance, resource):
    key = (instance.tracker.previous("state"), instance.state)
    func = StateRouter.get(key)
    if func:
        func(resource)


def sync_order_state(order, new_state):
    key = (order.type, new_state)
    func = OrderHandlers.get(key)
    if func:
        func(order.resource)
