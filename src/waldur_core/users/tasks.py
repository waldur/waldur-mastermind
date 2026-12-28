import logging
import re
import traceback
from datetime import timedelta
from smtplib import SMTPException
from typing import TYPE_CHECKING, cast
from urllib.parse import urlparse

from celery import shared_task
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from waldur_core.core import models as core_models
from waldur_core.core.settings_groups import SiteSettings
from waldur_core.core.utils import (
    broadcast_mail,
    format_homeport_link,
    is_robot_user,
    one_per_address,
    pwgen,
)
from waldur_core.structure import models as structure_models
from waldur_core.users import models, utils
from waldur_core.users.enums import InvitationState
from waldur_core.users.settings_groups import UserAccountSettings
from waldur_core.users.utils import generate_safe_username

if TYPE_CHECKING:
    from waldur_core.core.models import UuidMixin

logger = logging.getLogger(__name__)


def is_invitation_scope_unavailable(invitation: models.Invitation) -> bool:
    """Return True when invitation scope is missing or project is soft-deleted."""
    scope = invitation.scope
    if scope is None:
        return True
    return bool(getattr(scope, "is_removed", False))


@shared_task(name="waldur_core.users.cancel_expired_invitations")
def cancel_expired_invitations(invitations=None):
    """
    Invitation lifetime must be specified in Waldur Core settings with parameter
    "INVITATION_LIFETIME". If invitation creation time is less than expiration time, the invitation will set as expired.
    """
    now = timezone.now()
    if not invitations:
        invitations = models.Invitation.objects.filter(
            state__in=[InvitationState.PENDING, InvitationState.PENDING_PROJECT]
        )
    elif hasattr(invitations, "filter"):
        invitations = invitations.filter(
            state__in=[InvitationState.PENDING, InvitationState.PENDING_PROJECT]
        )
    else:
        invitations = [
            invitation
            for invitation in invitations
            if invitation.state
            in [InvitationState.PENDING, InvitationState.PENDING_PROJECT]
        ]

    expired_invitations = [
        invitation
        for invitation in invitations
        if invitation.get_expiration_time() <= now
    ]
    if not expired_invitations:
        return

    models.Invitation.objects.filter(
        uuid__in=[invitation.uuid for invitation in expired_invitations]
    ).update(state=InvitationState.EXPIRED)

    for invitation in expired_invitations:
        # Skip invitations where scope was deleted or soft-deleted
        if is_invitation_scope_unavailable(invitation):
            logger.warning(
                "Skipping expired invitation notification for %s: "
                "scope was deleted or terminated",
                invitation.uuid,
            )
            continue

        # Nobody to notify.
        if invitation.created_by is None:
            continue

        # Robot-created invitations would notify SITE_EMAIL,
        # producing a helpdesk ticket per expired invitation
        if is_robot_user(invitation.created_by):
            logger.info(
                "Skipping expired invitation notification for %s: "
                "created by robot account %s",
                invitation.uuid,
                invitation.created_by.username,
            )
            continue

        context = utils.get_invitation_context(invitation, invitation.created_by.email)

        logger.info(
            "About to send a notification about expired invitation to {email}. Invitation recipient was {user}".format(
                email=invitation.created_by.email, user=invitation.email, **context
            )
        )

        broadcast_mail(
            "users",
            "invitation_expired",
            context,
            [invitation.created_by],
            scope=invitation.scope,
        )


