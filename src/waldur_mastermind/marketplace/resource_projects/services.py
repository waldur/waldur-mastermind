"""Resource project commands.

Transactional functions that own soft/hard deletion, recovery (with optional
team restoration or invitation re-sending), backend identifier updates, and
FSM state transitions on ``ResourceProject``.
"""

from __future__ import annotations

import datetime
import logging
from dataclasses import dataclass
from typing import Any, cast

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.utils import timezone
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions

from waldur_core.core.models import User
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import add_user
from waldur_core.users import log as user_log
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import Invitation
from waldur_core.users.utils import get_invitation_duplicates
from waldur_mastermind.marketplace import dependents
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resource_projects import log, models

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class RecoveryResult:
    """Outcome of recovering a soft-deleted ``ResourceProject``."""

    resource_project: models.ResourceProject
    restored_users_count: int
    sent_invitations_count: int


def _lock_resource_project(
    resource_project: models.ResourceProject,
) -> models.ResourceProject:
    return (
        models.ResourceProject.objects.select_for_update(of=("self",))
        .select_related("resource")
        .get(pk=resource_project.pk)
    )


def _lock_active_resource_project(
    resource_project: models.ResourceProject,
) -> models.ResourceProject:
    locked = _lock_resource_project(resource_project)
    if locked.is_removed:
        raise rf_exceptions.ValidationError(
            "Cannot modify a soft-deleted resource project."
        )
    return locked


def update_resource_project(
    *, resource_project: models.ResourceProject, changes: dict[str, Any]
) -> models.ResourceProject:
    """Save only the given fields: the site agent may have reported a state or
    a backend identifier since ``resource_project`` was read."""
    with transaction.atomic():
        locked = _lock_active_resource_project(resource_project)
        for field, value in changes.items():
            setattr(locked, field, value)
        locked.save(update_fields=[*changes, "modified"])
    return locked


def delete_resource_project(
    *,
    resource_project: models.ResourceProject,
    actor: User | None = None,
    force: bool = False,
) -> None:
    """Soft-delete or hard-delete a ``ResourceProject`` under a row lock."""
    with transaction.atomic():
        locked = _lock_resource_project(resource_project)
        if force:
            log.log_resource_project_removed(locked)
            locked.delete(soft=False)
        elif not locked.is_removed:
            locked.delete(soft=True, terminated_by=actor)
            log.log_resource_project_removed(locked)


def _check_recoverable(
    rp: models.ResourceProject,
    *,
    restore_team_members: bool,
    send_invitations: bool,
) -> None:
    if not rp.is_removed:
        raise rf_exceptions.ValidationError(
            "Resource project is not soft-deleted; nothing to recover."
        )
    if rp.resource.state in (
        ResourceStates.TERMINATING,
        ResourceStates.TERMINATED,
    ):
        raise rf_exceptions.ValidationError(
            "Cannot recover: the parent resource is being or has been terminated."
        )
    if (restore_team_members or send_invitations) and not rp.termination_metadata:
        raise rf_exceptions.ValidationError(
            "This resource project was soft-deleted before metadata was "
            "captured. Only bare recovery is available; team-member "
            "restoration and invitations require a soft-delete performed "
            "after the recovery feature shipped."
        )


def _restore_previous_team_members(
    rp: models.ResourceProject,
    rp_ct: ContentType,
    user_roles_data: list[dict[str, Any]],
    actor: User,
) -> list[UserRole]:
    restored: list[UserRole] = []
    for role_data in user_roles_data:
        if role_data.get("is_restored"):
            continue
        user = User.objects.filter(username=role_data["user_username"]).first()
        if not user or not user.is_active:
            continue
        role = Role.objects.filter(
            name=role_data["role_name"], content_type=rp_ct
        ).first()
        if role is None:
            continue
        expiration_time = (
            datetime.datetime.fromisoformat(role_data["original_expiration_time"])
            if role_data.get("original_expiration_time")
            else None
        )
        if expiration_time and expiration_time < timezone.now():
            continue
        if UserRole.objects.filter(
            user=user,
            role=role,
            content_type=rp_ct,
            object_id=rp.pk,
            is_active=True,
        ).exists():
            continue
        user_role = add_user(
            scope=rp,
            user=user,
            role=role,
            created_by=actor,
            expiration_time=expiration_time,
        )
        restored.append(user_role)
        role_data["is_restored"] = True
        role_data["restored_at"] = timezone.now().isoformat()
        role_data["restored_by"] = actor.username
    return restored


