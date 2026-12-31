from dataclasses import asdict
from typing import TYPE_CHECKING, Any, NamedTuple, cast
from uuid import UUID

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import permissions as rf_permissions
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from waldur_core.core import access, features
from waldur_core.core import permissions as core_permissions
from waldur_core.core import serializers as core_serializers
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import User
from waldur_core.core.permissions import ActionsPermission, has_staff_access
from waldur_core.core.utils import request_object
from waldur_core.core.views import (
    ActionsViewSet,
    ReadOnlyActionsViewSet,
)
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import TYPE_KEY_BY_CT
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.settings_groups import RoleSettings
from waldur_core.permissions.utils import (
    RoleChange,
    has_user,
    validate_role_change,
    validate_user_restrictions,
)
from waldur_core.structure import filters as structure_filters
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure.models import Customer, Project
from waldur_core.users import feature_rules, filters, log, models, serializers, tasks
from waldur_core.users import permissions as users_permissions
from waldur_core.users.enums import InvitationState
from waldur_core.users.settings_groups import UserAccountSettings
from waldur_core.users.utils import (
    CREATES_PROJECTS_BY_INVITATION,
    MANAGES_INVITATION_SCOPE,
    SIGNED_APPROVAL_LINK,
    can_create_projects_by_invitation,
    can_manage_invitation_with,
    get_invitation_duplicates,
    get_invitation_existing_roles,
    invitation_authority,
    oversees_invitation_scope,
    parse_invitation_token,
    project_invitation_is_held_for_start,
)

if TYPE_CHECKING:
    from collections.abc import Mapping


class AcceptRequest(NamedTuple):
    """Whom an invitation is accepted for, read from the accept request body.

    ``user`` is None for an ordinary acceptance by the caller.
    """

    user: User | None
    allow_email_mismatch: bool


# States of an invitation that was never sent to its address: a request
# awaiting staff approval, or one staff refused. The invitee does not know of
# it (``filters.InvitationFilterBackend`` does not list it to them), so its
# events are not addressed to them either.
UNSENT_INVITATION_STATES = (InvitationState.REQUESTED, InvitationState.REJECTED)


def _invitee_context(invitation, email):
    """The one address an invitation event names, for the invitee to find it
    by (``logging.utils.invitation_events_addressed_to``); nothing for an
    invitation never sent to that address."""
    if invitation.state in UNSENT_INVITATION_STATES:
        return {}
    return {"invitee_email": email}