@shared_task(name="waldur_core.users.send_invitation_created")
def send_invitation_created(invitation_uuid, sender):
    """
    Invitation notification is sent to the user so that he can accept it and receive permissions.
    """
    invitation = models.Invitation.objects.get(uuid=invitation_uuid)

    if invitation.execution_state != models.Invitation.ExecutionState.PROCESSING:
        invitation.begin_processing()

    invitation.error_message = ""
    invitation.error_traceback = ""
    invitation.save(
        update_fields=["execution_state", "error_message", "error_traceback"]
    )

    # Check if scope still exists or has been soft-deleted (terminated)
    if is_invitation_scope_unavailable(invitation):
        error_msg = (
            f"Cannot send invitation {invitation_uuid}: "
            "the related scope has been deleted or terminated"
        )
        logger.error(error_msg)
        invitation.error_message = error_msg
        invitation.set_erred()
        invitation.save(update_fields=["error_message", "execution_state"])
        return

    context = utils.get_invitation_context(invitation, sender)
    context["link"] = utils.get_invitation_link(invitation_uuid)
    context["scope_link"] = utils.get_scope_link(
        context["type"], cast("UuidMixin", invitation.scope).uuid.hex
    )
    site_link = format_homeport_link()
    context["site_host"] = urlparse(site_link).hostname

    # Webhooks only support project invitations. For other scope types (customer,
    # organization, call), fall back to email.
    is_project_invitation = isinstance(invitation.scope, structure_models.Project)
    use_webhook = (
        settings.WALDUR_CORE["INVITATION_USE_WEBHOOKS"] and is_project_invitation
    )

    if use_webhook:
        webhook_url = settings.WALDUR_CORE["INVITATION_WEBHOOK_URL"]

        if webhook_url == "":
            logger.error("Webhook URL for invitations is blank, skipping processing")
            return

        logger.info(
            "About to send invitation to {url} for {email} to join {name} {type} as {role}".format(
                url=webhook_url, email=invitation.email, **context
            )
        )
        try:
            utils.post_invitation_to_url(webhook_url, context)

            invitation.set_ok()
            invitation.save(update_fields=["execution_state"])
        except Exception as exc:
            logger.error(exc)
            invitation.error_message = str(exc)
            invitation.error_traceback = traceback.format_exc()
            invitation.set_erred()
            invitation.save(
                update_fields=["error_message", "execution_state", "error_traceback"]
            )

    else:
        logger.info(
            "About to send invitation to {email} to join {name} {type} as {role}".format(
                email=invitation.email, **context
            )
        )
        try:
            broadcast_mail(
                "users",
                utils.get_invitation_event_type(invitation),
                context,
                [invitation.email],
            )

            invitation.set_ok()
            invitation.save(update_fields=["execution_state"])
        except SMTPException as e:
            invitation.error_message = str(e)
            invitation.set_erred()
            invitation.save(update_fields=["error_message", "execution_state"])
            raise


@shared_task(name="waldur_core.users.send_invitation_requested")
def send_invitation_requested(invitation_uuid, sender):
    """
    Invitation request is sent to staff users so that they can approve or reject invitation.
    """
    invitation = models.Invitation.objects.get(uuid=invitation_uuid)

    # Check if scope still exists or has been soft-deleted (terminated)
    if is_invitation_scope_unavailable(invitation):
        logger.error(
            "Cannot send invitation request %s: "
            "the related scope has been deleted or terminated",
            invitation_uuid,
        )
        return

    base_context = utils.get_invitation_context(invitation, sender)

    staff_users = (
        core_models.User.objects.filter(is_staff=True, is_active=True)
        .exclude(email="")
        .exclude(notifications_enabled=False)
    )
    for user in staff_users:
        token = utils.get_invitation_token(invitation, user)
        approve_link = format_homeport_link("invitation_approve/{token}/", token=token)
        reject_link = format_homeport_link("invitation_reject/{token}/", token=token)
        context = dict(
            approve_link=approve_link, reject_link=reject_link, **base_context
        )
        broadcast_mail(
            "users",
            "invitation_requested",
            context,
            [user],
            scope=invitation.scope,
        )


