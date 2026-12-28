import logging

from celery import shared_task
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers

from waldur_core.core import utils as core_utils
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.catalog.secret_options import (
    OrderNotificationSecretOptions,
)
from waldur_mastermind.marketplace.enums import (
    OrderStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.task_names import task_name

logger = logging.getLogger(__name__)


def process_order_on_commit(order: orders_models.Order, user):
    serialized_order = core_utils.serialize_instance(order)
    serialized_user = core_utils.serialize_instance(user)
    transaction.on_commit(
        lambda: process_order.delay(serialized_order, serialized_user)
    )


@shared_task(name=task_name("tasks.process_order"))
def process_order(serialized_order, serialized_user):
    order = core_utils.deserialize_instance(serialized_order)
    user = core_utils.deserialize_instance(serialized_user)
    orders_utils.process_order(order, user)


@shared_task(name=task_name("tasks.notify_consumer_about_pending_order"))
def notify_consumer_about_pending_order(uuid):
    order = orders_models.Order.objects.get(uuid=uuid)
    approvers = list(orders_utils.get_consumer_approvers(order))

    if not approvers:
        return

    order_link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        project_uuid=order.project.uuid,
        order_uuid=order.uuid,
    )

    context = {
        "order_link": order_link,
        "order": order,
        "site_name": SiteSettings.load().site_name,
    }

    logger.info(
        "About to send email regarding order (%s) %s to approvers: %s",
        order.uuid,
        order,
        [approver.email for approver in approvers],
    )

    core_utils.broadcast_mail(
        "marketplace",
        "notify_consumer_about_pending_order",
        context,
        approvers,
        scope=order,
    )


@shared_task(name=task_name("tasks.notify_provider_about_pending_order"))
def notify_provider_about_pending_order(order_uuid):
    order = orders_models.Order.objects.get(uuid=order_uuid)

    approvers = list(orders_utils.get_provider_approvers(order))
    if not approvers:
        return

    link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid,
    )

    context = {
        "order_url": link,
        "order": order,
        "site_name": SiteSettings.load().site_name,
    }

    logger.info(
        "About to send email regarding order %s to approvers: %s",
        order,
        [approver.email for approver in approvers],
    )

    core_utils.broadcast_mail(
        "marketplace",
        "notify_provider_about_pending_order",
        context,
        approvers,
        scope=order,
    )


def order_is_announced_as_new(order: orders_models.Order) -> bool:
    """Whether the offering's new-order recipients should hear about this order
    once the consumer side has cleared it.

    Cheap by design: it reads the order and its offering only, so callers can
    rule out the common case -- no recipients configured -- before doing
    anything costlier.

    Orders nobody placed are not announced. Robots place orders on their own
    initiative: the cost-policy sweep creates one termination order per
    over-budget resource, and openportal mirrors remote activity. And an order
    placed automatically names the person it is for, not somebody who placed
    it: proposal allocation, and the termination sweeps when they carry an
    allocated resource's author over. Announcing any of these as a new order
    would be wrong, and all of them arrive in bulk.
    """
    if get_skip_side_effects():
        return False

    if order.created_by is None or core_utils.is_robot_user(order.created_by):
        return False

    if order.placed_automatically:
        return False

    notification_options = OrderNotificationSecretOptions.of(order.offering)
    return bool(
        notification_options.order_notification_emails
        or notification_options.order_notification_roles
    )


def notify_about_new_order_on_commit(order: orders_models.Order):
    """Schedule the new-order notification for an order the consumer side has
    cleared, if order_is_announced_as_new allows it.

    Called once per order: on creation for an order which needs no consumer
    review, and on consumer approval for one which does.
    """
    if not order_is_announced_as_new(order):
        return

    order_uuid = order.uuid
    transaction.on_commit(lambda: notify_about_new_order.delay(order_uuid))


@shared_task(name=task_name("tasks.notify_about_new_order"))
def notify_about_new_order(order_uuid):
    order = orders_models.Order.objects.get(uuid=order_uuid)

    recipients = orders_utils.get_new_order_notification_recipients(order)
    if not recipients:
        return

    link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid,
    )

    context = {
        "order_url": link,
        "order": order,
        "order_type": order.get_type_display().lower(),
        "order_attributes": orders_utils.format_order_attributes(order),
        "order_limits": orders_utils.format_order_limits(order),
        "site_name": SiteSettings.load().site_name,
    }

    logger.info(
        "About to send email regarding new order %s to recipients: %s",
        order,
        [getattr(recipient, "email", recipient) for recipient in recipients],
    )

    core_utils.broadcast_mail(
        "marketplace", "notify_about_new_order", context, recipients, scope=order
    )


