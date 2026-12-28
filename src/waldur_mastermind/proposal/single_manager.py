"""Calls keeping one proposal manager per proposal
(``Call.single_proposal_manager``).

Granting the manager role on a proposal of such a call hands the proposal over:
the new manager becomes its applicant (``Proposal.created_by``), whom the
organisation's limits count, and whoever managed it stays on its team as a
proposal administrator. Hooked to the grant itself, so that a direct grant, an
accepted invitation, an approved request and a restored role all do it; who may
grant the role, and when, is ``handlers.guard_proposal_team_change``.
"""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.core.middleware import get_skip_side_effects
from waldur_core.core.models import User
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import add_user, validate_user_restrictions
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import Invitation
from waldur_mastermind.proposal import (
    activity,
    applicant_capacity,
    models,
    proposal_roles,
    tasks,
)
from waldur_mastermind.proposal import permissions as proposal_permissions
from waldur_mastermind.proposal.enums import (
    PROPOSAL_STATES_UNDER_EVALUATION,
    COIDetectionMethods,
    COISeverityLevels,
    COIStatuses,
    COITypes,
    ProposalStates,
)

HANDOVER_REASON = "Proposal handed over to another manager"

AWARDED_MESSAGE = _(
    "The award is accepted: the proposal cannot be handed over to another manager."
)

CANNOT_TAKE_OVER_MESSAGE = _(
    "This person cannot take over the proposal: the call does not admit them, "
    "or they have no place left for another one."
)

OPEN_INVITATION_STATES = (
    InvitationState.PENDING_PROJECT,
    InvitationState.REQUESTED,
    InvitationState.PENDING,
)


def hand_over_on_manager_grant(sender, instance, current_user=None, **kwargs):
    """A receiver of ``role_granted``. Runs before the other receivers of the
    proposal app, so that a refusal comes before they do anything."""
    proposal = instance.scope
    if (
        not isinstance(proposal, models.Proposal)
        or not instance.is_active
        or instance.role.name != RoleEnum.PROPOSAL_MANAGER
        # An import, or a preview acting on a proposal it only reads.
        or get_skip_side_effects()
    ):
        return
    with transaction.atomic():
        # The proposal before the call, as when a resource is requested. Held
        # by whichever grant comes first, so that the second sees it.
        proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
            pk=proposal.pk
        )
        if not _changes_hands(proposal, instance.user):
            return
        # The lock the setting is switched on under: the grant either is
        # counted there or sees the setting here.
        call = models.Call.objects.select_for_update(no_key=True).get(
            pk=proposal.round.call_id
        )
        if call.single_proposal_manager:
            _hand_over(proposal, call, instance.user, current_user)


def _changes_hands(proposal, manager):
    return (
        proposal.created_by_id != manager.pk
        or _other_managers(proposal, manager).exists()
    )


def _other_managers(proposal, user):
    return UserRole.objects.filter(
        scope=proposal, is_active=True, role__name=RoleEnum.PROPOSAL_MANAGER
    ).exclude(user=user)


def _hand_over(proposal, call, new_manager, current_user):
    # Restoring a role asks no role change guard.
    if proposal.state == ProposalStates.ACCEPTED:
        raise ValidationError(AWARDED_MESSAGE)
    previous = list(
        _other_managers(proposal, new_manager)
        .select_related("user", "role")
        .order_by("pk")
    )
    previous_applicant = proposal.created_by
    if previous_applicant != new_manager:
        _check_may_apply(proposal, call, new_manager, current_user)

    for grant in previous:
        # Before the manager role ends, so that they never leave the team.
        _keep_as_administrator(proposal, grant, current_user)
        grant.revoke(current_user, reason=HANDOVER_REASON)

    if previous_applicant != new_manager:
        proposal.created_by = new_manager
        proposal.save(update_fields=["created_by"])
        if previous_applicant is not None:
            _record_conflict(proposal, call, previous_applicant)

    _cancel_manager_invitations(proposal)

    previous_users = list({grant.user_id: grant.user for grant in previous}.values())
    activity.log_manager_changed(
        proposal, new_manager, previous_users, previous_applicant
    )
    # They may have managed it no longer, but lose it as its applicant.
    applicant_uuid = (
        previous_applicant.uuid.hex
        if previous_applicant is not None
        and previous_applicant not in (new_manager, *previous_users)
        else None
    )
    transaction.on_commit(
        lambda: tasks.notify_proposal_manager_changed.delay(
            proposal.uuid.hex,
            new_manager.uuid.hex,
            [user.uuid.hex for user in previous_users],
            applicant_uuid,
        )
    )