@shared_task(name="waldur_core.users.send_invitation_rejected")
def send_invitation_rejected(invitation_uuid, sender):
    """
    Invitation notification is sent to the user which has created invitation.
    """
    invitation = models.Invitation.objects.get(uuid=invitation_uuid)

    # Check if scope still exists or has been soft-deleted (terminated)
    if is_invitation_scope_unavailable(invitation):
        logger.error(
            "Cannot send invitation rejection %s: "
            "the related scope has been deleted or terminated",
            invitation_uuid,
        )
        return

    # Nobody to notify.
    if invitation.created_by is None:
        return

    context = utils.get_invitation_context(invitation, sender)
    broadcast_mail(
        "users",
        "invitation_rejected",
        context,
        [invitation.created_by],
        scope=invitation.scope,
    )


@shared_task(name="waldur_core.users.send_reminder_for_pending_invitations")
def send_reminder_for_pending_invitations():
    """Send one reminder email per pending invitation shortly before it expires.

    The reminder is due INVITATION_REMINDER_HOURS_BEFORE_EXPIRATION hours before
    expiration. The task runs hourly, so it goes out within an hour of that.
    """
    lead_time = timedelta(
        hours=UserAccountSettings.load().invitation_reminder_hours_before_expiration
    )
    lifetime = settings.WALDUR_CORE["INVITATION_LIFETIME"]
    # When the lead time is not shorter than the lifetime, the invitation
    # email itself goes out within the reminder window.
    if lead_time <= timedelta(0) or lead_time >= lifetime:
        return

    now = timezone.now()
    # Resending an expired invitation resets its creation time, which makes
    # a reminder sent for the earlier round no longer count.
    # The expiration base is never earlier than the creation time, so an
    # invitation created later than this cannot be due yet.
    pending_invitations = models.Invitation.objects.filter(
        Q(reminder_sent_at__isnull=True) | Q(reminder_sent_at__lt=F("created")),
        state=InvitationState.PENDING,
        created__lte=now - lifetime + lead_time,
    )

    for invitation in pending_invitations:
        expiration_time = invitation.get_expiration_time()
        reminder_date = expiration_time - lead_time
        if reminder_date > now or expiration_time <= now:
            continue
        # Skip invitations where scope was deleted or soft-deleted
        if is_invitation_scope_unavailable(invitation):
            logger.warning(
                "Skipping pending invitation reminder for %s: "
                "scope was deleted or terminated",
                invitation.uuid,
            )
            continue

        # Without an inviter, name the deployment so the template does not
        # render "None has invited you".
        sender = (
            invitation.created_by
            and (
                invitation.created_by.full_name
                or invitation.created_by.email
                or invitation.created_by.username
            )
        ) or SiteSettings.load().site_name
        context = utils.get_invitation_context(invitation, sender)
        context["link"] = utils.get_invitation_link(invitation.uuid)
        context["scope_link"] = utils.get_scope_link(
            context["type"], cast("UuidMixin", invitation.scope).uuid.hex
        )
        site_link = format_homeport_link()
        context["site_host"] = urlparse(site_link).hostname
        context["reminder"] = True

        logger.info(
            "About to send a reminder about pending invitation to {email} to join {name} {type} as {role}".format(
                email=invitation.email, **context
            )
        )

        broadcast_mail(
            "users",
            utils.get_invitation_event_type(invitation),
            context,
            [
                invitation.email,
            ],
        )
        invitation.reminder_sent_at = now
        invitation.save(update_fields=["reminder_sent_at"])


def is_permanent_webhook_error(error_message: str | None) -> bool:
    """
    Check if the error message indicates a permanent failure that shouldn't be retried.

    HTTP 4xx errors (client errors) are typically permanent failures:
    - 400 Bad Request: The request is invalid
    - 401/403 Unauthorized/Forbidden: Authentication/authorization issues
    - 404 Not Found: Resource doesn't exist
    - 409 Conflict: Conflict with current state (e.g., user disabled)
    - 410 Gone: Resource no longer available

    HTTP 5xx errors (server errors) are typically temporary and can be retried.
    """
    if not error_message:
        return False

    # Match patterns like "has failed: 4XX" where XX is any two digits
    pattern = r"has failed: 4\d{2}"
    return bool(re.search(pattern, error_message))


