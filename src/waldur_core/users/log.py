from typing import cast

from waldur_core.core.models import User, UuidMixin
from waldur_core.logging import event_logger
from waldur_core.logging import utils as logging_utils
from waldur_core.logging.enums import EventType
from waldur_core.users import models


def get_invitation_scopes(invitation: models.Invitation):
    """The feeds an invitation's events are filed on: its scope's, and its
    organization's unless the scope guards its event feed, as for role
    events (``permissions.handlers.log``)."""
    scope = invitation.scope
    scopes = [scope]
    customer = invitation.customer
    if (
        customer
        and customer != scope
        and not logging_utils.has_scope_event_guard(scope)
    ):
        scopes.append(customer)
    return scopes


def get_invitation_event_context(
    invitation: models.Invitation, user: User | None = None
) -> dict:
    scope = cast(UuidMixin, invitation.scope)
    context = {
        "invitation_uuid": invitation.uuid.hex,
        "invitation_email": invitation.email,
        "role_name": invitation.role.name if invitation.role else "",
        "scope": scope,
        "scope_type": scope._meta.model_name,
        "scope_uuid": scope.uuid.hex,
        "scope_name": getattr(scope, "name", str(scope)),
        "customer": invitation.customer,
    }
    if user:
        context["user"] = user
        context["user_username"] = user.username
    else:
        context["user_username"] = "System"
    return context


def log_invitation_event(
    invitation: models.Invitation,
    event_type: EventType,
    message: str,
    user: User | None = None,
    **extra_context,
):
    event_context = get_invitation_event_context(invitation, user)
    event_context.update(extra_context)
    event_logger.emit(
        message,
        event_type=event_type,
        event_context=event_context,
        scopes=get_invitation_scopes(invitation),
    )


def log_invitation_created(invitation: models.Invitation, user: User | None):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_CREATED,
        "Invitation to {invitation_email} for {scope_name} with role {role_name} "
        "has been created by {user_username}.",
        user,
        invitation_state=invitation.state,
    )


def log_invitation_resent(
    invitation: models.Invitation, user: User, rescheduled: bool = False
):
    """``rescheduled``: the project has not started, so no email went out and
    the invitation waits for the start date instead."""
    if rescheduled:
        message = (
            "Invitation to {invitation_email} for {scope_name} has been "
            "rescheduled by {user_username}; it will be sent when the project "
            "starts."
        )
    else:
        message = (
            "Invitation to {invitation_email} for {scope_name} has been resent "
            "by {user_username}."
        )
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_RESENT,
        message,
        user,
        rescheduled=rescheduled,
    )


def log_invitation_approved(invitation: models.Invitation, user: User):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_APPROVED,
        "Invitation to {invitation_email} for {scope_name} has been approved "
        "by {user_username}.",
        user,
    )


def log_invitation_rejected(invitation: models.Invitation, user: User):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_REJECTED,
        "Invitation to {invitation_email} for {scope_name} has been rejected "
        "by {user_username}.",
        user,
    )


def log_invitation_canceled(invitation: models.Invitation, user: User):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_CANCELED,
        "Invitation to {invitation_email} for {scope_name} has been canceled "
        "by {user_username}.",
        user,
    )


def log_invitation_accepted(
    invitation: models.Invitation, user: User, acting_user: User | None = None
):
    if acting_user:
        log_invitation_event(
            invitation,
            EventType.USER_INVITATION_ACCEPTED,
            "Invitation to {invitation_email} for {scope_name} has been accepted "
            "for {affected_user_username} by {user_username}.",
            acting_user,
            affected_user=user,
        )
    else:
        log_invitation_event(
            invitation,
            EventType.USER_INVITATION_ACCEPTED,
            "Invitation to {invitation_email} for {scope_name} has been accepted "
            "by {user_username}.",
            user,
            affected_user=user,
        )


def log_invitation_updated(
    invitation: models.Invitation,
    user: User,
    changes_summary: str,
    **extra_context,
):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_UPDATED,
        "Invitation to {invitation_email} for {scope_name} has been updated by "
        "{user_username}. Changes: {changes_summary}",
        user,
        changes_summary=changes_summary,
        **extra_context,
    )


def log_invitation_deleted(invitation: models.Invitation, user: User, **extra_context):
    log_invitation_event(
        invitation,
        EventType.USER_INVITATION_DELETED,
        "Invitation to {invitation_email} for {scope_name} has been deleted by "
        "{user_username}.",
        user,
        **extra_context,
    )


def log_cookie_consent_updated(consent: models.CookieConsent):
    decision = "accepted" if consent.analytics else "refused"
    event_logger.emit(
        "Analytics cookies have been %s by {affected_user_username}." % decision,
        event_type=EventType.COOKIE_CONSENT_UPDATED,
        event_context={
            "affected_user": consent.user,
            "analytics": consent.analytics,
            "version": consent.version,
        },
        scopes=[consent.user],
    )
