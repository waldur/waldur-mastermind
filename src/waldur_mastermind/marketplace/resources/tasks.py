import collections
import datetime
import logging
import traceback
from typing import cast

from celery import shared_task
from dateutil.relativedelta import relativedelta
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import exceptions, hooks, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import (
    SITE_AGENT_OFFERING,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import lifecycle as resources_lifecycle
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.resources.settings_groups import (
    ResourceNotificationSettings,
)
from waldur_mastermind.marketplace.task_names import task_name

logger = logging.getLogger(__name__)


@shared_task(name=task_name("tasks.notify_about_resource_change"))
def notify_about_resource_change(event_type, context, resource_uuid):
    resource = resources_models.Resource.objects.get(uuid=resource_uuid)
    users = list(resource.project.get_mailable_users())
    core_utils.broadcast_mail("marketplace", event_type, context, users, scope=resource)


@shared_task(name=task_name("tasks.terminate_resource"))
def terminate_resource(serialized_resource, serialized_user):
    """Terminate a resource."""
    resource = core_utils.deserialize_instance(serialized_resource)
    user = core_utils.deserialize_instance(serialized_user)
    try:
        resources_utils.terminate_resource(resource, user)
    except resources_utils.TerminationRefused as exc:
        raise exceptions.ResourceTerminateException(exc.rendered) from exc


def _ready_for_scheduled_termination_filter() -> Q:
    """Resources eligible for the daily end-date termination sweep.

    Includes resources still in OK/ERRED, plus resources already stuck in
    TERMINATING because an earlier termination request is awaiting consumer
    approval (state=PENDING_CONSUMER) that the requester couldn't grant
    themselves — otherwise such a resource would never be revisited by the
    sweep, since it no longer matches state__in=(OK, ERRED).
    """
    return Q(state__in=(ResourceStates.OK, ResourceStates.ERRED)) | Q(
        state=ResourceStates.TERMINATING,
        order__type=OrderTypes.TERMINATE,
        order__state=OrderStates.PENDING_CONSUMER,
    )


# A creation still waiting for somebody: nothing exists at the provider yet.
# PENDING_ORDER_STATES is not used because it includes EXECUTING, which
# is left out here: the provider is building the resource, and once it is OK
# the sweep terminates it like any other.
_UNPROVISIONED_ORDER_STATES = (
    OrderStates.PENDING_CONSUMER,
    OrderStates.PENDING_PROVIDER,
    OrderStates.PENDING_PROJECT,
    OrderStates.PENDING_START_DATE,
)


def _unprovisioned_orders(resources):
    """Pending creation orders of ``resources`` still CREATING.

    Restore is left out: it keeps the end date the resource was terminated
    for, and cancelling it would leave no way to bring such a resource back.
    """
    return orders_models.Order.objects.filter(
        resource__in=resources,
        resource__state=ResourceStates.CREATING,
        type=OrderTypes.CREATE,
        state__in=_UNPROVISIONED_ORDER_STATES,
    ).select_related(
        "resource",
        "resource__offering",
        "resource__project",
        "resource__project__customer",
    )


def _cancel_unprovisioned_orders(orders, effective_end, today, comment):
    """Cancel the orders whose resource ended before it was provisioned.

    The end-date sweeps terminate OK and ERRED resources only, and a terminate
    order is refused for a CREATING one, so a creation still awaiting approval
    when its end date passed was left pending for good: it held the expired
    project open, and a provider could still approve it. Cancelling is the
    termination here: a cancelled creation leaves the resource TERMINATED
    (``update_resource_state_on_order_rejection_error_or_cancellation``), and
    there is nothing at the provider to remove.

    ``effective_end`` is the date the sweep terminates on, grace included, so a
    creation is kept as long as a running resource would be kept.

    An order that cannot be cancelled is logged and skipped, so one failure
    does not hold back the rest of the sweep; the next run retries it.
    """
    for order in orders:
        end = effective_end(order.resource)
        if not end or end > today:
            continue
        try:
            with transaction.atomic():
                locked, _resource = order_checks.lock_resource_then_order(order)
                # Approved or withdrawn since it was read: an executing order
                # is the provider's to finish.
                if locked.state not in _UNPROVISIONED_ORDER_STATES:
                    continue
                orders_services.cancel_order(order=locked, termination_comment=comment)
        except Exception:
            logger.exception(
                "Unable to cancel %s order %s of resource %s past its end date %s.",
                order.get_type_display(),
                order.uuid.hex,
                order.resource.uuid.hex,
                end,
            )
            continue
        logger.info(
            "Cancelled %s order %s of resource %s: its end date passed on %s "
            "before it was provisioned.",
            order.get_type_display(),
            order.uuid.hex,
            order.resource.uuid.hex,
            end,
        )


def _pause_before_scheduled_termination(resources, pause=None):
    """Pause resources that are about to be terminated for their project's end date.

    A termination can fail and be retried the next day (a SLURM account with
    jobs still running, say); meanwhile the resource is back in OK. The pause
    keeps it closed to new work until the termination goes through, and
    ``is_held_by_project_grace`` keeps anything else from lifting it.
    """
    pause = pause or resources_utils.pause_for_project_end_date
    for resource in resources.filter(
        offering__plugin_options__supports_pausing=True, paused=False
    ):
        pause(resource)


def _follow_grace_window(resource, today, open_grace_ids):
    """Pause a resource inside its grace window and send the grace signal.

    Only a resource in its window, or one a provider still holds an open
    signal for, is looked at, so the daily run does not read the event feed
    for every resource whose end date has passed.
    """
    in_grace = resource.is_in_grace_period_on(today)
    if not (in_grace or resource.pk in open_grace_ids):
        return
    if (
        in_grace
        and resource.state != ResourceStates.TERMINATING
        and LifecyclePluginOptions.of(resource.offering).supports_pausing
    ):
        resources_utils.pause_for_grace(resource, today)
    resources_utils.sync_grace_period_signal(resource, today)


def _end_grace_windows(resources, today, open_grace_ids):
    """Send "ended" for resources terminated while their window is open."""
    for resource in resources.select_related("offering", "project__customer"):
        if resource.pk in open_grace_ids or resource.is_in_grace_period_on(today):
            resources_utils.end_grace_period_signal(resource)


@shared_task(name=task_name("follow_offering_grace_windows"))
def follow_offering_grace_windows(offering_id):
    """Apply a changed offering grace length to the offering's resources.

    Lifts the grace pause the new length no longer holds, pauses resources now
    inside their window, and sends started, ended or cancelled with the
    site-agent update. Termination is left to the daily tasks.
    """
    today = timezone.localdate()
    resources = (
        resources_models.Resource.objects.filter(offering_id=offering_id)
        .filter(Q(end_date__lte=today) | Q(project__end_date__lte=today))
        .exclude(state=ResourceStates.TERMINATED)
    )
    resources_utils.release_project_grace_pauses(resources, today)
    open_grace_ids = resources_utils.resources_with_open_grace_signal()
    for resource in resources.select_related(
        "offering", "offering__customer", "project", "project__customer"
    ):
        _follow_grace_window(resource, today, open_grace_ids)


@shared_task(name=task_name("terminate_resources_if_project_end_date_has_been_reached"))
def terminate_resources_if_project_end_date_has_been_reached():
    """Terminate resources when their offering-resolved project end has passed.

    Also pauses resources that are inside the grace window, when the offering
    supports pausing, and lifts that pause from resources whose end date has
    left the window (see the project and resource save handlers, and
    ``release_project_grace_pauses`` below). The length is the offering's
    ``grace_period_days`` when set, otherwise the project and organization
    length. 0 and the legacy ``disable_grace_period`` terminate on the raw
    project end date.
    """
    today = timezone.localdate()

    # Recover grace-period pauses missing their marker, then lift the ones whose
    # project left the grace period. A safety net for the release done when a
    # project is saved: also covers end dates changed without a save signal.
    resources_utils.adopt_grace_period_pauses()
    resources_utils.release_project_grace_pauses(
        resources_models.Resource.objects.all(), today
    )
    open_grace_ids = resources_utils.resources_with_open_grace_signal()

    # A future project end date cannot be in grace and cannot be due: the
    # length is never negative. Resource end dates are the other task.
    for project in structure_models.Project.available_objects.filter(
        end_date__lte=today
    ):
        resources = resources_models.Resource.objects.filter(
            project=project
        ).select_related("offering", "project", "project__customer")
        active = resources.exclude(state=ResourceStates.TERMINATED)
        org_end = project.get_effective_end_date()
        if org_end and org_end <= today and not active.exists():
            event_logger.emit(
                "Project {project_name} is going to be deleted because end date has been reached and there are no active resources.",
                event_type=EventType.PROJECT_DELETION_TRIGGERED,
                event_context={"project": project},
                scopes=[project, project.customer],
            )
            project.delete()
            continue

        # The query above leaves only projects with an end date.
        if cast(datetime.date, project.end_date) < today:
            for resource in active:
                _follow_grace_window(resource, today, open_grace_ids)

        due_by_comment = collections.defaultdict(list)
        due = resources.filter(
            _ready_for_scheduled_termination_filter(),
            offering__parent=None,
        ).distinct()
        for resource in due:
            project_end = resource.project_effective_end()
            if not project_end or project_end > today:
                continue
            days = resource.project_grace_days()
            comment = (
                f"Project end date for this offering has been reached on {today} "
                f"({days} day grace period)."
            )
            due_by_comment[comment].append(resource.pk)
        for comment, pks in due_by_comment.items():
            terminating = resources_models.Resource.objects.filter(pk__in=pks)
            logger.info(
                "About to terminate resources from project %s: %s",
                project.uuid,
                ",".join(str(pk) for pk in pks),
            )
            _end_grace_windows(terminating, today, open_grace_ids)
            _pause_before_scheduled_termination(terminating)
            resources_utils.schedule_resources_termination(
                terminating,
                termination_comment=comment,
            )

        # Child offerings are included, unlike the termination above: a
        # pending creation does not go away with its parent, and provider
        # approval refuses it, so without this it would hold the project open.
        _cancel_unprovisioned_orders(
            _unprovisioned_orders(resources),
            resources_models.Resource.project_effective_end,
            today,
            f"Project end date for this offering has been reached on {today} "
            "before the resource was provisioned.",
        )


@shared_task(
    name=task_name(
        "terminate_resources_in_state_erred_without_backend_id_and_failed_terminate_order"
    )
)
def terminate_resources_in_state_erred_without_backend_id_and_failed_terminate_order():
    """Clean up erred site-agent resources that failed both creation and termination."""
    termination_offerings_types = [SITE_AGENT_OFFERING]
    resources = resources_models.Resource.objects.filter(
        state=ResourceStates.ERRED,
        backend_id="",
        offering__type__in=termination_offerings_types,
    )
    # Get the uuids of resources that have a failed creation order
    failed_creation_resources = (
        orders_models.Order.objects.filter(
            resource__in=resources,
            type=OrderTypes.CREATE,
            state=OrderStates.ERRED,
        )
        .order_by("-created")
        .values_list("resource__uuid", flat=True)
    )

    # Get the uuids of resources that have a failed latest termination order
    resources_with_last_termination_order_erred = (
        orders_models.Order.objects.filter(
            resource__in=resources,
            type=OrderTypes.TERMINATE,
            state=OrderStates.ERRED,
        )
        .order_by("-created")
        .values_list("resource__uuid", flat=True)
    )

    # Get the uuids of resources that have a failed creation order and the latest termination order is in ERRED state
    uuids_resources_to_terminate = list(
        set(failed_creation_resources)
        & set(resources_with_last_termination_order_erred)
    )

    # Get the resources that have a failed creation order and the latest termination order is in ERRED state
    resources_to_terminate = resources_models.Resource.objects.filter(
        uuid__in=uuids_resources_to_terminate
    )
    logger.info(f"Resources to delete during daily cleanup: {resources_to_terminate}")
    # Delete the resources, associated orders should be deleted automatically due to CASCADE delete
    for resource in resources_to_terminate:
        resource.delete()


@shared_task(name=task_name("reset_stuck_updating_resources"))
def reset_stuck_updating_resources():
    """
    Reset marketplace resources stuck in UPDATING state.

    This task handles two scenarios where a resource remains in UPDATING state:

    1. The resource's UPDATE order has been completed (state=DONE) but the resource
       state wasn't transitioned to OK due to a race condition.

    2. The resource was set to UPDATING by a backend operation (e.g., sync/pull)
       without an order, but the operation finished without updating the state.
       In this case, if no UPDATE order exists or is executing, and the resource
       has been stuck for more than 1 hour, it is reset to OK.

    For each stuck resource, the task transitions it to OK state.
    """
    # Subquery to get the latest UPDATE order state for each resource
    latest_update_order_state = (
        orders_models.Order.objects.filter(
            resource=OuterRef("pk"),
            type=OrderTypes.UPDATE,
        )
        .order_by("-created")
        .values("state")[:1]
    )

    # Check if there's any executing UPDATE order for the resource
    has_executing_update_order = orders_models.Order.objects.filter(
        resource=OuterRef("pk"),
        type=OrderTypes.UPDATE,
        state=OrderStates.EXECUTING,
    )

    # Find all resources stuck in UPDATING state
    stuck_resources = (
        resources_models.Resource.objects.filter(
            state=ResourceStates.UPDATING,
        )
        .annotate(
            latest_update_order_state=Subquery(latest_update_order_state),
            has_executing_order=Exists(has_executing_update_order),
        )
        .filter(
            # Case 1: Latest UPDATE order is completed (DONE)
            # If the most recent order is done, reset regardless of older orders
            Q(latest_update_order_state=OrderStates.DONE)
            |
            # Case 2: No executing order and stuck for more than 1 hour
            # This handles resources set to UPDATING by backend operations without orders
            Q(
                has_executing_order=False,
                modified__lt=timezone.now() - datetime.timedelta(hours=1),
            )
        )
    )

    for resource in stuck_resources:
        try:
            reason = (
                "UPDATE order is completed"
                if resource.latest_update_order_state == OrderStates.DONE
                else "no active UPDATE order and stuck for over 1 hour"
            )
            logger.info(
                "Resetting stuck resource %s (UUID: %s) from UPDATING to OK "
                "because %s.",
                resource.name,
                resource.uuid.hex,
                reason,
            )
            resource.set_state_ok()
            resources_lifecycle.save_and_publish(resource, update_fields=["state"])
        except Exception as e:
            logger.exception(
                "Failed to reset stuck resource %s (UUID: %s): %s",
                resource.name,
                resource.uuid.hex,
                str(e),
            )


@shared_task(name=task_name("notify_about_stale_resource"))
def notify_about_stale_resource():
    """Notify customers about resources that have not generated invoice items in the last 3 months."""
    if not ResourceNotificationSettings.load().enable_stale_resource_notifications:
        return

    today = datetime.datetime.today()
    prev_1 = today - relativedelta(months=1)
    prev_2 = today - relativedelta(months=2)
    actual_resources_ids = hooks.get_billed_resource_ids_for_months(
        [
            (today.year, today.month),
            (prev_1.year, prev_1.month),
            (prev_2.year, prev_2.month),
        ]
    )

    # Only a resource that existed for the whole window is judged by it. One
    # created since the window opened has invoice items for part of it at
    # most -- on a zero-priced offering, unpriced ones only -- and was reported
    # as stale the day after it was ordered.
    window_start = timezone.make_aware(datetime.datetime(prev_2.year, prev_2.month, 1))
    resources = (
        resources_models.Resource.objects.exclude(id__in=actual_resources_ids)
        .exclude(created__gte=window_start)
        .exclude(
            Q(state=ResourceStates.TERMINATED)
            | Q(state=ResourceStates.TERMINATING)
            | Q(state=ResourceStates.CREATING)
        )
        .exclude(offering__billable=False)
        .select_related("project__customer")
    )
    # One mail per address, as before. It is recorded against the account
    # only when one account owns everything listed: accounts that share an
    # address may be different people, and one must not read the other's
    # resources in their notifications.
    address_resources = collections.defaultdict(list)
    address_owners = collections.defaultdict(dict)
    customer_owners = {}

    for resource in resources:
        customer = resource.project.customer
        if customer.id not in customer_owners:
            customer_owners[customer.id] = list(
                customer.get_mailable_owners().order_by("id")
            )
        resource_url = core_utils.format_homeport_link(
            "resource-details/{resource_uuid}/",
            project_uuid=resource.project.uuid.hex,
            resource_uuid=resource.uuid.hex,
        )

        for owner in customer_owners[customer.id]:
            address_owners[owner.email][owner.pk] = owner
            address_resources[owner.email].append(
                {"resource": resource, "resource_url": resource_url}
            )

    for address, value in address_resources.items():
        core_utils.broadcast_mail(
            "marketplace",
            "notification_about_stale_resources",
            {"resources": value},
            [_only_owner(address, address_owners[address])],
        )


def _only_owner(address, owners):
    """The account a stale-resources mail to ``address`` is recorded
    against: the one owner, or none (the address) when several share it."""
    return next(iter(owners.values())) if len(owners) == 1 else address


@shared_task(name=task_name("delete_expired_project"))
def delete_expired_project(project_uuid):
    """Delete an expired project once all of its resources are terminated."""
    try:
        project = structure_models.Project.available_objects.select_related(
            "customer"
        ).get(uuid=project_uuid)
    except structure_models.Project.DoesNotExist:
        return
    # Re-validate: state may have changed between scheduling and execution.
    if not project.is_expired:
        return
    has_active_resources = (
        resources_models.Resource.objects.filter(project=project)
        .exclude(
            state__in=(
                ResourceStates.ERRED,
                ResourceStates.TERMINATED,
            )
        )
        .exists()
    )
    if has_active_resources:
        return
    event_logger.emit(
        "Project {project_name} is going to be deleted because end date has been reached and there are no active resources.",
        event_type=EventType.PROJECT_DELETION_TRIGGERED,
        event_context={"project": project},
        scopes=[project, project.customer],
    )
    project.delete()
    logger.info("Expired project %s has been deleted.", project_uuid)


@shared_task(name=task_name("unlink_resource"))
def unlink_resource(resource_uuid):
    """Delete a resource and its scope from the database without touching the backend.

    All or nothing, as when this ran inside the request's transaction. The row
    lock makes a repeated unlink wait for the first and then find nothing to do.
    """
    try:
        with transaction.atomic():
            resource = (
                resources_models.Resource.objects.select_for_update()
                .filter(uuid=resource_uuid)
                .first()
            )
            if not resource:
                return
            if resource.scope:
                resource.scope.delete()
            # Before the delete: a deleted resource has no id for its feed entry.
            event_logger.emit(
                "Resource {resource_name} has been unlinked.",
                event_type=EventType.MARKETPLACE_RESOURCE_UNLINKED,
                event_context={"resource": resource},
                scopes=resources_log.get_resource_scopes(resource),
            )
            resource.delete()
    except Exception as exc:
        _record_unlink_failure(resource_uuid, exc)
        raise
    logger.info("Resource %s has been unlinked.", resource_uuid)


def _record_unlink_failure(resource_uuid, exc):
    """Show a failed unlink on the resource. Call it while handling ``exc``.

    Erred also lets bulk Unlink retry it. A duplicate task waiting on the row may
    have unlinked the resource by now, so it can be gone.
    """
    with transaction.atomic():
        resource = (
            resources_models.Resource.objects.select_for_update()
            .filter(uuid=resource_uuid)
            .first()
        )
        if not resource:
            return
        if resource.state != ResourceStates.TERMINATED:
            resource.set_state_erred()
        resource.error_message = str(exc)
        resource.error_traceback = traceback.format_exc()
        resources_lifecycle.save_and_publish(
            resource, update_fields=["state", "error_message", "error_traceback"]
        )


@shared_task(name=task_name("terminate_expired_resources"))
def terminate_expired_resources():
    """Terminate marketplace resources that have reached their end date.

    An offering ``grace_period_days`` above 0 extends that date. Until the
    extended date, a resource that supports pausing is paused and the grace
    signal is sent; it is not terminated. Unset offering grace keeps the raw
    end date as a hard stop.
    """
    today = timezone.localdate()
    _cancel_unprovisioned_orders(
        _unprovisioned_orders(
            resources_models.Resource.objects.filter(end_date__lte=today)
        ),
        resources_models.Resource.resource_effective_end,
        today,
        f"Resource expired on {today} before it was provisioned.",
    )
    candidates = (
        resources_models.Resource.objects.filter(
            _ready_for_scheduled_termination_filter(),
            end_date__lte=today,
        )
        .select_related("offering", "project", "project__customer")
        .distinct()
    )
    open_grace_ids = resources_utils.resources_with_open_grace_signal()
    to_terminate = []
    for resource in candidates:
        resource_end = resource.resource_effective_end()
        if resource_end and resource_end > today:
            _follow_grace_window(resource, today, open_grace_ids)
            continue
        to_terminate.append(resource.pk)
    if not to_terminate:
        return
    expired_resources = resources_models.Resource.objects.filter(pk__in=to_terminate)
    logger.info(
        "About to terminate expired resources: %s",
        ",".join([f"{r.uuid}, {r.name}" for r in expired_resources]),
    )
    _end_grace_windows(expired_resources, today, open_grace_ids)
    _pause_before_scheduled_termination(
        expired_resources, pause=resources_utils.pause_for_resource_end_date
    )
    resources_utils.schedule_resources_termination(
        expired_resources,
        termination_comment=f"Resource expired on {today}",
    )


@shared_task(name=task_name("tasks.notify_about_resource_termination"))
def notify_about_resource_termination(resource_uuid, user_uuid, is_staff_action=None):
    resource = resources_models.Resource.objects.get(uuid=resource_uuid)
    user = User.objects.get(uuid=user_uuid)
    # Admins and managers, one account per address.
    recipients = core_utils.one_per_address(
        [
            *resource.project.get_mailable_users(ProjectRole.ADMIN),
            *resource.project.get_mailable_users(ProjectRole.MANAGER),
        ]
    )
    # The terminating user is copied blind, as an address: not recorded.
    bcc = []
    if user.email and user.notifications_enabled:
        bcc.append(user.email)
    resource_url = core_utils.format_homeport_link(
        "project-resource-details/{resource_uuid}/",
        project_uuid=resource.project.uuid.hex,
        resource_uuid=resource.uuid.hex,
    )
    context = {"resource": resource, "user": user, "resource_url": resource_url}

    if is_staff_action:
        core_utils.broadcast_mail(
            "marketplace",
            "marketplace_resource_termination_scheduled_staff",
            context,
            recipients,
            bcc=bcc,
            scope=resource,
        )
    else:
        core_utils.broadcast_mail(
            "marketplace",
            "marketplace_resource_termination_scheduled",
            context,
            recipients,
            bcc=bcc,
            scope=resource,
        )


@shared_task(name=task_name("notification_about_project_ending"))
def notification_about_project_ending():
    """Send notifications about projects ending in 1 day and 7 days."""
    date_1 = timezone.localdate() + datetime.timedelta(days=1)
    resources_utils.notification_about_project_ending(date_1)

    date_7 = timezone.localdate() + datetime.timedelta(days=7)
    resources_utils.notification_about_project_ending(date_7)


# Days before the end the email uses when neither the offering's
# resource_expiration_reminders nor RESOURCE_ENDING_EMAIL_REMINDERS names any.
# The grace-disabled project-end rule below keeps its own 7 and 1 days.
FALLBACK_RESOURCE_ENDING_REMINDERS = (7, 1)


def _days_before_the_end(days) -> tuple[int, ...]:
    """Only days before the end, so a zero or negative entry never mails on or
    after it."""
    return tuple(n for n in days if n > 0)


def _default_resource_ending_reminder_days() -> tuple[int, ...]:
    """The deployment's schedule for offerings without their own, read through
    the same rules as an offering's, since a value stored by a deployment file
    or override_settings has not been validated."""
    days = _days_before_the_end(
        core_validators.parse_expiration_reminders(
            list(ResourceNotificationSettings.load().resource_ending_email_reminders)
        )
    )
    return days or FALLBACK_RESOURCE_ENDING_REMINDERS


def _resource_ending_reminder_days(plugin_options, default) -> tuple[int, ...]:
    """The offering's reminder days for the email, or ``default`` when it names
    none."""
    days = _days_before_the_end(
        catalog_utils.get_offering_expiration_reminders(plugin_options)
    )
    return days or default


@shared_task(name=task_name("notification_about_resource_ending"))
def notification_about_resource_ending():
    """Send notifications about resources ending, on the days the offering's
    resource_expiration_reminders names, else RESOURCE_ENDING_EMAIL_REMINDERS
    (7 and 1 by default).

    "Ending" is the resource's effective end date — the earliest of its own end
    date and the project-driven termination date. Resources whose offering
    disables the grace period terminate on the raw project end date (earlier than
    the project's effective end date that notification_about_project_ending
    announces), so they are pulled in by their project's raw end date even without
    an own end date — but only when the project has an actual grace window,
    otherwise raw == effective and the project-ending notice already covers them.

    An offering ``grace_period_days`` above 0 moves the termination date past
    both raw end dates, so its resources are found by the raw dates shifted back
    by that length, and the reminder counts down to the date they terminate.
    """
    today = timezone.localdate()
    date_1 = today + datetime.timedelta(days=1)
    date_7 = today + datetime.timedelta(days=7)
    # Read on every run, so a change to the setting applies on the next one.
    default_days = _default_resource_ending_reminder_days()

    def dates(days, shift=0):
        return [today + datetime.timedelta(days=n - shift) for n in days]

    # A resource's own end date follows its offering's reminder schedule, so a
    # resource is a candidate only on the days its own offering names.
    schedules = collections.defaultdict(list)
    for offering_id, plugin_options in catalog_models.Offering.objects.filter(
        plugin_options__has_key="resource_expiration_reminders"
    ).values_list("id", "plugin_options"):
        days = _resource_ending_reminder_days(plugin_options, default_days)
        if days != default_days:
            schedules[days].append(offering_id)
    custom_offering_ids = [i for ids in schedules.values() for i in ids]
    own_end_query = Q(end_date__in=dates(default_days)) & ~Q(
        offering_id__in=custom_offering_ids
    )
    for days, offering_ids in schedules.items():
        own_end_query |= Q(offering_id__in=offering_ids, end_date__in=dates(days))

    graced_query = Q(pk__in=[])
    graced_offering_ids = []
    for offering in catalog_models.Offering.objects.filter(
        plugin_options__has_key="grace_period_days"
    ).only("id", "plugin_options"):
        grace_days = offering.configured_grace_period_days()
        if not grace_days:
            continue
        graced_offering_ids.append(offering.id)
        own_days = _resource_ending_reminder_days(offering.plugin_options, default_days)
        graced_query |= Q(
            offering_id=offering.id, end_date__in=dates(own_days, grace_days)
        ) | Q(
            offering_id=offering.id,
            offering__parent=None,
            project__end_date__in=dates((1, 7), grace_days),
        )

    raw_date_query = (
        own_end_query
        | Q(
            project__end_date__in=(date_1, date_7),
            offering__parent=None,
            offering__plugin_options__disable_grace_period=True,
        )
        | Q(
            project__end_date__in=(date_1, date_7),
            offering__parent=None,
            offering__plugin_options__grace_period_days=0,
        )
    ) & ~Q(offering_id__in=graced_offering_ids)

    candidate_resources = (
        resources_models.Resource.objects.filter(raw_date_query | graced_query)
        .exclude(state__in=(ResourceStates.TERMINATED, ResourceStates.TERMINATING))
        .select_related("project", "project__customer", "offering")
    )

    for resource in candidate_resources:
        effective_end_date = resource.effective_end_date
        own_dates = dates(
            _resource_ending_reminder_days(
                resource.offering.plugin_options, default_days
            )
        )
        if resource.offering_id in graced_offering_ids:
            own_ending = (
                resource.resource_effective_end() == effective_end_date
                and effective_end_date in own_dates
            )
            # The project-ending notice already announces this date when the
            # offering length equals the project's.
            project_ending = (
                resource.offering.parent_id is None
                and resource.project_effective_end() == effective_end_date
                and effective_end_date in (date_1, date_7)
                and resource.project_grace_days()
                != resource.project.get_grace_period_days()
            )
        else:
            own_ending = (
                resource.end_date in own_dates and effective_end_date in own_dates
            )
            # Resources pulled in only by their project's raw end date are
            # grace-disabled; skip them when the project has no grace window,
            # since then raw == the project's effective end date and the
            # project-ending notice already covers them on the same day.
            project_ending = (
                resource.offering.parent_id is None
                and resource.offering.configured_grace_period_days() == 0
                and resource.project.end_date in (date_1, date_7)
                and effective_end_date in (date_1, date_7)
                and resource.project.get_grace_period_days() > 0
            )
        if not (own_ending or project_ending):
            continue

        users = (
            resource.project.get_users()
            .exclude(email="")
            .exclude(notifications_enabled=False)
        )

        resource_url = core_utils.format_homeport_link(
            "resource-details/{resource_uuid}/",
            resource_uuid=resource.uuid.hex,
        )

        for user in users:
            context = {
                "resource_url": resource_url,
                "resource": resource,
                "user": user,
                "delta": (effective_end_date - today).days,
            }
            core_utils.broadcast_mail(
                "marketplace",
                "notification_about_resource_ending",
                context,
                [user],
                scope=resource,
            )


@shared_task(name=task_name("mark_resources_as_erred_after_timeout"))
def mark_resources_as_erred_after_timeout():
    """Mark stale orders and their resources as erred if they have been executing for more than 2 hours."""
    now = timezone.now()
    two_hours_ago = now - datetime.timedelta(hours=2)
    stale_orders = orders_models.Order.objects.filter(
        offering__type__in=plugins.manager.list_interruptible_offerings(),
        state=OrderStates.EXECUTING,
        modified__lt=two_hours_ago,
    )

    for order in stale_orders:
        failed = orders_services.fail_order(
            order_or_resource=order,
            error_message="Execution has timed out.",
            mark_completed=True,
            skip_if_finished=True,
        )
        if failed is None:
            # Settled by its backend since the query ran: its resource is not
            # stale either.
            continue
        resource = order.resource
        resource.backend_metadata.update({"state": "Erred"})
        resource.save(update_fields=["backend_metadata"])
        scope = cast(structure_models.BaseResource, resource.scope)
        if scope:
            scope.set_erred()
            scope.save(update_fields=["state"])


@shared_task(name=task_name("update_resource_scope_availability"))
def update_resource_scope_availability(offering_uuid, can_be_managed):
    with transaction.atomic():
        for resource in resources_models.Resource.objects.filter(
            offering__uuid=offering_uuid
        ):
            if not resource.scope:
                continue

            if not hasattr(resource.scope, "can_be_managed"):
                continue

            resource.scope.can_be_managed = can_be_managed
            resource.scope.save(update_fields=["can_be_managed"])

    logger.info(
        f"Updated availability for scope objects of offering {offering_uuid} "
        f"(can_be_managed={can_be_managed})."
    )


@shared_task(name=task_name("send_resource_limit_change_request_notification"))
def send_resource_limit_change_request_notification(request_uuid):
    """Notify organization owners when a resource limit change request is created."""
    try:
        request = resources_models.ResourceLimitChangeRequest.objects.get(
            uuid=request_uuid
        )
    except resources_models.ResourceLimitChangeRequest.DoesNotExist:
        logger.warning(
            "Resource limit change request %s not found, skipping notification",
            request_uuid,
        )
        return

    owners = list(
        request.resource.project.customer.get_mailable_owners().order_by("email", "id")
    )
    if not owners:
        logger.info(
            "No owner emails for customer %s, skipping resource limit change request notification",
            request.resource.project.customer.uuid,
        )
        return

    resource_url = core_utils.format_homeport_link(
        "resource-details/{resource_uuid}/?tab=limit-change-requests",
        resource_uuid=request.resource.uuid.hex,
    )
    context = {
        "resource_limit_change_request": request,
        "resource_url": resource_url,
    }
    core_utils.broadcast_mail(
        "marketplace",
        "notification_resource_limit_change_request_created",
        context,
        owners,
        scope=request.resource,
    )


@shared_task(name=task_name("send_resource_limit_change_request_approved_notification"))
def send_resource_limit_change_request_approved_notification(request_uuid):
    """Notify the requester when their resource limit change request is approved."""
    try:
        request = resources_models.ResourceLimitChangeRequest.objects.get(
            uuid=request_uuid
        )
    except resources_models.ResourceLimitChangeRequest.DoesNotExist:
        logger.warning(
            "Resource limit change request %s not found, skipping approved notification",
            request_uuid,
        )
        return

    if not request.created_by or not request.created_by.email:
        return

    if not request.created_by.notifications_enabled:
        return

    resource_url = core_utils.format_homeport_link(
        "resource-details/{resource_uuid}/",
        resource_uuid=request.resource.uuid.hex,
    )
    context = {
        "resource_limit_change_request": request,
        "resource_url": resource_url,
    }
    core_utils.broadcast_mail(
        "marketplace",
        "notification_resource_limit_change_request_approved",
        context,
        [request.created_by],
        scope=request.resource,
    )


@shared_task(name=task_name("send_resource_limit_change_request_rejected_notification"))
def send_resource_limit_change_request_rejected_notification(request_uuid):
    """Notify the requester when their resource limit change request is rejected."""
    try:
        request = resources_models.ResourceLimitChangeRequest.objects.get(
            uuid=request_uuid
        )
    except resources_models.ResourceLimitChangeRequest.DoesNotExist:
        logger.warning(
            "Resource limit change request %s not found, skipping rejected notification",
            request_uuid,
        )
        return

    if not request.created_by or not request.created_by.email:
        return

    if not request.created_by.notifications_enabled:
        return

    resource_url = core_utils.format_homeport_link(
        "resource-details/{resource_uuid}/",
        resource_uuid=request.resource.uuid.hex,
    )
    context = {
        "resource_limit_change_request": request,
        "resource_url": resource_url,
    }
    core_utils.broadcast_mail(
        "marketplace",
        "notification_resource_limit_change_request_rejected",
        context,
        [request.created_by],
        scope=request.resource,
    )


def _get_resource_end_date_change_request_context(request):
    resource_url = core_utils.format_homeport_link(
        "resource-details/{resource_uuid}/?tab=end-date-change-requests",
        resource_uuid=request.resource.uuid.hex,
    )
    return {
        "resource_end_date_change_request": request,
        "resource_url": resource_url,
    }


@shared_task(name=task_name("send_resource_end_date_change_request_notification"))
def send_resource_end_date_change_request_notification(request_uuid):
    """Ask whoever may decide a resource end date change request to review it."""
    try:
        request = resources_models.ResourceEndDateChangeRequest.objects.get(
            uuid=request_uuid
        )
    except resources_models.ResourceEndDateChangeRequest.DoesNotExist:
        logger.warning(
            "Resource end date change request %s not found, skipping notification",
            request_uuid,
        )
        return

    if request.state != ReviewStates.PENDING:
        # Decided or withdrawn before the task ran: nothing left to review.
        return

    approvers = orders_utils.get_resource_end_date_approvers(request.resource)
    if not approvers:
        logger.info(
            "No approvers for resource %s, skipping resource end date change request notification",
            request.resource.uuid,
        )
        return

    core_utils.broadcast_mail(
        "marketplace",
        "notification_resource_end_date_change_request_created",
        _get_resource_end_date_change_request_context(request),
        approvers,
        scope=request.resource,
    )


def _notify_resource_end_date_change_request_requester(request_uuid, event):
    try:
        request = resources_models.ResourceEndDateChangeRequest.objects.get(
            uuid=request_uuid
        )
    except resources_models.ResourceEndDateChangeRequest.DoesNotExist:
        logger.warning(
            "Resource end date change request %s not found, skipping %s notification",
            request_uuid,
            event,
        )
        return

    requester = request.created_by
    if not requester or not requester.email or not requester.notifications_enabled:
        return

    core_utils.broadcast_mail(
        "marketplace",
        f"notification_resource_end_date_change_request_{event}",
        _get_resource_end_date_change_request_context(request),
        [requester],
        scope=request.resource,
    )


@shared_task(
    name=task_name("send_resource_end_date_change_request_approved_notification")
)
def send_resource_end_date_change_request_approved_notification(request_uuid):
    """Tell the requester their resource end date change request was approved."""
    _notify_resource_end_date_change_request_requester(request_uuid, "approved")


@shared_task(
    name=task_name("send_resource_end_date_change_request_rejected_notification")
)
def send_resource_end_date_change_request_rejected_notification(request_uuid):
    """Tell the requester their resource end date change request was rejected."""
    _notify_resource_end_date_change_request_requester(request_uuid, "rejected")