@shared_task(name="waldur_core.users.resend_stuck_invitations")
def resend_stuck_invitations():
    """
    Reconcile stuck invitations that were never sent due to errors or broker/worker downtime.
    """
    expiration_date = timezone.now() - settings.WALDUR_CORE["INVITATION_LIFETIME"]

    stuck_invitations = models.Invitation.objects.filter(
        state=InvitationState.PENDING,
        created__gte=expiration_date,
        execution_state__in=[
            models.Invitation.ExecutionState.SCHEDULED,
            models.Invitation.ExecutionState.ERRED,
        ],
    )

    for invitation in stuck_invitations:
        # Skip invitations where scope was deleted or soft-deleted
        if is_invitation_scope_unavailable(invitation):
            logger.warning(
                "Skipping stuck invitation %s: scope was deleted or terminated",
                invitation.uuid,
            )
            continue

        # Skip invitations with permanent errors (4xx HTTP status codes)
        if is_permanent_webhook_error(invitation.error_message):
            logger.debug(
                "Skipping invitation %s due to permanent error: %s",
                invitation.uuid.hex,
                invitation.error_message,
            )
            continue

        sender = invitation.created_by and (
            invitation.created_by.full_name or invitation.created_by.username
        )
        process_invitation.delay(invitation.uuid.hex, sender)


@shared_task(name="waldur_core.users.get_or_create_user")
def get_or_create_user(invitation_uuid, sender):
    invitation = models.Invitation.objects.get(uuid=invitation_uuid)

    # Check if scope still exists or has been soft-deleted (terminated)
    if is_invitation_scope_unavailable(invitation):
        error_msg = (
            f"Cannot process invitation {invitation_uuid}: "
            "the related scope has been deleted or terminated"
        )
        logger.error(error_msg)
        invitation.error_message = error_msg
        invitation.set_erred()
        invitation.save(update_fields=["error_message", "execution_state"])
        return

    user, created = utils.get_or_create_user(invitation)
    username = generate_safe_username(user.username)
    password = pwgen()
    try:
        profile, created = utils.get_or_create_profile(user, username, password)
    except utils.get_profile_provider_errors() as e:
        logger.exception(
            "Unable to create FreeIPA profile for user with ID: %s", user.id
        )
        invitation.error_message = str(e)
        invitation.save(update_fields=["error_message"])
        raise
    if created:
        sender = invitation.created_by and (
            invitation.created_by.full_name or invitation.created_by.username
        )
        context = utils.get_invitation_context(invitation, sender)
        context["username"] = username
        context["password"] = password
        context["link"] = utils.get_invitation_link(invitation_uuid)
        broadcast_mail("users", "invitation_approved", context, [invitation.email])
    else:
        send_invitation_created(invitation_uuid, sender)


@shared_task(name="waldur_core.users.process_invitation")
def process_invitation(invitation_uuid, sender):
    """Send an invitation the recipient can accept.

    PENDING_PROJECT means the project start date has not arrived. Accept
    rejects that state, so the link must not go out yet.
    process_pending_project_invitations moves the row to PENDING and calls
    this task again. Callers that send immediately have already set PENDING.
    """
    invitation = models.Invitation.objects.get(uuid=invitation_uuid)
    if invitation.state != InvitationState.PENDING:
        logger.info(
            "Skipping invitation %s: only pending invitations are sent (state=%s).",
            invitation_uuid,
            invitation.state,
        )
        return

    if settings.WALDUR_CORE["INVITATION_CREATE_MISSING_USER"]:
        get_or_create_user(invitation_uuid, sender)
    else:
        send_invitation_created(invitation_uuid, sender)