@extend_schema_view(
    list=extend_schema(
        summary="List user invitations",
        description="Retrieve a list of user invitations visible to the current user.",
    ),
    retrieve=extend_schema(
        summary="Retrieve user invitation",
        description="Retrieve details of a specific user invitation.",
    ),
    create=extend_schema(
        summary="Create user invitation",
        description="Create a new user invitation to grant a role in a specific scope (e.g., organization or project).",
    ),
    update=extend_schema(
        summary="Update user invitation",
        description="Update an existing user invitation. Only pending invitations can be edited. Allows changing email and role within the same scope.",
    ),
    partial_update=extend_schema(
        summary="Partially update user invitation",
        description="Partially update an existing user invitation. Only pending invitations can be edited. Allows changing email and role within the same scope.",
    ),
    destroy=extend_schema(
        summary="Delete user invitation",
        description="Delete a user invitation. Only users with invitation management permissions can delete invitations.",
    ),
)
class InvitationViewSet(viewsets.ModelViewSet):
    queryset = models.Invitation.objects.all().order_by("-created")
    serializer_class = serializers.InvitationSerializer
    filter_backends = (
        DjangoFilterBackend,
        filters.InvitationScopeFilterBackend,
        filters.InvitationFilterBackend,
    )
    filterset_class = filters.InvitationFilter
    lookup_field = "uuid"
    permission_classes = (rf_permissions.IsAuthenticated, ActionsPermission)

    update_permissions = partial_update_permissions = destroy_permissions = [
        users_permissions.can_manage_invitation
    ]
    send_permissions = cancel_permissions = [users_permissions.can_manage_invitation]
    delete_permissions = [structure_permissions.is_staff]

    # Checked in the action, against what the request names.
    access_declarations = {
        "create": [MANAGES_INVITATION_SCOPE],
        "check_duplicates": [MANAGES_INVITATION_SCOPE],
        "approve": [SIGNED_APPROVAL_LINK],
        "reject": [SIGNED_APPROVAL_LINK],
        "accept": [
            access.custom(
                "Any signed-in user who has a pending invitation's UUID, which "
                "the invitation email carries, and whose civil number matches "
                "the invitation's if it names one; a deployment may also require "
                "their email to match. The scope's membership restrictions "
                "apply. Staff may accept one for a named user whose email "
                "matches."
            )
        ],
        "check": [access.public()],
        "details": [
            access.custom(
                "Any signed-in user, for an invitation to a scope they hold a "
                "role in, or a pending, expired or canceled one whose UUID they "
                "have and whose civil number, if it names one, is theirs; a "
                "deployment may also require their email to match. Staff and "
                "support for any."
            )
        ],
    }

    def get_serializer_class(self):
        if self.action in ["update", "partial_update"]:
            return serializers.InvitationUpdateSerializer
        return super().get_serializer_class()

    def perform_update(self, serializer):
        invitation = self.get_object()

        # Store original values for logging
        original_values = {
            "email": invitation.email,
            "role": invitation.role,
        }

        # An edit offers the invitation anew, on the authority of whoever
        # makes it: one a call manager sent is not redirected by the applicant.
        edited = any(
            getattr(invitation, field) != value
            for field, value in serializer.validated_data.items()
        )
        serializer.save(
            **(invitation_authority(self.request, invitation) if edited else {})
        )

        # Log the changes
        self._log_invitation_changes(
            invitation, original_values, serializer.validated_data
        )

    def perform_destroy(self, instance):
        with transaction.atomic():
            self._check_withdrawal(instance)
            log.log_invitation_deleted(
                instance,
                cast("User", self.request.user),
                **_invitee_context(instance, instance.email),
            )
            super().perform_destroy(instance)

    def _check_withdrawal(self, invitation):
        """Refuse to withdraw an invitation resting on the authority of
        someone who oversees its scope to whoever could not make that change
        themselves, as for editing it. Those who oversee the scope always may,
        and any other invitation is not checked.

        Call it in the transaction that withdraws the invitation: the guards
        lock what they decide on.
        """
        if (
            not invitation.inviter_oversees_scope
            or has_staff_access(self.request)
            or oversees_invitation_scope(self.request, invitation.scope)
        ):
            return
        validate_role_change(
            invitation.scope,
            invitation.role,
            self.request.user,
            RoleChange.GRANT,
            email=invitation.email,
        )

    def _log_invitation_changes(self, invitation, original_values, new_values):
        """Log invitation changes for audit purposes"""
        changes = []
        for field, new_value in new_values.items():
            old_value = original_values.get(field)
            if old_value != new_value:
                if field == "role":
                    old_str = old_value.name if old_value else None
                    new_str = new_value.name if new_value else None
                    changes.append(f"{field}: {old_str} → {new_str}")
                else:
                    changes.append(f"{field}: {old_value} → {new_value}")

        # The event names the invitation by the address it had.
        old_email = original_values["email"]
        new_email = new_values.get("email", old_email)
        # An event that moves the invitation to another address names both
        # addresses, so it is for neither invitee: each would read the
        # other's. Only an event naming one address carries invitee_email,
        # by which the invitee finds it
        # (logging.utils.invitation_events_addressed_to).
        moved = (new_email or "").lower() != (old_email or "").lower()

        if changes:
            log.log_invitation_updated(
                invitation,
                cast("User", self.request.user),
                ", ".join(changes),
                invitation_email=old_email,
                **({} if moved else _invitee_context(invitation, old_email)),
            )

    def perform_create(self, serializer):
        scope = serializer.validated_data["scope"]
        if not can_manage_invitation_with(self.request, scope):
            # Raise NotFound instead of PermissionDenied to hide invitation existence
            raise NotFound()

        user = cast("User", self.request.user)
        invitation: models.Invitation = serializer.save()
        project = invitation.scope if isinstance(invitation.scope, Project) else None
        if project is not None and project_invitation_is_held_for_start(project):
            invitation.state = InvitationState.PENDING_PROJECT
            invitation.save()
            log.log_invitation_created(invitation, user)
            return

        sender = user.full_name or user.username
        if settings.WALDUR_CORE["ONLY_STAFF_CAN_INVITE_USERS"] and not has_staff_access(
            self.request
        ):
            invitation.state = InvitationState.REQUESTED
            invitation.save()
            log.log_invitation_created(invitation, user)
            transaction.on_commit(
                lambda: tasks.send_invitation_requested.delay(
                    invitation.uuid.hex, sender
                )
            )
        else:
            log.log_invitation_created(invitation, user)
            transaction.on_commit(
                lambda: tasks.process_invitation.delay(invitation.uuid.hex, sender)
            )

    @extend_schema(
        summary="Check for duplicate invitations",
        description=(
            "Returns pending invitations that already exist for the same email and role "
            "within the given scope, along with the active roles those emails already "
            "hold in it."
        ),
        request=serializers.InvitationDuplicateCheckSerializer,
        responses=serializers.InvitationDuplicateCheckResponseSerializer,
    )
    @action(detail=False, methods=["post"], url_path="check-duplicates")
    def check_duplicates(self, request):
        serializer = serializers.InvitationDuplicateCheckSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)

        scope = serializer.validated_data["scope"]
        if not can_manage_invitation_with(request, scope):
            # Raise NotFound instead of PermissionDenied to hide invitation existence
            raise NotFound()

        invitations = serializer.validated_data["invitations"]
        if not invitations:
            return Response({"duplicates": [], "existing_roles": []})

        duplicates = get_invitation_duplicates(scope, invitations)
        existing_roles = get_invitation_existing_roles(scope, invitations)

        response_serializer = serializers.InvitationDuplicateCheckResponseSerializer(
            {"duplicates": duplicates, "existing_roles": existing_roles}
        )
        return Response(response_serializer.data)

    @extend_schema(
        summary="Approve a requested invitation",
        description="""
        For user's convenience invitation approval is performed without authentication.
        User UUID and invitation UUID is encoded into cryptographically signed token.
        """,
        request=serializers.TokenSerializer,
        responses=None,
    )
    @action(detail=False, methods=["post"], permission_classes=[])
    def approve(self, request):
        serializer = serializers.TokenSerializer(data=request_object(request))
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]

        user, invitation = parse_invitation_token(token)
        invitation.approve(user)
        log.log_invitation_approved(invitation, user)

        sender = ""
        if invitation.created_by:
            sender = invitation.created_by.full_name or invitation.created_by.username
        transaction.on_commit(
            lambda: tasks.process_invitation.delay(invitation.uuid.hex, sender)
        )

        return Response(
            {"detail": _("Invitation has been approved.")}, status=status.HTTP_200_OK
        )

    @extend_schema(
        summary="Reject a requested invitation",
        description="""
        For user's convenience invitation reject action is performed without authentication.
        User UUID and invitation UUID is encoded into cryptographically signed token.
        """,
        request=serializers.TokenSerializer,
        responses=None,
    )
    @action(detail=False, methods=["post"], permission_classes=[])
    def reject(self, request):
        serializer = serializers.TokenSerializer(data=request_object(request))
        serializer.is_valid(raise_exception=True)
        token = serializer.validated_data["token"]
        user, invitation = parse_invitation_token(token)
        invitation.reject()
        log.log_invitation_rejected(invitation, user)

        sender = ""
        if invitation.created_by:
            sender = invitation.created_by.full_name or invitation.created_by.username
        transaction.on_commit(
            lambda: tasks.send_invitation_rejected.delay(invitation.uuid.hex, sender)
        )

        return Response(
            {"detail": _("Invitation has been rejected.")}, status=status.HTTP_200_OK
        )

    @extend_schema(
        summary="Resend an invitation",
        description="Resends an email for a pending, expired, or canceled invitation. A pending invitation is emailed again and stays pending. An expired or canceled invitation is revived: its creation time is refreshed, and if the project is still waiting for its start date the invitation is held and no email is sent. An invitation already held for a future project start is sent when the organization allows acceptance before the start date, or once that date has arrived.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def send(self, request, uuid=None):
        invitation: models.Invitation = self.get_object()
        project = invitation.scope if isinstance(invitation.scope, Project) else None
        # A held invitation was never sent. Releasing it goes through the
        # same queue as the scheduled task, which creates a missing user
        # when that setting is on. The event log already has the creation.
        if invitation.state == InvitationState.PENDING_PROJECT and project is not None:
            if project_invitation_is_held_for_start(project):
                raise ValidationError(
                    _("This invitation is held until the project start date.")
                )
            tasks.queue_pending_project_invitations([invitation])
            return Response(
                {"detail": _("Invitation sending has been successfully scheduled.")},
                status=status.HTTP_200_OK,
            )

        if invitation.state not in (
            InvitationState.PENDING,
            InvitationState.EXPIRED,
            InvitationState.CANCELED,
        ):
            raise ValidationError(
                _("Only pending, expired and canceled invitations can be resent.")
            )

        reset_created = False
        if invitation.state in [
            InvitationState.EXPIRED,
            InvitationState.CANCELED,
        ]:
            # Offers the role anew, on the authority of whoever does it.
            validate_role_change(
                invitation.scope,
                invitation.role,
                request.user,
                RoleChange.GRANT,
                email=invitation.email,
            )
            self._rest_on_caller(invitation)
            invitation.state = InvitationState.PENDING
            invitation.created = timezone.now()
            reset_created = True
        elif not invitation.inviter_oversees_scope and oversees_invitation_scope(
            request, invitation.scope
        ):
            # Resent by someone who oversees the scope, it is theirs from now
            # on. Resent by anyone else it keeps its standing: the mail is
            # only repeated.
            validate_role_change(
                invitation.scope,
                invitation.role,
                request.user,
                RoleChange.GRANT,
                email=invitation.email,
            )
            self._rest_on_caller(invitation)

        # A pending invitation was already sent, so resend repeats the mail
        # and leaves it acceptable. Holding it here would take the link back
        # after early acceptance is turned off, or after the start date moves
        # later. Reviving an expired or canceled invitation is a new send, so
        # a project that is still waiting holds that one.
        if (
            reset_created
            and project is not None
            and project_invitation_is_held_for_start(project)
        ):
            invitation.state = InvitationState.PENDING_PROJECT
            invitation.created = timezone.now()
            invitation.save(update_fields=["state", "created"])
            log.log_invitation_resent(invitation, request.user, rescheduled=True)
            return Response(
                {"detail": _("Invitation sending has been successfully scheduled.")},
                status=status.HTTP_200_OK,
            )

        if reset_created:
            invitation.save(update_fields=["state", "created"])

        log.log_invitation_resent(invitation, request.user)
        sender = request.user.full_name or request.user.username
        tasks.send_invitation_created.delay(invitation.uuid.hex, sender)
        return Response(
            {"detail": _("Invitation sending has been successfully scheduled.")},
            status=status.HTTP_200_OK,
        )

    def _rest_on_caller(self, invitation):
        fields = invitation_authority(self.request, invitation)
        for field, value in fields.items():
            setattr(invitation, field, value)
        invitation.save(update_fields=list(fields))

    @extend_schema(
        summary="Cancel an invitation",
        description="Cancels a pending or planned (pending_project) invitation. "
        "Once a proposal is submitted, its applicant cannot cancel an invitation "
        "to its team that a call manager or staff sent.",
        request=None,
        responses={200: {"description": "Invitation has been successfully canceled."}},
    )
    @action(detail=True, methods=["post"])
    def cancel(self, request, uuid=None):
        invitation: models.Invitation = self.get_object()

        if invitation.state not in [
            InvitationState.PENDING,
            InvitationState.PENDING_PROJECT,
        ]:
            raise ValidationError(
                _("Only pending or planned invitations can be canceled.")
            )

        with transaction.atomic():
            self._check_withdrawal(invitation)
            invitation.cancel()
            log.log_invitation_canceled(invitation, request.user)
        return Response(
            {"detail": _("Invitation has been successfully canceled.")},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Delete an invitation (staff only)",
        description="Deletes an invitation. This action is restricted to staff users.",
        request=None,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def delete(self, request, uuid=None):
        invitation: models.Invitation = self.get_object()
        log.log_invitation_deleted(
            invitation, request.user, **_invitee_context(invitation, invitation.email)
        )
        invitation.delete()
        return Response(
            {"detail": _("Invitation has been successfully deleted.")},
            status=status.HTTP_200_OK,
        )

    @extend_schema(
        summary="Accept an invitation",
        description="Accepts an invitation for the currently authenticated user. "
        "This grants the user the specified role in the invitation's scope. "
        "Staff may pass `user` to accept it for that user instead, for example "
        "from a service account that registers users elsewhere; the user's "
        "email must match the invitation unless `allow_email_mismatch` is set, "
        "for a caller that has verified the person's identity itself.",
        request=serializers.UserInvitationAcceptSerializer,
        responses={200: None},
    )
    @action(
        detail=True, methods=["post"], filter_backends=[filters.PendingInvitationFilter]
    )
    def accept(self, request, uuid=None):
        target, allow_email_mismatch = self._parse_accept_request()
        if target is not None:
            # Read by PendingInvitationFilter, so that get_object() finds the
            # invitation for the user the role is going to.
            self.invitation_recipient = target
        invitation: models.Invitation = self.get_object()
        user = target or request.user

        audit_context = None
        if target is None:
            reason = acting_user = None
        else:
            reason = (
                f"Invitation accepted on behalf of the user by {request.user.username}"
            )
            acting_user = request.user

        with transaction.atomic():
            # A user accepting from the email while a service account accepts
            # for them must not both pass the checks below.
            invitation = models.Invitation.objects.select_for_update().get(
                pk=invitation.pk
            )
            if invitation.state != InvitationState.PENDING:
                raise ValidationError(_("Only pending invitations can be accepted."))

            if has_user(invitation.scope, user, invitation.role, match_clones=False):
                raise ValidationError(
                    _("User has already the same role in this scope.")
                )

            if invitation.email.casefold() != user.email.casefold():
                # The setting lets a person accept with another address of
                # their own. Accepting for someone else needs an explicit
                # opt-in on top, as a mismatch there would otherwise hide a
                # caller that named the wrong user. A deployment that turned
                # the strict check on allows no mismatch from anyone.
                if (
                    UserAccountSettings.load().enable_strict_check_accepting_invitation
                    or (target is not None and not allow_email_mismatch)
                ):
                    raise ValidationError(
                        _("User’s email and email of the invitation are not equal.")
                    )
                if target is not None and allow_email_mismatch:
                    reason = f"{reason} (email check bypassed)"
                    audit_context = {
                        "email_check_bypassed": True,
                        "invitation_uuid": invitation.uuid.hex,
                        "invitation_email": invitation.email,
                    }

            if RoleSettings.load().invitation_disable_multiple_roles:
                if UserRole.objects.filter(
                    user=user,
                    is_active=True,
                    content_type=invitation.content_type,
                    object_id=invitation.object_id,
                ).exists():
                    raise ValidationError(_("User already has role within this scope."))

            # Validate user against scope's email/affiliation restrictions
            validate_user_restrictions(invitation.scope, user)

            invitation.accept(
                user,
                reason=reason,
                acting_user=acting_user,
                audit_context=audit_context,
            )
            log.log_invitation_accepted(invitation, user, acting_user)

        return Response(
            {"detail": _("Invitation has been successfully accepted.")},
            status=status.HTTP_200_OK,
        )

    def _parse_accept_request(self) -> AcceptRequest:
        """Read whom to accept for and whether a different email is allowed.

        An absent, empty or null user, or the caller's own uuid, is an
        ordinary acceptance.
        """
        body = self.request.data
        data = cast("Mapping[str, Any]", body if hasattr(body, "get") else {})
        value = data.get("user")
        if value in (None, ""):
            for_caller = True
        else:
            try:
                for_caller = UUID(str(value)) == UUID(
                    str(cast("User", self.request.user).uuid)
                )
            except ValueError:
                for_caller = False

        if not for_caller:
            # Before validating the body, so that only staff learn whether the
            # uuid they sent belongs to a user.
            self._check_can_accept_for_others()

        serializer = serializers.UserInvitationAcceptSerializer(
            data={
                "user": None if for_caller else value,
                "allow_email_mismatch": data.get("allow_email_mismatch"),
            }
        )
        serializer.is_valid(raise_exception=True)
        allow_email_mismatch = bool(
            serializer.validated_data.get("allow_email_mismatch")
        )
        if for_caller and allow_email_mismatch:
            # Rejected rather than ignored, so that the caller does not take
            # an ordinary acceptance for one that bypasses the email check.
            raise ValidationError(
                {
                    "allow_email_mismatch": _(
                        "Only applies when accepting for another user."
                    )
                }
            )
        return AcceptRequest(
            serializer.validated_data.get("user"), allow_email_mismatch
        )

    def _check_can_accept_for_others(self):
        # Naming the user replaces impersonation for this call; combining the
        # two would leave it unclear whose acceptance it is.
        # An empty value is no impersonation, as in authentication.
        if self.request.META.get(
            settings.WALDUR_CORE["REQUEST_HEADER_IMPERSONATED_USER_UUID"]
        ):
            raise ValidationError(
                _("Do not combine user with an impersonation header.")
            )

        # IsStaff rather than a local is_staff test: it also rejects a
        # deactivated account and a personal access token without the
        # STAFF_ACCESS scope.
        if not core_permissions.IsStaff().has_permission(self.request, self):
            raise PermissionDenied(
                _("Only staff can accept an invitation for another user.")
            )

    @extend_schema(
        summary="Check invitation validity",
        description="Checks if an invitation is pending and returns its email and whether a civil number is required for acceptance. This endpoint is public and does not require authentication.",
        request=None,
        responses=serializers.InvitationCheckSerializer,
        parameters=[],
    )
    # Public, so it runs no ActionsPermission, which would read
    # APIView.check_permissions as the list of this action's checks.
    @action(detail=True, methods=["post"], filter_backends=[], permission_classes=[])
    def check(self, request, uuid=None):
        invitation: models.Invitation = self.get_object()

        if invitation.state != InvitationState.PENDING:
            return Response(status=status.HTTP_404_NOT_FOUND)
        elif invitation.civil_number:
            return Response(
                {"email": invitation.email, "civil_number_required": True},
                status=status.HTTP_200_OK,
            )
        else:
            return Response({"email": invitation.email}, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Get public invitation details",
        description="Retrieves public-facing details of an invitation. This is used to show information to a user before they accept it.",
        request=None,
        responses=serializers.VisibleInvitationDetailsSerializer,
    )
    @action(detail=True, filter_backends=[filters.VisibleInvitationFilter])
    def details(self, request, uuid=None):
        invitation: models.Invitation = self.get_object()
        serializer = serializers.VisibleInvitationDetailsSerializer(instance=invitation)
        return Response(serializer.data)


@extend_schema_view(
    list=extend_schema(
        summary="List group invitations",
        description="Retrieve a list of group invitations. Unauthenticated users can only see public invitations.",
    ),
    retrieve=extend_schema(
        summary="Retrieve group invitation",
        description="Retrieve details of a specific group invitation. Unauthenticated users can only see public invitations.",
    ),
    create=extend_schema(
        summary="Create group invitation",
        description="Create a new group invitation, which acts as a template for users to request permissions.",
    ),
    update=extend_schema(
        summary="Update a group invitation",
        description="Update an active group invitation. Only active invitations can be edited.",
    ),
    partial_update=extend_schema(
        summary="Partially update a group invitation",
        description="Partially update an active group invitation. Only active invitations can be edited.",
    ),
    destroy=extend_schema(
        summary="Delete a group invitation",
        description="Deletes an inactive group invitation. Only invitations that have been canceled (is_active=False) can be deleted.",
    ),
)
class GroupInvitationViewSet(ActionsViewSet):
    if TYPE_CHECKING:
        request: Request  # Anonymous callers may read.

    queryset = models.GroupInvitation.objects.all().order_by("-created")
    serializer_class = serializers.GroupInvitationSerializer
    filter_backends = (
        filters.InvitationScopeFilterBackend,
        filters.GroupInvitationFilterBackend,
        DjangoFilterBackend,
    )
    filterset_class = filters.GroupInvitationFilter
    lookup_field = "uuid"

    update_permissions = partial_update_permissions = destroy_permissions = [
        users_permissions.can_manage_invitation
    ]
    cancel_permissions = [users_permissions.can_manage_invitation]

    # Checked in the action, against what the request names.
    access_declarations = {
        "create": [MANAGES_INVITATION_SCOPE, CREATES_PROJECTS_BY_INVITATION],
        "update": [CREATES_PROJECTS_BY_INVITATION],
        "partial_update": [CREATES_PROJECTS_BY_INVITATION],
        "projects": [
            access.custom(
                "Any signed-in user who has the invitation's UUID, which its "
                "link shares."
            )
        ],
        "submit_request": [
            access.custom(
                "Any signed-in user who has an active invitation's UUID, matches "
                "its email and affiliation patterns, and meets the membership "
                "restrictions of its scope."
            )
        ],
    }

    def get_permissions(self):
        """Allow unauthenticated access for list and retrieve of public invitations."""
        if self.action in ("list", "retrieve"):
            return []
        return super().get_permissions()

    def get_serializer_class(self):
        if self.action in ["update", "partial_update"]:
            return serializers.GroupInvitationUpdateSerializer
        return super().get_serializer_class()

    def _check_may_offer(self, scope, role, auto_create_project):
        """Refuse an invitation offering what the caller may not hand out.

        Called with what the invitation is about to offer: the permission check
        on the route sees only what it offers now.
        """
        if not can_manage_invitation_with(self.request, scope):
            # Raise NotFound instead of PermissionDenied to hide invitation existence
            raise NotFound()
        if auto_create_project and not can_create_projects_by_invitation(
            self.request, structure_permissions._get_customer(scope)
        ):
            raise PermissionDenied(
                _("You do not have permission to create projects in this organization.")
            )
        if not auto_create_project:
            # The same guards as for granting the role directly. An invitation
            # approved automatically is granted by the requester, who holds no
            # role yet to compare with, so check whoever offers it. Projects it
            # creates are covered above, by a right on the organization.
            validate_role_change(
                scope, role, cast("User", self.request.user), RoleChange.GRANT
            )

    def _lock_invitation(self):
        """Have changes to an invitation take turns, within a transaction.

        What an edit offers is checked together with what the invitation offers
        already, which another change must not replace before it is saved.
        """
        return models.GroupInvitation.objects.select_for_update(
            no_key=True, of=("self",)
        ).get(pk=self.get_object().pk)

    @transaction.atomic
    def update(self, request, *args, **kwargs):
        self._lock_invitation()
        return super().update(request, *args, **kwargs)

    def perform_update(self, serializer):
        # The very object that is saved, not one read again.
        invitation = serializer.instance
        self._check_may_offer(
            serializer.validated_data.get("scope", invitation.scope),
            serializer.validated_data.get("role", invitation.role),
            serializer.validated_data.get(
                "auto_create_project", invitation.auto_create_project
            ),
        )
        serializer.save()

        event_logger.emit(
            "Group invitation for {scope_name} has been updated by {user_username}.",
            event_type=EventType.USER_GROUP_INVITATION_UPDATED,
            event_context={
                "scope_name": invitation.scope.name,
                "user_username": cast("User", self.request.user).username,
                "invitation": invitation,
                "invitation_uuid": invitation.uuid.hex,
                "user": self.request.user,
                "scope": invitation.scope,
            },
            scopes=[invitation.scope],
        )

    @extend_schema(
        summary="List projects for a customer-scoped group invitation",
        description="For a group invitation scoped to a customer, this endpoint lists all projects within that customer.",
        request=None,
        responses=structure_serializers.NestedProjectSerializer(
            many=True, read_only=True
        ),
        filters=False,
    )
    @action(detail=True, methods=["get"], filter_backends=[])
    def projects(self, request, uuid=None):
        invitation: models.GroupInvitation = self.get_object()

        if not isinstance(invitation.scope, Customer):
            return Response(status=status.HTTP_404_NOT_FOUND)

        projects = structure_serializers.NestedProjectSerializer(
            instance=Project.available_objects.filter(customer=invitation.customer),
            read_only=True,
            context={"request": request},
            many=True,
        )
        return Response(projects.data, status=status.HTTP_200_OK)

    @extend_schema(
        summary="Cancel a group invitation",
        description="Cancels an active group invitation, preventing new permission requests from being created.",
        request=None,
        responses={200: None},
        parameters=[],
    )
    @action(detail=True, methods=["post"], filter_backends=[])
    def cancel(self, request, uuid=None):
        with transaction.atomic():
            invitation = self._lock_invitation()
            if not invitation.is_active:
                raise ValidationError(_("Only pending invitation can be canceled."))
            invitation.cancel()
        return Response(
            {"detail": _("Invitation has been successfully canceled.")},
            status=status.HTTP_200_OK,
        )

    def destroy(self, request, uuid=None):
        invitation: models.GroupInvitation = self.get_object()

        if invitation.is_active:
            raise ValidationError(_("Only canceled invitation can be deleted."))

        invitation.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(
        summary="Submit a permission request",
        description="Creates a permission request based on a group invitation for the currently authenticated user. If the invitation has auto_approve enabled and the user matches the required patterns, the request is automatically approved.",
        request=serializers.SubmitRequestSerializer,
        responses={200: serializers.SubmitRequestResponseSerializer},
    )
    @action(detail=True, methods=["post"], filter_backends=[])
    # A request whose automatic approval fails is not kept: it would block
    # another attempt.
    @transaction.atomic
    def submit_request(self, request, uuid=None):
        invitation: models.GroupInvitation = self.get_object()
        user = request.user

        request_serializer = serializers.SubmitRequestSerializer(data=request.data)
        request_serializer.is_valid(raise_exception=True)

        if not invitation.is_active:
            raise ValidationError(_("Only pending invitation can be requested."))
        invitation.check_organization()

        # Check if user already has the requested role in the scope
        if has_user(invitation.scope, user, invitation.role, match_clones=False):
            raise ValidationError(_("User already has this role in the scope."))

        # Check if multiple roles are disabled for this scope
        if RoleSettings.load().invitation_disable_multiple_roles:
            if UserRole.objects.filter(
                user=user,
                is_active=True,
                content_type=invitation.content_type,
                object_id=invitation.object_id,
            ).exists():
                raise ValidationError(_("User already has role within this scope."))

        if not invitation.allow_multiple_requests:
            if models.PermissionRequest.objects.filter(
                invitation__content_type=invitation.content_type,
                invitation__object_id=invitation.object_id,
                created_by=user,
                state__in=[ReviewStates.PENDING, ReviewStates.APPROVED],
            ).exists():
                raise ValidationError(
                    _("Permission request already exists for this scope.")
                )

        allowed = invitation in models.GroupInvitation.get_objects_by_user_patterns(
            user, required=False
        )

        if not allowed:
            raise ValidationError(
                "You are not allowed to accept this invitation. "
                "Your email or organization must match the invitation restrictions."
            )

        # Validate user against scope's email/affiliation restrictions
        validate_user_restrictions(invitation.scope, user)

        # Only use custom project details if the invitation allows it
        project_name = ""
        project_description = ""
        if invitation.allow_custom_project_details:
            project_name = request_serializer.validated_data.get("project_name", "")
            project_description = request_serializer.validated_data.get(
                "project_description", ""
            )

        permission_request = models.PermissionRequest(
            invitation=invitation,
            created_by=request.user,
            project_name=project_name,
            project_description=project_description,
        )
        permission_request.validate_project_name()
        permission_request.save()

        permission_request.submit()

        # Auto-approve if invitation is configured for auto-approval
        auto_approved = False
        project_uuid = None
        project_created = None
        if invitation.auto_approve:
            result = permission_request.approve(request.user)
            auto_approved = True
            if result and result.get("project") is not None:
                project_uuid = result["project"].uuid.hex
                project_created = bool(result.get("project_created"))

        # Get scope details safely
        scope_name = ""
        scope_uuid = ""
        scope_type = None
        if invitation.scope:
            scope_name = getattr(invitation.scope, "name", str(invitation.scope))
            scope_uuid = str(invitation.scope.uuid)
        if invitation.content_type:
            scope_type = TYPE_KEY_BY_CT.get(
                (invitation.content_type.app_label, invitation.content_type.model)
            )

        # Use the serializer to validate and format the response
        response_serializer = serializers.SubmitRequestResponseSerializer(
            data={
                "uuid": permission_request.uuid.hex,
                "scope_name": scope_name,
                "scope_uuid": scope_uuid,
                "scope_type": scope_type,
                "auto_approved": auto_approved,
                "project_uuid": project_uuid,
                "project_created": project_created,
            }
        )
        response_serializer.is_valid(raise_exception=True)

        return Response(
            response_serializer.data,
            status=status.HTTP_200_OK,
        )

    def perform_create(self, serializer):
        self._check_may_offer(
            serializer.validated_data["scope"],
            serializer.validated_data["role"],
            serializer.validated_data.get("auto_create_project", False),
        )
        serializer.save()


@extend_schema_view(
    list=extend_schema(
        summary="List permission requests",
        description="Retrieve a list of permission requests visible to the user.",
    ),
    retrieve=extend_schema(
        summary="Retrieve permission request",
        description="Retrieve details of a specific permission request.",
    ),
    destroy=extend_schema(
        summary="Delete a permission request (staff only)",
        description="Deletes a permission request. This action is restricted to staff users.",
    ),
)
class PermissionRequestViewSet(ReadOnlyActionsViewSet):
    queryset = models.PermissionRequest.objects.all().order_by("-created")
    serializer_class = serializers.PermissionRequestSerializer
    filter_backends = (
        structure_filters.GenericRoleFilter,
        filters.PermissionRequestScopeFilterBackend,
        DjangoFilterBackend,
    )
    filterset_class = filters.PermissionRequestFilter
    lookup_field = "uuid"

    approve_permissions = reject_permissions = [
        users_permissions.can_review_permission_request
    ]
    cancel_request_permissions = [users_permissions.is_permission_request_author]
    destroy_permissions = [structure_permissions.is_staff]

    def perform_action(self, request, uuid, action_name):
        permission_request: models.PermissionRequest = self.get_object()

        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        comment = serializer.validated_data.get("comment")

        getattr(permission_request, action_name)(self.request.user, comment)
        return Response(status=status.HTTP_200_OK)

    @extend_schema(
        summary="Approve a permission request",
        description="Approves a pending permission request, granting the requesting user the permissions defined in the associated group invitation.",
        request=core_serializers.ReviewCommentSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def approve(self, request, uuid=None):
        return self.perform_action(request, uuid, "approve")

    @extend_schema(
        summary="Reject a permission request",
        description="Rejects a pending permission request.",
        request=core_serializers.ReviewCommentSerializer,
        responses={200: None},
    )
    @action(detail=True, methods=["post"])
    def reject(self, request, uuid=None):
        return self.perform_action(request, uuid, "reject")

    @extend_schema(
        summary="Cancel a permission request",
        description="Cancels a pending or draft permission request. This can be done by the user who created the request or by a staff member.",
        request=None,
        responses=serializers.CancelRequestResponseSerializer,
    )
    @action(detail=True, methods=["post"])
    def cancel_request(self, request, uuid=None):
        """Cancel permission request. Users can cancel their own requests, staff can cancel any request."""
        permission_request: models.PermissionRequest = self.get_object()

        # Check that the request is in a state that can be canceled
        if permission_request.state not in [ReviewStates.PENDING, ReviewStates.DRAFT]:
            raise ValidationError(_("Only pending or draft requests can be canceled."))

        permission_request.cancel()

        # Get scope details safely
        invitation = permission_request.invitation
        scope_name = ""
        scope_uuid = ""
        if invitation.scope:
            scope_name = getattr(invitation.scope, "name", str(invitation.scope))
            scope_uuid = str(invitation.scope.uuid)

        # Use the serializer to validate and format the response
        response_serializer = serializers.CancelRequestResponseSerializer(
            data={
                "uuid": permission_request.uuid.hex,
                "scope_name": scope_name,
                "scope_uuid": scope_uuid,
            }
        )
        response_serializer.is_valid(raise_exception=True)

        return Response(
            response_serializer.data,
            status=status.HTTP_200_OK,
        )

    disabled_actions = ["create", "update", "partial_update"]

    @extend_schema(
        summary="Delete a permission request (staff only)",
        description="Deletes a permission request. This action is restricted to staff users.",
        responses={204: None},
    )
    def destroy(self, request, uuid=None):
        permission_request = self.get_object()
        permission_request.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    approve_serializer_class = reject_serializer_class = (
        core_serializers.ReviewCommentSerializer
    )
    approve_validators = reject_validators = [
        core_validators.StateValidator(ReviewStates.PENDING, state_enum=ReviewStates)
    ]


def _rule_event_context(rule, actor):
    # The description is staff-written free text: it goes in as a context value,
    # not into the template, since emit() fills placeholders from the context.
    return {
        "feature_key": rule.feature_key,
        "rule_uuid": rule.uuid.hex,
        "rule_description": rule.description,
        "user": actor,
    }


@extend_schema(
    description="Rules that turn a user-scoped feature flag, or a micro-app, "
    "on for the users they match. Staff manage them; support may read them."
)
class FeatureRuleViewSet(ActionsViewSet):
    queryset = (
        models.FeatureRule.objects.all()
        .prefetch_related("users", "customers", "organization_groups")
        .select_related("created_by")
    )
    serializer_class = serializers.FeatureRuleSerializer
    filter_backends = [DjangoFilterBackend]
    filterset_class = filters.FeatureRuleFilter
    lookup_field = "uuid"
    safe_methods_permissions = [structure_permissions.is_staff_or_support]
    unsafe_methods_permissions = [structure_permissions.is_staff]

    def perform_create(self, serializer):
        rule = serializer.save()
        event_logger.emit(
            "Feature rule for {feature_key} has been created by {user_username}.",
            event_type=EventType.FEATURE_RULE_CREATED,
            event_context=_rule_event_context(rule, self.request.user),
        )

    def perform_update(self, serializer):
        rule = serializer.save()
        event_logger.emit(
            "Feature rule for {feature_key} has been updated by {user_username}.",
            event_type=EventType.FEATURE_RULE_UPDATED,
            event_context=_rule_event_context(rule, self.request.user),
        )

    def perform_destroy(self, instance):
        context = _rule_event_context(instance, self.request.user)
        instance.delete()
        event_logger.emit(
            "Feature rule for {feature_key} has been deleted by {user_username}.",
            event_type=EventType.FEATURE_RULE_DELETED,
            event_context=context,
        )

    @extend_schema(
        summary="Evaluate a feature rule against a user",
        request=serializers.FeatureRuleTestMatchRequestSerializer,
        responses={200: serializers.FeatureRuleTestMatchResponseSerializer},
        description="Checks each criterion of this rule against the given user "
        "and reports whether the rule matches. Nothing is changed.",
    )
    @action(detail=True, methods=["post"], url_path="test-match")
    def test_match(self, request, uuid=None):
        rule = self.get_object()
        request_serializer = serializers.FeatureRuleTestMatchRequestSerializer(
            data=request.data
        )
        request_serializer.is_valid(raise_exception=True)
        try:
            user = User.objects.get(uuid=request_serializer.validated_data["user_uuid"])
        except User.DoesNotExist:
            raise NotFound(_("User not found."))
        result = feature_rules.evaluate(rule, feature_rules.load_user_context(user))
        payload = {
            "matched": result.matched,
            "is_active": rule.is_active,
            "enabled_globally": not rule.feature_key.startswith(
                models.MICRO_APP_KEY_PREFIX
            )
            and features.is_enabled(rule.feature_key),
            "user_uuid": user.uuid,
            "user_username": user.username,
            "filters": [asdict(check) for check in result.filter_results],
        }
        return Response(
            serializers.FeatureRuleTestMatchResponseSerializer(payload).data
        )

    test_match_permissions = [structure_permissions.is_staff_or_support]
    test_match_serializer_class = serializers.FeatureRuleTestMatchRequestSerializer

    @extend_schema(
        summary="Users a feature rule matches",
        responses={200: serializers.FeatureRuleMatchedUsersResponseSerializer},
        description="Counts the active users this rule matches and lists the "
        "first of them. Identity attributes are checked for a bounded number of "
        "candidates; 'complete' is false when the count is a lower bound.",
    )
    @action(detail=True, methods=["get"], url_path="matched-users")
    def matched_users(self, request, uuid=None):
        rule = self.get_object()
        result = feature_rules.matched_users(rule)
        return Response(
            serializers.FeatureRuleMatchedUsersResponseSerializer(
                {
                    "count": result.count,
                    "checked": result.checked,
                    "complete": result.complete,
                    "users": result.users,
                }
            ).data
        )


# Tells a setting that was removed from one set to a falsy value.
_MISSING = object()


@extend_schema(
    description="Who each deployed micro-app is offered to. An app without a "
    "setting follows the user.show_micro_apps feature. Staff manage them; "
    "support may read them."
)
class MicroAppSettingViewSet(ActionsViewSet):
    queryset = models.MicroAppSetting.objects.all()
    serializer_class = serializers.MicroAppSettingSerializer
    lookup_field = "uuid"
    safe_methods_permissions = [structure_permissions.is_staff_or_support]
    unsafe_methods_permissions = [structure_permissions.is_staff]

    def _emit(self, setting, before=None):
        """Record what a save changed, one event for each kind of change: the
        mode, the app's settings, and feedback collection. ``before`` holds
        the values before an update; a new setting is compared with the
        defaults, and its mode is always recorded."""
        context = {
            "app_name": setting.name,
            "app_mode": setting.mode,
            "user": self.request.user,
        }
        if before is None or before["mode"] != setting.mode:
            event_logger.emit(
                "Micro-app {app_name} has been set to {app_mode} by {user_username}.",
                event_type=EventType.MICRO_APP_SETTING_UPDATED,
                event_context=context,
            )
        old_config = before["config"] if before else {}
        changed = sorted(
            key
            for key in set(old_config) | set(setting.config)
            if old_config.get(key, _MISSING) != setting.config.get(key, _MISSING)
        )
        if changed:
            event_logger.emit(
                "Settings {changed_settings} of micro-app {app_name} have been "
                "changed by {user_username}.",
                event_type=EventType.MICRO_APP_SETTING_UPDATED,
                event_context={**context, "changed_settings": ", ".join(changed)},
            )
        old_feedback = before["feedback_enabled"] if before else False
        if old_feedback != setting.feedback_enabled:
            event_logger.emit(
                "Feedback collection for micro-app {app_name} has been switched "
                "{feedback_state} by {user_username}.",
                event_type=EventType.MICRO_APP_SETTING_UPDATED,
                event_context={
                    **context,
                    "feedback_state": "on" if setting.feedback_enabled else "off",
                },
            )

    def perform_create(self, serializer):
        self._emit(serializer.save())

    def perform_update(self, serializer):
        instance = serializer.instance
        before = {
            "mode": instance.mode,
            "config": dict(instance.config),
            "feedback_enabled": instance.feedback_enabled,
        }
        self._emit(serializer.save(), before)

    def perform_destroy(self, instance):
        # Its audience goes with it: rules for an app without a setting would
        # come back to life the next time a setting of that name is created.
        with transaction.atomic():
            models.FeatureRule.objects.filter(feature_key=instance.feature_key).delete()
            instance.delete()
        event_logger.emit(
            "Micro-app {app_name} setting has been removed by {user_username}.",
            event_type=EventType.MICRO_APP_SETTING_UPDATED,
            event_context={
                "app_name": instance.name,
                "app_mode": "",
                "user": self.request.user,
            },
        )