def _keep_as_administrator(proposal, grant, current_user):
    """Give the holder of a manager ``grant`` the administrator role for as
    long as they were to manage the proposal, or longer if they hold it so."""
    # A deactivated account is given no role: that would reactivate it.
    if not grant.user.is_active:
        return
    held = UserRole.objects.filter(
        scope=proposal, user=grant.user, role=ProposalRole.ADMIN, is_active=True
    ).first()
    if held is None:
        add_user(
            proposal,
            grant.user,
            ProposalRole.ADMIN,
            created_by=current_user,
            expiration_time=grant.expiration_time,
            force=True,
            reason=HANDOVER_REASON,
        )
    elif held.expiration_time is not None and (
        grant.expiration_time is None or grant.expiration_time > held.expiration_time
    ):
        held.set_expiration_time(
            grant.expiration_time, current_user, reason=HANDOVER_REASON
        )


def _record_conflict(proposal, call, previous_applicant):
    """Who wrote the proposal does not evaluate it, once off its team either."""
    if not proposal_roles.recorded_conflicts(previous_applicant, proposal).exists():
        models.ConflictOfInterest.objects.create(
            user=previous_applicant,
            reviewer=models.ReviewerProfile.objects.filter(
                user=previous_applicant
            ).first(),
            proposal=proposal,
            call=call,
            coi_type=COITypes.ROLE_NAMED,
            severity=COISeverityLevels.REAL,
            detection_method=COIDetectionMethods.AUTOMATED,
            evidence_description="Was the applicant until the proposal was handed over",
            status=COIStatuses.RECUSED,
        )


def _check_may_apply(proposal, call, new_manager, current_user):
    """Hold the new applicant to what anyone starting a proposal in the call
    is held to. Why they fail it is theirs, the call's and staff's to know."""
    try:
        validate_user_restrictions(call, new_manager)
        _check_capacity(proposal, call, new_manager)
    except ValidationError:
        if current_user is not None and (
            current_user.is_staff
            or proposal_permissions.oversees_proposal_call(current_user, proposal)
        ):
            raise
        raise ValidationError(CANNOT_TAKE_OVER_MESSAGE)


def _check_capacity(proposal, call, new_manager):
    """A proposal under evaluation takes a place of its applicant's: refuse
    one more than the organisation allows. A draft is counted on submission."""
    if proposal.state not in PROPOSAL_STATES_UNDER_EVALUATION:
        return
    # As on submission: two proposals coming to them at once are not both
    # given the last place.
    list(
        User.all_objects.select_for_update()
        .filter(pk=new_manager.pk)
        .values_list("pk", flat=True)
    )
    reached = applicant_capacity.capacity_reached(call, new_manager)
    if reached is not None:
        raise ValidationError(
            _(
                "%(user)s already has the maximum of %(limit)s active projects "
                "or pending proposals and cannot take over this one."
            )
            % {
                "user": new_manager.full_name or new_manager.username,
                "limit": reached[0],
            }
        )


def _cancel_manager_invitations(proposal):
    """An invitation still open would hand the proposal over again whenever it
    is accepted. One somebody else is accepting right now is locked, and left
    to that; the one this grant came from is marked accepted afterwards."""
    open_invitations = (
        Invitation.objects.select_for_update(skip_locked=True, of=("self",))
        .filter(
            content_type=ContentType.objects.get_for_model(proposal),
            object_id=proposal.pk,
            role__name=RoleEnum.PROPOSAL_MANAGER,
            state__in=OPEN_INVITATION_STATES,
        )
        .order_by("pk")
    )
    for invitation in open_invitations:
        invitation.cancel()