@shared_task(
    name="waldur_core.users.send_mail_notification_about_permission_request_has_been_submitted"
)
def send_mail_notification_about_permission_request_has_been_submitted(
    permission_request_id,
):
    permission_request = models.PermissionRequest.objects.get(id=permission_request_id)
    customer_uuid = permission_request.invitation.customer.uuid.hex
    requests_link = format_homeport_link(
        "organizations/{customer_uuid}/group-invitations/",
        customer_uuid=customer_uuid,
    )
    users = utils.get_users_for_notification_about_request_has_been_submitted(
        permission_request
    )
    customer = permission_request.invitation.customer
    # The approvers as users, then the customer's configured addresses.
    recipients = [u for u in users if u.email]
    recipients += utils.get_customer_notification_emails(customer)
    # Fall back to staff when there are no approvers and no customer emails.
    if not any(recipients):
        recipients = [u for u in utils.get_staff_users_for_notification() if u.email]
    # Preserve order while dropping blanks and duplicates: an address that is
    # also an approver's is mailed to the approver alone.
    recipients = one_per_address(recipients)

    if recipients:
        broadcast_mail(
            "users",
            "permission_request_submitted",
            {"permission_request": permission_request, "requests_link": requests_link},
            recipients,
            scope=customer,
        )
    else:
        logger.warning(
            "No recipients found for permission request %s notification: "
            "customer %s (%s) has no owners with the create permission, no "
            "contact or notification emails, and no staff are available.",
            permission_request.uuid.hex,
            customer.name,
            customer.uuid.hex,
        )


@shared_task(
    name="waldur_core.users.send_mail_notification_about_permission_request_has_been_rejected"
)
def send_mail_notification_about_permission_request_has_been_rejected(
    permission_request_id,
):
    """Notify the requester that their permission request has been rejected."""
    permission_request = models.PermissionRequest.objects.get(id=permission_request_id)
    requester = permission_request.created_by

    if not requester.email:
        return

    broadcast_mail(
        "users",
        "permission_request_rejected",
        {"permission_request": permission_request},
        [requester],
        scope=permission_request.invitation.customer,
    )


@shared_task(name="waldur_core.users.process_pending_project_invitations")
def process_pending_project_invitations():
    """Send project invitations whose hold has ended.

    A future start date holds an invitation. It is sent once that date has
    arrived, or sooner when the organisation allows invitations before the
    project starts. ``project_invitation_is_held_for_start`` is the same rule
    for a single project.
    """
    project_content_type = ContentType.objects.get_for_model(structure_models.Project)
    # The same calendar day project_invitation_is_held_for_start uses.
    active_project_ids = structure_models.Project.objects.filter(
        Q(start_date__lte=timezone.localdate())
        | Q(customer__allow_project_invitations_before_start=True)
    ).values_list("id", flat=True)
    invitations = models.Invitation.objects.filter(
        state=InvitationState.PENDING_PROJECT,
        object_id__in=active_project_ids,
        content_type=project_content_type,
    ).select_related("created_by")
    queue_pending_project_invitations(invitations)


def queue_pending_project_invitations(invitations):
    """Move held invitations to pending and send them after commit.

    The state change is conditional. A second release of the same row, from
    a double-clicked resend or the daily task racing the organisation
    setting, finds it is no longer held and does not send again.
    """
    for invitation in invitations:
        updated = models.Invitation.objects.filter(
            pk=invitation.pk,
            state=InvitationState.PENDING_PROJECT,
        ).update(state=InvitationState.PENDING, modified=timezone.now())
        if not updated:
            continue
        invitation.state = InvitationState.PENDING
        sender = invitation.created_by and (
            invitation.created_by.full_name or invitation.created_by.username
        )
        # Bind the values now. The lambda runs after the loop when this task
        # is inside a transaction, and would otherwise mail the last
        # invitation once per row.
        transaction.on_commit(
            lambda invitation_uuid=invitation.uuid.hex, sender=sender: (
                process_invitation.delay(invitation_uuid, sender)
            )
        )