def _send_invitations_to_previous_members(
    rp: models.ResourceProject,
    rp_ct: ContentType,
    user_roles_data: list[dict[str, Any]],
    actor: User,
) -> list[Invitation]:
    sent: list[Invitation] = []
    for role_data in user_roles_data:
        if role_data.get("invitation_sent"):
            continue
        role = Role.objects.filter(
            name=role_data["role_name"], content_type=rp_ct
        ).first()
        if role is None:
            continue
        email = role_data.get("user_email")
        if not email:
            continue
        duplicates = get_invitation_duplicates(rp, [{"email": email, "role": role}])
        if duplicates:
            existing_uuid = duplicates[0]["existing_invitation_uuid"]
            role_data["invitation_sent"] = True
            role_data["invitation_sent_at"] = timezone.now().isoformat()
            role_data["invitation_sent_by"] = actor.username
            role_data["existing_invitation_uuid"] = str(existing_uuid)
            existing = Invitation.objects.filter(uuid=existing_uuid).first()
            if existing is not None:
                sent.append(existing)
            continue
        invitation = Invitation.objects.create(
            email=email,
            role=role,
            scope=rp,
            customer=rp.customer,
            created_by=actor,
            state=InvitationState.PENDING,
        )
        user_log.log_invitation_created(invitation, actor)
        sent.append(invitation)
        role_data["invitation_sent"] = True
        role_data["invitation_sent_at"] = timezone.now().isoformat()
        role_data["invitation_sent_by"] = actor.username
        role_data["invitation_uuid"] = str(invitation.uuid)
    return sent


def recover_resource_project(
    *,
    resource_project: models.ResourceProject,
    actor: User,
    restore_team_members: bool = False,
    send_invitations_to_previous_members: bool = False,
) -> RecoveryResult:
    """Recover a soft-deleted ``ResourceProject`` under a row lock."""
    rp_ct = ContentType.objects.get_for_model(models.ResourceProject)
    restored_user_roles: list[UserRole] = []
    sent_invitations: list[Invitation] = []

    with transaction.atomic():
        rp = _lock_resource_project(resource_project)
        _check_recoverable(
            rp,
            restore_team_members=restore_team_members,
            send_invitations=send_invitations_to_previous_members,
        )
        try:
            # Savepoint so catching IntegrityError does not abort an outer
            # transaction if a caller catches ValidationError.
            with transaction.atomic():
                rp.is_removed = False
                rp.removed_date = None
                rp.removed_by = None
                rp.save(update_fields=["is_removed", "removed_date", "removed_by"])
        except IntegrityError:
            raise rf_exceptions.ValidationError(
                "Cannot recover: another resource project with the same "
                "name already exists on this resource."
            )

        user_roles_data: list[dict[str, Any]] = (rp.termination_metadata or {}).get(
            "user_roles", []
        )
        if restore_team_members:
            restored_user_roles = _restore_previous_team_members(
                rp, rp_ct, user_roles_data, actor
            )
        elif send_invitations_to_previous_members:
            sent_invitations = _send_invitations_to_previous_members(
                rp, rp_ct, user_roles_data, actor
            )

        if restore_team_members or send_invitations_to_previous_members:
            rp.save(update_fields=["termination_metadata"])

    logger.info(
        "%s recovered resource project %s (restored=%d, invited=%d)",
        actor.full_name,
        rp.uuid,
        len(restored_user_roles),
        len(sent_invitations),
    )
    log.log_resource_project_recovered(rp)

    return RecoveryResult(
        resource_project=rp,
        restored_users_count=len(restored_user_roles),
        sent_invitations_count=len(sent_invitations),
    )


def set_resource_project_backend_id(
    *,
    resource_project: models.ResourceProject,
    backend_id: str,
) -> models.ResourceProject:
    """Update ``backend_id`` on an active ``ResourceProject`` under a row lock."""
    with transaction.atomic():
        locked = _lock_active_resource_project(resource_project)
        locked.backend_id = backend_id
        locked.save(update_fields=["backend_id"])
    return locked


def mark_resource_project_ok(
    *,
    resource_project: models.ResourceProject,
) -> models.ResourceProject:
    """Transition an active ``ResourceProject`` to OK and clear any prior error message."""
    with transaction.atomic():
        locked = _lock_active_resource_project(resource_project)
        try:
            locked.set_state_ok()
        except TransitionNotAllowed as exc:
            state_display = cast(Any, locked).get_state_display()
            raise rf_exceptions.ValidationError(
                f"Cannot transition resource project from {state_display} to OK."
            ) from exc
        # Clear any prior error_message so a stale failure doesn't linger after recovery.
        locked.error_message = ""
        locked.save(update_fields=["state", "error_message"])
    return locked


def mark_resource_project_erred(
    *,
    resource_project: models.ResourceProject,
    error_message: str = "",
) -> models.ResourceProject:
    """Transition an active ``ResourceProject`` to Erred with an optional error message."""
    with transaction.atomic():
        locked = _lock_active_resource_project(resource_project)
        locked.error_message = error_message
        try:
            locked.set_state_erred()
        except TransitionNotAllowed as exc:
            state_display = cast(Any, locked).get_state_display()
            raise rf_exceptions.ValidationError(
                f"Cannot transition resource project from {state_display} to Erred."
            ) from exc
        locked.save(update_fields=["state", "error_message"])
    return locked


def rename_component_type(offering, old_type: str, new_type: str) -> None:
    """Carry a component type rename into the limits and usages of the resource
    projects on ``offering``. Registered with
    ``dependents.register_component_renamer``, so it runs in the transaction
    that renames the component."""
    projects = models.ResourceProject.objects.filter(resource__offering=offering)
    for field in ("limits", "current_usages"):
        dependents.rename_component_key(projects, field, old_type, new_type)