@shared_task(name=task_name("tasks.notify_consumer_about_provider_info"))
def notify_consumer_about_provider_info(order_uuid):
    order = orders_models.Order.objects.get(uuid=order_uuid)

    if not LifecyclePluginOptions.of(
        order.offering
    ).notify_about_provider_consumer_messages:
        return

    recipients = []
    if order.created_by and order.created_by.email:
        recipients.append(order.created_by)
    if (
        order.consumer_reviewed_by
        and order.consumer_reviewed_by.notifications_enabled
        and order.consumer_reviewed_by.email
        and order.consumer_reviewed_by.email
        not in {recipient.email for recipient in recipients}
    ):
        recipients.append(order.consumer_reviewed_by)

    if not recipients:
        return

    link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid,
    )

    context = {
        "order_url": link,
        "order": order,
        "site_name": SiteSettings.load().site_name,
    }

    logger.info(
        "Sending provider info notification for order %s to %s",
        order,
        [recipient.email for recipient in recipients],
    )

    core_utils.broadcast_mail(
        "marketplace",
        "notify_consumer_about_provider_info",
        context,
        recipients,
        scope=order,
    )


@shared_task(name=task_name("tasks.notify_provider_about_consumer_info"))
def notify_provider_about_consumer_info(order_uuid):
    order = orders_models.Order.objects.get(uuid=order_uuid)

    if not LifecyclePluginOptions.of(
        order.offering
    ).notify_about_provider_consumer_messages:
        return

    approvers = list(orders_utils.get_provider_approvers(order))
    if not approvers:
        return

    link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid,
    )

    context = {
        "order_url": link,
        "order": order,
        "site_name": SiteSettings.load().site_name,
    }

    logger.info(
        "Sending consumer info notification for order %s to %s",
        order,
        [approver.email for approver in approvers],
    )

    core_utils.broadcast_mail(
        "marketplace",
        "notify_provider_about_consumer_info",
        context,
        approvers,
        scope=order,
    )


@shared_task(name=task_name("process_pending_start_date_orders"))
def process_pending_start_date_orders():
    """
    Finds orders that are pending activation due to a future start date
    and moves them to the EXECUTING state if the start date has been reached.
    """
    today = timezone.localdate()
    orders_to_process = orders_models.Order.objects.filter(
        state=OrderStates.PENDING_START_DATE,
        start_date__lte=today,
    )

    # Resolved once for the sweep: get_system_robot is a get_or_create, and
    # every order placed automatically would otherwise pay a query for the
    # same row.
    system_robot = core_utils.get_system_robot()

    for order in orders_to_process:
        logger.info(
            "Processing order %s (%s) as its start date %s has been reached.",
            order,
            order.id,
            order.start_date,
        )
        try:
            orders_services.start_order_execution(
                order=order,
                actor=orders_utils.get_order_processing_user(order, system_robot),
                dispatch=True,
                from_states=(OrderStates.PENDING_START_DATE,),
                refuse_expired_creation=True,
            )
        except serializers.ValidationError:
            # A creation whose end date passed before its start date came:
            # the end-date sweep cancels it instead of it being provisioned.
            logger.info(
                "Order %s (%s) is past its resource end date; leaving it to "
                "the end-date sweep.",
                order,
                order.id,
            )
        except IncorrectStateException:
            # Canceled, rejected or started by someone else since the query
            # ran; the rest of the batch still goes ahead.
            logger.info(
                "Order %s (%s) left pending start date meanwhile; skipping it.",
                order,
                order.id,
            )


@shared_task(name=task_name("process_pending_project_orders"))
def process_pending_project_orders():
    """Process orders for projects that have become active."""
    active_project_ids = structure_models.Project.objects.filter(
        start_date__lte=timezone.localdate()
    ).values_list("id", flat=True)
    orders = orders_models.Order.objects.filter(
        state=OrderStates.PENDING_PROJECT, project__in=active_project_ids
    )
    # Same reason as the start-date sweep above: one get_or_create for the
    # batch rather than one per order.
    system_robot = core_utils.get_system_robot()
    for order in orders:
        continue_order_processing(order, system_robot)


def continue_order_processing(order: orders_models.Order, system_robot=None):
    """
    Advances an order to the next logical state after consumer/project approval.
    Checks for provider review and the order's own start_date.

    ``system_robot`` is an optional pre-resolved robot for callers sweeping a
    batch; see ``utils.get_order_processing_user``.
    """
    orders_services.approve_by_project(order=order, system_robot=system_robot)


@shared_task(name=task_name("tasks.notify_user_that_order_been_rejected"))
def notify_user_that_order_been_rejected(order_uuid):
    try:
        order = orders_models.Order.objects.get(uuid=order_uuid)
    except orders_models.Order.DoesNotExist:
        logger.warning(
            f"Cannot send rejection notification: Order {order_uuid} not found."
        )
        return

    if not order.created_by or not order.created_by.email:
        logger.warning(
            f"Cannot send rejection notification: Order {order_uuid} has no valid user email."
        )
        return

    link = core_utils.format_homeport_link(
        "marketplace-order-details/{order_uuid}/",
        order_uuid=order.uuid,
    )

    context = {
        "order_url": link,
        "order": order,
        "site_name": SiteSettings.load().site_name,
        "order_type": order.get_type_display().lower(),
    }

    core_utils.broadcast_mail(
        "marketplace",
        "notification_to_user_that_order_been_rejected",
        context,
        [order.created_by],
        scope=order,
    )
