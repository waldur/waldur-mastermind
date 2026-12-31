from collections import defaultdict
from datetime import timedelta
from types import SimpleNamespace

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.management.base import BaseCommand
from rest_framework.exceptions import APIException

from waldur_core.core.models import User
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.utils import RoleChange, validate_role_change
from waldur_core.structure.permissions import _get_customer
from waldur_core.users.models import GroupInvitation
from waldur_core.users.utils import (
    can_create_projects_by_invitation,
    can_manage_invitation_with,
)

# Between saving an edit and logging it.
LOGGED_WITHIN = timedelta(seconds=10)


class Edits:
    """Who edited which invitation, as far as the audit log tells.

    An older event names the scope the invitation had before the edit, and not
    the invitation. Its time still gives away the last edit of an invitation;
    all of them are kept in ``unnamed`` to be looked at one by one.
    """

    def __init__(self):
        self.by_invitation = defaultdict(set)
        self.unnamed = []
        events = Event.objects.filter(
            event_type=EventType.USER_GROUP_INVITATION_UPDATED
        ).order_by("created")
        for created, context in events.values_list("created", "context").iterator():
            if not context.get("user_uuid"):
                continue
            if context.get("invitation_uuid"):
                self.by_invitation[context["invitation_uuid"]].add(context["user_uuid"])
            else:
                self.unnamed.append((created, context))

    def editors_of(self, invitation) -> set[str]:
        scope = invitation.scope.uuid.hex
        return self.by_invitation[invitation.uuid.hex] | {
            context["user_uuid"]
            for created, context in self.unnamed
            if context.get("scope_uuid") == scope
            or abs(created - invitation.modified) < LOGGED_WITHIN
        }

    def unnamed_by_non_staff(self):
        """Staff may offer anything."""
        staff = {
            uuid.hex
            for uuid in User.all_objects.filter(is_staff=True).values_list(
                "uuid", flat=True
            )
        }
        return [edit for edit in self.unnamed if edit[1]["user_uuid"] not in staff]


def _what_is_wrong(invitation) -> str | None:
    """What nobody could offer today, whoever they are."""
    if not invitation.auto_create_project:
        return None
    if _get_customer(invitation.scope) != invitation.customer:
        return "its project has moved to another organization"
    if not (invitation.project_role or invitation.role).name.startswith("PROJECT."):
        return "it creates projects with a role that does not fit them"
    return None


def _what_is_not_theirs(invitation, user) -> str | None:
    """What ``user`` could not offer today."""
    if not user.is_active:
        return "is deactivated"
    # Judged by the user's roles, whatever token they may have used.
    request = SimpleNamespace(user=user, auth=None)
    if invitation.is_public and not user.is_staff:
        return "may not make it public"
    if not can_manage_invitation_with(request, invitation.scope):
        return "may not invite to the scope"
    if invitation.auto_create_project:
        if not can_create_projects_by_invitation(request, invitation.customer):
            return "may not have projects created"
        return None
    try:
        validate_role_change(invitation.scope, invitation.role, user, RoleChange.GRANT)
    except (APIException, DjangoValidationError):
        return "may not grant the role"
    return None


class Command(BaseCommand):
    help = (
        "List active group invitations that their author, or someone who edited "
        "them, could not create today. Changes nothing."
    )

    def handle(self, *args, **options):
        count = 0
        edits = Edits()
        invitations = GroupInvitation.objects.filter(is_active=True).select_related(
            "created_by", "customer", "role", "project_role"
        )
        for invitation in invitations.order_by("created"):
            # Nobody can accept an invitation to what is gone.
            if invitation.scope is None:
                continue
            reasons = self._reasons(invitation, edits)
            if not reasons:
                continue
            count += 1
            role = invitation.role
            if invitation.auto_create_project and invitation.project_role:
                role = invitation.project_role
            self.stdout.write(
                "\t".join(
                    [
                        invitation.uuid.hex,
                        str(invitation.scope),
                        role.name,
                        "automatic approval" if invitation.auto_approve else "-",
                        "; ".join(reasons),
                    ]
                )
            )
        self.stdout.write(f"{count} invitation(s) to review.")
        self._list_unnamed(edits.unnamed_by_non_staff())

    def _list_unnamed(self, unnamed):
        if not unnamed:
            return
        self.stdout.write(
            f"{len(unnamed)} older edit(s) of an invitation the log does not name. "
            "The scope is the one before the edit; check what else the user could "
            "have changed:"
        )
        for created, context in unnamed:
            self.stdout.write(
                "\t".join(
                    [
                        created.isoformat(timespec="seconds"),
                        str(context.get("user_username") or context["user_uuid"]),
                        str(context.get("scope_name") or "-"),
                    ]
                )
            )

    def _reasons(self, invitation, edits):
        wrong = _what_is_wrong(invitation)
        reasons = [wrong] if wrong else []
        author = invitation.created_by
        if author is None:
            reasons.append("its author is unknown")
        else:
            reason = _what_is_not_theirs(invitation, author)
            if reason:
                reasons.append(f"author {author.username} {reason}")
        uuids = edits.editors_of(invitation)
        for editor in User.all_objects.filter(uuid__in=uuids).order_by("username"):
            if editor == author:
                continue
            reason = _what_is_not_theirs(invitation, editor)
            if reason:
                reasons.append(f"editor {editor.username} {reason}")
        return reasons
