"""Signal handlers for proposal application."""

import logging

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from waldur_core.checklist import models as checklist_models
from waldur_core.core.models import User
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import RoleChange, RoleEventDetails
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.proposal import (
    activity,
    call_team,
    change_requests,
    contribution_versions,
    contributions,
    dry_run_context,
    enums,
    models,
    notification_rules,
    panels,
    proposal_roles,
    reviewer_membership,
    reviewer_standing,
    step_discussions,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal import permissions as proposal_permissions
from waldur_mastermind.proposal.enums import RequestedOfferingStates, TeamScopes

logger = logging.getLogger(__name__)

TEAM_FROZEN_MESSAGE = (
    "The proposal team cannot be changed once the proposal is submitted. "
    "Ask a call manager to change it."
)
INVITER_NOT_MANAGER_MESSAGE = (
    "Whoever sent this invitation no longer manages the proposal. Ask its "
    "proposal manager for a new one."
)
ONLY_MANAGERS_MESSAGE = (
    "Only a proposal manager or a call manager may grant or revoke the "
    "proposal manager and proposal administrator roles."
)
AWARDED_TEAM_FROZEN_MESSAGE = (
    "The proposal team cannot be changed once the award is accepted. "
    "Manage the people on the awarded project instead."
)
EVALUATOR_JOINS_MESSAGE = (
    "This person evaluates the call's proposals. Ask a call manager to add "
    "them to the team of a submitted proposal."
)
OWN_ROLE_MESSAGE = "Nobody can change their own role on a proposal."
LAST_MANAGER_MESSAGE = (
    "A proposal must keep at least one proposal manager. Grant the role to "
    "someone else first."
)


# Roles that only the proposal's managers, those overseeing its call and staff
# may grant or revoke: the manager role itself and the administrator role,
# which edits the proposal.
TEAM_ROLES_MANAGED_BY_MANAGERS = frozenset(
    {RoleEnum.PROPOSAL_MANAGER, RoleEnum.PROPOSAL_ADMIN}
)


def guard_call_reviewer_grant(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """Granting the call's reviewer role takes on review work: refused to a
    reviewer the operator has suspended or blocked, or outside the call's
    reviewer eligibility. Revoking it is always possible, and an invitation
    is checked when it is accepted, once the user is known."""
    if change == RoleChange.REVOKE or user is None:
        return
    if isinstance(scope, models.Round):
        call = scope.call
    elif isinstance(scope, models.Call):
        call = scope
    else:
        return
    if PermissionEnum.REVIEW_PROPOSALS not in call_team.team_permissions_of(role):
        return
    reviewer_standing.ensure_reviewer_eligible(user, call)


def _is_manager_role(role) -> bool:
    return role.name == RoleEnum.PROPOSAL_MANAGER


def _lock_proposal(proposal):
    """Serialise concurrent revocations of a proposal's managers.

    Two requests each revoking a different one of the last two managers
    would otherwise both see the other still active.
    """
    if transaction.get_connection().in_atomic_block:
        list(
            models.Proposal.objects.select_for_update()
            .filter(pk=proposal.pk)
            .values_list("pk", flat=True)
        )


def _would_lose_last_manager(proposal, user) -> bool:
    _lock_proposal(proposal)
    return (
        not UserRole.objects.filter(
            scope=proposal, is_active=True, role__name=RoleEnum.PROPOSAL_MANAGER
        )
        .exclude(user=user)
        .exists()
    )


def oversees_proposal_invitations(request, scope) -> bool:
    """Call managers and organisers invite to the proposals of their call.

    Which roles they may offer, and when, is up to
    ``guard_proposal_team_change``, as for direct grants.
    """
    return isinstance(
        scope, models.Proposal
    ) and proposal_permissions.oversees_proposal_call(request, scope)


def is_last_proposal_manager_role(user_role) -> bool:
    """Expiration-sweep guard: a proposal keeps its last manager.

    Expiry is not a decision anyone made, so instead of leaving the proposal
    without anyone to manage it the grant stays and the lapse is logged.
    """
    scope = user_role.scope
    if not isinstance(scope, models.Proposal) or not _is_manager_role(user_role.role):
        return False
    others = (
        UserRole.objects.filter(
            scope=scope, is_active=True, role__name=RoleEnum.PROPOSAL_MANAGER
        )
        .exclude(pk=user_role.pk)
        .exists()
    )
    if others:
        return False
    logger.warning(
        "Not expiring the role of %s as the last manager of proposal %s.",
        user_role.user,
        scope.uuid.hex,
    )
    return True


def _evaluates_proposal(user, proposal) -> bool:
    """Whether ``user`` evaluates ``proposal``, or may be asked to: a role on
    its call or on its round, an evaluator role on it, a review of it, or the
    team of an offering it requests, which assesses it."""
    return (
        call_team.grants_for(user, proposal.round).exists()
        or models.ProposalRoleAssignment.objects.filter(
            user=user, proposal=proposal, revoked_at__isnull=True
        ).exists()
        or models.Review.objects.filter(proposal=proposal, reviewer=user).exists()
        or models.StepContribution.objects.filter(
            Q(contributor=user) | Q(delegate=user),
            proposal_step__proposal=proposal,
        )
        .exclude(proposal_step__call_step__kind=enums.StepKinds.APPLICANT_ACTION)
        .exists()
        # Before the step starts too: they are to assess it then.
        or (
            proposal.round.call.workflow_steps.filter(
                per_requested_offering=True
            ).exists()
            and models.RequestedResource.objects.filter(
                proposal=proposal,
                requested_offering__offering__in=contributions.offering_ids_managed_by(
                    user
                ),
            ).exists()
        )
    )


def guard_proposal_team_change(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """Who may change a proposal's team, and when.

    - Nobody changes their own proposal role, staff included.
    - A proposal keeps at least one proposal manager: revoking the last one
      is refused, whoever asks.
    - The proposal manager and administrator roles are granted and revoked
      by the proposal's managers and by whoever oversees its call (call
      managers, call organisers), or staff. Other roles carrying the team
      permissions may still manage the rest of the team.
    - Once the proposal leaves draft, the team is part of what was submitted
      and is frozen for the applicant: only staff and those overseeing the
      call may change it, and the applicant while an open request for
      changes unlocks the team. Each such change is
      logged by the generic role event (see ``describe_proposal_role_event``).
      The applicant does not add someone who evaluates the call's proposals
      then: joining the team would end their evaluation of this one.
    - Once the award is accepted, the team is settled for everyone, staff
      included: the people are managed on the awarded project from then on.
    """
    if not isinstance(scope, models.Proposal):
        return
    if transaction.get_connection().in_atomic_block:
        # Held until the change commits: the proposal is not submitted, and
        # its manager not replaced, between this check and the change.
        scope = models.Proposal.objects.select_for_update(of=("self",)).get(pk=scope.pk)
    if scope.state == enums.ProposalStates.ACCEPTED:
        raise ValidationError(AWARDED_TEAM_FROZEN_MESSAGE)
    # Unlike other scopes, where staff and organisation owners may, nobody
    # changes their own proposal role: the team is part of the application.
    # Creating a proposal makes its author a manager outside this path.
    if acting_user is not None and user is not None and acting_user.pk == user.pk:
        raise ValidationError(OWN_ROLE_MESSAGE)
    if (
        change == RoleChange.REVOKE
        and _is_manager_role(role)
        and user is not None
        and _would_lose_last_manager(scope, user)
    ):
        raise ValidationError(LAST_MANAGER_MESSAGE)

    if acting_user is not None and acting_user.is_staff:
        return

    managed_by_managers = role.name in TEAM_ROLES_MANAGED_BY_MANAGERS
    if (
        change == RoleChange.ACCEPT
        and invitation is not None
        and invitation.inviter_oversees_scope is not None
    ):
        # The inviter's authority counts as it was when they invited.
        oversees = invitation.inviter_oversees_scope
    else:
        oversees = proposal_permissions.oversees_proposal_call(acting_user, scope)
    if scope.state != enums.ProposalStates.DRAFT:
        if oversees:
            return
        if not change_requests.applicant_may_edit(scope, enums.ChangeRequestParts.TEAM):
            raise ValidationError(TEAM_FROZEN_MESSAGE)
        # Joining the team ends one's evaluation of the proposal: the
        # applicant does not take an evaluator off it that way.
        if (
            change in RoleChange.GRANTS
            and user is not None
            and _evaluates_proposal(user, scope)
        ):
            raise ValidationError(EVALUATOR_JOINS_MESSAGE)

    # Who may hand out the manager roles is the inviter's authority, checked
    # when an invitation is created; accepting it does not check it again --
    # unless it takes the proposal from whoever manages it by now.
    if (
        change == RoleChange.ACCEPT
        and _is_manager_role(role)
        and not oversees
        and scope.round.call.single_proposal_manager
        and not proposal_permissions.is_active_proposal_manager(acting_user, scope)
    ):
        raise ValidationError(INVITER_NOT_MANAGER_MESSAGE)
    if (
        managed_by_managers
        and change != RoleChange.ACCEPT
        and not oversees
        and not proposal_permissions.is_active_proposal_manager(acting_user, scope)
    ):
        raise ValidationError(ONLY_MANAGERS_MESSAGE)


def describe_proposal_role_event(user_role):
    """Enrich the generic role event of a proposal team change.

    A team change is logged once, as the generic role granted/updated/revoked
    event; on a proposal it also records the proposal's state and whether the
    change came after submission. Only staff and those overseeing the call get
    past the freeze, so each post-submission change is an override. An
    invitation or a permission request is attributed to the inviter or the
    approver, on whose authority it was admitted.
    """
    proposal = user_role.scope
    after_submission = proposal.state != enums.ProposalStates.DRAFT
    return RoleEventDetails(
        context={
            "proposal_state": proposal.state,
            "after_submission": after_submission,
        },
        role_label=user_role.role.description or user_role.role.name,
        scope_note="(after submission)" if after_submission else "",
    )


def is_submitted_proposal_role(user_role) -> bool:
    """Expiration-sweep guard (waldur_core.permissions.check_expired_permissions).

    A submitted proposal's team is part of the application record and feeds the
    awarded project's roles, so its grants must not be auto-revoked when their
    expiration_time passes. Draft proposals keep normal expiry, so a temporary
    drafting collaborator can still auto-lapse before submission.
    """
    scope = user_role.scope
    return (
        isinstance(scope, models.Proposal) and scope.state != enums.ProposalStates.DRAFT
    )


def create_checklist_completion(sender, instance, created, **kwargs):
    """Create checklist completion tracking when proposal is created."""
    if created and instance.round.call.compliance_checklist:
        proposal_content_type = ContentType.objects.get_for_model(instance)
        checklist_models.ChecklistCompletion.objects.create(
            scope_content_type=proposal_content_type,
            scope_object_id=instance.id,
            checklist=instance.round.call.compliance_checklist,
        )


def create_request_checklist_completion(sender, instance, created, **kwargs):
    """Give a new resource request its own completion of the call offering's
    request checklist, when the offering asks questions of each request.
    Deleted with the request (``RequestedResource.checklist_completions``)."""
    if created:
        instance.ensure_request_completion()


def delete_checklist_completion(sender, instance, **kwargs):
    """Remove checklist completion tracking when proposal is deleted."""
    proposal_content_type = ContentType.objects.get_for_model(instance)
    checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=proposal_content_type,
        scope_object_id=instance.id,
    ).delete()


def revoke_roles_on_scope_deletion(sender, instance, **kwargs):
    """Revoke the roles held on a call, round or proposal before it is
    deleted: a role refers to its scope through a generic key, which no
    database cascade follows.

    ``scope_deleted`` keeps the receivers from moving on proposals that are
    deleted along with it: Django has already collected the rows to delete,
    so one created meanwhile would break the deletion."""
    for permission in UserRole.objects.filter(scope=instance, is_active=True):
        permission.revoke(
            reason=f"{sender._meta.verbose_name.capitalize()} deletion",
            scope_deleted=True,
        )


def seed_workflow_steps(sender, instance, created, **kwargs):
    """Seed the default workflow steps on call creation, in order.

    Only steps that have a working completion surface today — the
    call-manager-owned steps (administrative check, allocation decision) — are
    enabled by default, so a newly created call's workflow is fully drivable by
    the call manager end to end and needs no legacy Accept/Reject fallback. The
    remaining evaluation steps (offering-manager / reviewer / panel-member
    owned) are seeded *disabled*; a call manager can opt them in from the call
    config UI once their actor-facing surfaces exist, without stranding the
    workflow in the meantime.

    The award response is not seeded: a call manager adds it as a step of its
    own. The allocation decision is always
    enabled here: activation requires one.
    """
    if not created:
        return
    order = 0
    for default in enums.DEFAULT_CALL_STEPS:
        if default.key == enums.AWARD_RESPONSE_KEY:
            continue
        call_step, step_created = models.CallWorkflowStep.objects.get_or_create(
            call=instance,
            key=default.key,
            defaults={
                **call_step_values(default),
                "order": order,
                "is_enabled": default.completer == enums.ResponsibleRoles.CALL_MANAGER,
            },
        )
        order += 1
        if step_created:
            seed_notification_rules(call_step)


def call_step_values(default):
    """Field values of a call step made from one of ``DEFAULT_CALL_STEPS``."""
    return {
        "kind": default.kind,
        "name": default.name,
        "description": default.description,
        "outcome_set": default.outcome_set,
        "completer": default.completer,
        "on_negative": default.on_negative,
        "is_allocation_decision": default.is_allocation_decision,
        "contributor_source": default.contributor_source,
    }


def clear_panel_chair_on_role_revoked(sender, instance, scope_deleted=False, **kwargs):
    """Drop the panel chair or vice-chair seat of the call, or of the round,
    the revoked panel member role was held on, when its holder no longer
    holds the role there; and, on a call whose team is named on the call,
    take them off the call's panels once they hold it for none of its
    rounds. A call whose team is per round keeps its panels as they were
    set up: who sits on one for a round is narrowed to who holds the role
    for that round (``panels.members_of``), so the roster stands ready for
    the next round without opening anything.

    ``UserRole.revoke`` is the single choke point for the Team tab's remove
    action, admin revocation and the expiry sweep, so one handler covers all.
    Nothing is left to clear when the scope itself is being deleted.
    """
    if scope_deleted:
        return
    scope = instance.scope
    if isinstance(scope, models.Call):
        call = scope
    elif isinstance(scope, models.Round):
        call = scope.call
    else:
        return
    if PermissionEnum.EVALUATE_PROPOSALS not in call_team.team_permissions_of(
        instance.role
    ):
        return
    if (
        not call_team.holders_on(scope, RoleEnum.CALL_PANEL_MEMBER)
        .filter(pk=instance.user_id)
        .exists()
    ):
        seats = type(scope).objects.filter(pk=scope.pk)
        seats.filter(panel_chair_id=instance.user_id).update(panel_chair=None)
        seats.filter(panel_vice_chair_id=instance.user_id).update(panel_vice_chair=None)
        step_discussions.resync_call_chairs(call.pk)
    # Nor do they chair a domain panel for a round they no longer hold the
    # role for: the round's, or any of the call's when it was a call grant.
    panels.clear_unheld_round_chairs(call, instance.user)
    # Nor do they sit on, or chair, any of the call's panels.
    call.refresh_from_db(fields=["team_scope"])
    if call.team_scope == TeamScopes.CALL and not call_team.holds_on_call(
        instance.user, call, RoleEnum.CALL_PANEL_MEMBER
    ):
        panels.remove_from_call_panels(call, instance.user)


def end_evaluation_on_joining_team(sender, instance, current_user=None, **kwargs):
    """Whoever joins a proposal's applicant team stops evaluating it.

    The same treatment as a recusal for a conflict of interest: their
    evaluator role on the proposal is revoked, a review they are still
    writing is rejected, assignments not yet answered are blocked and their
    open contributions to its steps are withdrawn, their additional assessments
    of an offering submitted ones too. The access checks refuse
    team members on their own (``proposal_roles.is_on_applicant_team``);
    this ends what they were given, so it shows as ended.

    ``UserRole`` grants and re-activations both send ``role_granted``,
    whether by a direct grant or an accepted invitation.
    """
    proposal = instance.scope
    if not isinstance(proposal, models.Proposal) or not instance.is_active:
        return
    user = instance.user
    with transaction.atomic():
        # The proposal first, as for every change to its slots.
        proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
            pk=proposal.pk
        )
        for assignment in proposal_roles.revoke_on_joining_team(
            user, proposal, revoked_by=current_user
        ):
            transaction.on_commit(
                lambda uuid=assignment.uuid.hex: (
                    tasks.notify_proposal_role_changed.delay(uuid, False)
                )
            )
        models.AssignmentItem.objects.filter(
            proposal=proposal,
            batch__reviewer_pool_entry__reviewer__user=user,
            status=enums.AssignmentItemStatuses.PENDING,
        ).update(status=enums.AssignmentItemStatuses.COI_BLOCKED, has_coi=True)
        models.Review.objects.filter(
            proposal=proposal,
            reviewer=user,
            state=models.Review.States.IN_REVIEW,
        ).update(
            state=models.Review.States.REJECTED,
            rejection_cause=enums.ReviewRejectionCauses.WITHDRAWN,
        )
        contributions.withdraw_open_of(user, proposal)
        # Completed by whoever submitted last, not by who changed the team.
        completed, next_instance = workflow_service.settle_evaluator_slots(
            proposal, user
        )
        if completed:
            transaction.on_commit(
                lambda: tasks.notify_contribution_decision(
                    proposal, completed, next_instance
                )
            )
        _settle_approvals_later(proposal)


DECIDED_REASON = "The proposal was decided."


def close_open_reviews_on_decision(sender, instance, created=False, **kwargs):
    """A proposal accepted, rejected or canceled, by whichever path, needs
    no more reviews: those still being written are closed, and assignments
    of it not yet answered lapse.

    Without this they stayed open, so the reviewer kept them on their list,
    was reminded of their deadline and read the decided proposal through
    them (``managers.get_live_reviews``). A held decision changes the state
    only when the round publishes it, so they close then. A proposal sent
    back to its applicant stays in review, and so do its reviews.

    A review closed is rejected with its cause recorded and logged on its
    feed, as at its deadline (``tasks.expired_reviews_should_be_cancelled``),
    as no one's: the request that decided the proposal is not its reviewer's.
    Submitted reviews are left as they are. Reviewers are not emailed. The
    closed reviews' open contributions are withdrawn, on whichever step they
    are: the workflow withdraws only those of the steps it ended. A submitted
    contribution still being revised stands as it was submitted.
    """
    if created or not instance.tracker.has_changed("state"):
        return
    if instance.state not in enums.ALLOCATED_PROPOSAL_STATES:
        return
    with transaction.atomic():
        # The assignments first: an accept holds its item's lock while it
        # creates the review, so once the items are locked a review accepted
        # concurrently is committed and selected below, and no other is made.
        _expire_pending_assignments(instance)
        # Before the open reviews are closed: one being revised stands as it
        # was submitted, scores included.
        contribution_versions.end_revisions(
            instance,
            enums.ChangeRequestResolutions.WITHDRAWN
            if instance.state == enums.ProposalStates.CANCELED
            else enums.ChangeRequestResolutions.CANCELLED,
        )
        # Locked: a submission being saved concurrently is waited for, and
        # the review it submitted is then left alone.
        reviews = list(
            models.Review.objects.select_for_update()
            .filter(proposal=instance, state=models.Review.States.IN_REVIEW)
            .order_by("pk")
        )
        models.Review.objects.filter(pk__in=[review.pk for review in reviews]).update(
            state=models.Review.States.REJECTED,
            rejection_cause=enums.ReviewRejectionCauses.PROPOSAL_DECIDED,
            modified=timezone.now(),
        )
        contributions.withdraw_open_of_reviews(reviews)
        with activity.without_actor():
            for review in reviews:
                review.state = models.Review.States.REJECTED
                review.rejection_cause = enums.ReviewRejectionCauses.PROPOSAL_DECIDED
                review.proposal = instance
                activity.log_review_event(review, EventType.REVIEW_CANCELED)


def _expire_pending_assignments(proposal):
    """The proposal's assignment items not yet answered lapse, and a batch
    left with nothing to answer is done, as when its reviewer leaves the pool
    (``reviewer_membership.close_pending_assignments``). Accepted items keep
    their status: their review is closed instead."""
    Statuses = enums.AssignmentItemStatuses
    BatchStatuses = enums.AssignmentBatchStatuses
    # Locked, as an accept or a decline locks the item it answers: one
    # under way is waited for, and its item is then left as it answered it.
    items = list(
        models.AssignmentItem.objects.select_for_update(of=("self",))
        .filter(proposal=proposal, status=Statuses.PENDING)
        .exclude(batch__status=BatchStatuses.CANCELLED)
        .order_by("pk")
    )
    if not items:
        return
    batch_ids = {item.batch_id for item in items}
    models.AssignmentItem.objects.filter(pk__in=[item.pk for item in items]).update(
        status=Statuses.EXPIRED, decline_reason=DECIDED_REASON
    )
    done = models.AssignmentBatch.objects.filter(pk__in=batch_ids).exclude(
        items__status=Statuses.PENDING
    )
    done.filter(status=BatchStatuses.SENT).update(
        status=BatchStatuses.RESPONDED, responded_at=timezone.now()
    )
    done.filter(status=BatchStatuses.DRAFT).update(status=BatchStatuses.CANCELLED)


def settle_slots_on_conflict(sender, instance, created=False, **kwargs):
    """Settle the conflicted person's slots on the proposal's steps of an
    evaluator role or a call role, such as the panel's, once a conflict of
    interest with it is recorded, recused for, dismissed or waived.

    A conflict that stands stops their access to the proposal at once (see
    ``proposal_roles._effective``); this ends the open slots it gave, so they
    show as ended, and completes the step their slot was the last open one
    of. So do their additional assessments of an offering, submitted ones
    included, which they may add again. A conflict dismissed or waived, with
    none other standing, reopens the slots.
    """
    if not instance.proposal_id or not instance.user_id:
        return
    proposal = instance.proposal
    user = instance.user
    completed, next_instance = workflow_service.settle_evaluator_slots(
        proposal, user, instance.reviewed_by
    )
    if completed:
        transaction.on_commit(
            lambda: tasks.notify_contribution_decision(
                proposal, completed, next_instance
            )
        )


def _changes_contract_access(contract, kwargs) -> bool:
    """Whether saving or deleting ``contract`` may change what its expert
    reads: on a call that requires one, a contract created, its signature
    recorded or cleared, or the contract deleted -- not along with its call,
    its round or its expert, nor a fixture loaded."""
    if kwargs.get("raw"):
        return False
    if "created" in kwargs:  # post_save
        if not kwargs["created"] and not contract.tracker.has_changed("signed_on"):
            return False
    else:  # post_delete
        origin = kwargs.get("origin")
        if origin is not None and not isinstance(origin, models.ExpertContract):
            # Deleting a queryset of contracts is the managers' own deletion
            # too; deleting the call, the round or the user takes them along.
            if getattr(origin, "model", None) is not models.ExpertContract:
                return False
    return models.Call.objects.filter(
        pk=contract.call_id, requires_expert_contract=True
    ).exists()


def settle_expert_contract_change(sender, instance, **kwargs):
    """An expert's contract created, signed or unsigned, or deleted, on a
    call that requires one.

    The contract decides at once whether their panel member's and evaluator
    roles on the proposals it covers are in effect
    (``expert_contracts.in_force_q``). The discussions it lets them into,
    or keeps them from, are synced; once the change is committed, the open
    slots the roles gave them lapse while no signed contract covers the
    round, and reopen once one does
    (``tasks.settle_expert_slots_of_contract``), which syncs the discussions
    of the proposals whose slots changed again. No step is completed by it.
    Nothing when the contract goes with its call, round or expert.
    """
    if not _changes_contract_access(instance, kwargs):
        return
    reviewer_membership.close_assignments_without_contract(
        instance,
        deleted="created" not in kwargs,
        created=bool(kwargs.get("created")),
    )
    step_discussions.resync_expert_contract(instance)
    if dry_run_context.current() is not None:
        return
    user_uuid = (
        User.all_objects.filter(pk=instance.user_id)
        .values_list("uuid", flat=True)
        .first()
    )
    call_uuid = (
        models.Call.objects.filter(pk=instance.call_id)
        .values_list("uuid", flat=True)
        .first()
    )
    if user_uuid is None or call_uuid is None:
        return
    round_uuid = None
    if instance.round_id:
        round_uuid = (
            models.Round.objects.filter(pk=instance.round_id)
            .values_list("uuid", flat=True)
            .first()
        )
        if round_uuid is None:
            return
        round_uuid = round_uuid.hex
    args = (call_uuid.hex, user_uuid.hex, round_uuid)
    transaction.on_commit(lambda: tasks.settle_expert_slots_of_contract.delay(*args))


def settle_slots_on_contract_requirement(sender, instance, created=False, **kwargs):
    """A call's ``requires_expert_contract`` switched: every role held on it
    is in effect, or not, from now on (``expert_contracts.in_force_q``).
    Once the change is committed, the experts' slots on its proposals are
    settled (``tasks.settle_expert_slots_of_call``), and its discussions
    synced: their rooms are who reads them."""
    if kwargs.get("raw"):
        return
    if created or not instance.tracker.has_changed("requires_expert_contract"):
        return
    step_discussions.resync_call(instance.pk)
    if dry_run_context.current() is not None:
        return
    call_uuid = instance.uuid.hex
    transaction.on_commit(lambda: tasks.settle_expert_slots_of_call.delay(call_uuid))


def end_evaluator_roles_no_longer_eligible(call, user_ids, revoked_by=None):
    """End the evaluator roles the people ``user_ids`` hold on ``call``'s
    proposals through a call role or a panel they no longer hold: the
    assignment is revoked, logged and told of, the lead's slots follow, and
    their slots on the proposals' steps are settled as on any revocation."""
    with transaction.atomic():
        revoked = proposal_roles.revoke_no_longer_eligible(call, user_ids, revoked_by)
        for assignment in revoked:
            proposal = assignment.proposal
            activity.log_evaluator_revoked(assignment)
            contributions.sync_lead_slots(proposal, assignment.role)
            completed, next_instance = workflow_service.settle_evaluator_slots(
                proposal, assignment.user, revoked_by
            )
            if completed:
                transaction.on_commit(
                    lambda proposal=proposal,
                    completed=completed,
                    next_instance=next_instance: (
                        tasks.notify_contribution_decision(
                            proposal, completed, next_instance
                        )
                    )
                )
            transaction.on_commit(
                lambda uuid=assignment.uuid.hex: (
                    tasks.notify_proposal_role_changed.delay(uuid, False)
                )
            )
    return revoked


def end_evaluator_roles_on_call_role_revoked(
    sender, instance, current_user=None, scope_deleted=False, **kwargs
):
    """Whoever loses a role on a call -- taken away, or lapsed and swept by
    the expiry task -- loses the evaluator roles they held through it, or
    through the call's panels they were taken off with it. A role on a round
    of the call likewise. Not when the call or round is being deleted: its
    proposals go with it."""
    if scope_deleted:
        return
    call = instance.scope
    if isinstance(call, models.Round):
        call = call.call
    if not isinstance(call, models.Call) or instance.is_active:
        return
    end_evaluator_roles_no_longer_eligible(
        call, [instance.user_id], revoked_by=current_user
    )


def end_evaluator_roles_on_leaving_panel(
    sender, instance, action, reverse, pk_set, **kwargs
):
    """Whoever is taken off a call's panel loses the evaluator roles they
    held through it, on the proposals routed to it."""
    # Members are changed from the panel's side only: the relation has no
    # reverse accessor on the user.
    if action != "post_remove" or reverse or not pk_set:
        return
    # A round's chair is one of the panel's members.
    panels.clear_chairs_off_panel(instance, list(pk_set))
    end_evaluator_roles_no_longer_eligible(instance.call, list(pk_set))


def remember_panel_chair(sender, instance, **kwargs):
    """Note the chair a panel had before it is saved, for
    ``end_evaluator_roles_on_chair_change``."""
    instance._previous_chair_id = (
        models.CallPanel.objects.filter(pk=instance.pk)
        .values_list("chair_id", flat=True)
        .first()
        if instance.pk
        else None
    )


def end_evaluator_roles_on_chair_change(sender, instance, created=False, **kwargs):
    """A panel's chair replaced, or cleared, loses the roles held as its
    chair on the proposals routed to it."""
    previous = getattr(instance, "_previous_chair_id", None)
    if created or previous is None or previous == instance.chair_id:
        return
    end_evaluator_roles_no_longer_eligible(instance.call, [previous])


def remember_round_chair(sender, instance, **kwargs):
    """Note who held a panel's round seat before it is saved, for
    ``end_evaluator_roles_on_round_chair_change``."""
    instance._previous_chair_id = (
        models.CallPanelRoundChair.objects.filter(pk=instance.pk)
        .values_list("chair_id", flat=True)
        .first()
        if instance.pk
        else None
    )


def _round_chair_left(panel_id, user_id):
    panel = models.CallPanel.objects.filter(pk=panel_id).select_related("call").first()
    if panel is None:
        return
    end_evaluator_roles_no_longer_eligible(panel.call, [user_id])
    transaction.on_commit(lambda: step_discussions.resync_panel_chair(panel))


def end_evaluator_roles_on_round_chair_change(
    sender, instance, created=False, **kwargs
):
    """A panel's chair for a round replaced loses the roles held as its
    chair on the round's proposals routed to it; the discussions the chair
    moderates follow."""
    previous = getattr(instance, "_previous_chair_id", None)
    if created:
        transaction.on_commit(
            lambda: step_discussions.resync_panel_chair(instance.panel)
        )
        return
    if previous is None or previous == instance.chair_id:
        return
    _round_chair_left(instance.panel_id, previous)


def end_evaluator_roles_on_round_chair_removed(sender, instance, **kwargs):
    """A panel's chair for a round cleared -- by hand, on losing the round's
    panel member role, or on leaving the panel -- loses the roles held as
    its chair there. Not when the seat goes with its deleted round, and the
    round's proposals with it."""
    origin = kwargs.get("origin")
    # The round itself, or a queryset of rounds.
    if isinstance(origin, models.Round) or (
        getattr(origin, "model", None) is models.Round
    ):
        return
    _round_chair_left(instance.panel_id, instance.chair_id)


def settle_slots_on_call_role_revoked(
    sender, instance, current_user=None, scope_deleted=False, **kwargs
):
    """Whoever loses a role on a call -- taken away, or lapsed and swept by
    the expiry task, both through ``UserRole.revoke`` -- loses the open slots
    it gave them on the call's proposals: those of the steps of the role's
    holders. They lapse as an evaluator role's do, and the step their slot
    was the last open one of is completed (see ``settle_slots_on_conflict``).
    A role on a round of the call: on the round's proposals. Not when the
    call or round is being deleted: its proposals go with it.
    """
    if scope_deleted:
        return
    scope = instance.scope
    if isinstance(scope, models.Round):
        of_scope = {"proposal_step__proposal__round": scope}
    elif isinstance(scope, models.Call):
        of_scope = {"proposal_step__proposal__round__call": scope}
    else:
        return
    if instance.is_active:
        return
    user = instance.user
    proposal_ids = set(
        models.StepContribution.objects.filter(
            contributor=user,
            requested_offering__isnull=True,
            review__isnull=True,
            status__in=enums.OPEN_CONTRIBUTION_STATUSES,
            **of_scope,
            proposal_step__call_step__contributor_source__startswith=(
                f"{enums.ContributorSources.CALL_ROLE}:"
            ),
        ).values_list("proposal_step__proposal_id", flat=True)
    )
    for proposal in models.Proposal.objects.filter(pk__in=proposal_ids):
        completed, next_instance = workflow_service.settle_evaluator_slots(
            proposal, user, current_user
        )
        if completed:
            transaction.on_commit(
                lambda proposal=proposal,
                completed=completed,
                next_instance=(next_instance): (
                    tasks.notify_contribution_decision(
                        proposal, completed, next_instance
                    )
                )
            )


def seed_notification_rules(call_step):
    """Create the default notification rules for a freshly created step."""
    notification_rules.seed_default_rules(call_step)


# Proposal role -> project role a new call starts with: who the allocated
# project's team is made of. A call manager edits them per call afterwards.
DEFAULT_PROJECT_ROLE_MAPPINGS = (
    (RoleEnum.PROPOSAL_MANAGER, RoleEnum.PROJECT_MANAGER),
    (RoleEnum.PROPOSAL_ADMIN, RoleEnum.PROJECT_ADMIN),
    (RoleEnum.PROPOSAL_MEMBER, RoleEnum.PROJECT_MEMBER),
)


def seed_project_role_mappings(sender, instance, created, **kwargs):
    """Give a new call the default proposal-to-project role mappings.

    Only at creation, so calls that exist already keep theirs. A duplicate
    or an import that brings its own mappings replaces these.
    """
    if not created:
        return
    proposal_type = ContentType.objects.get_for_model(models.Proposal)
    project_type = ContentType.objects.get_by_natural_key("structure", "project")
    for proposal_role, project_role in DEFAULT_PROJECT_ROLE_MAPPINGS:
        models.ProposalProjectRoleMapping.objects.get_or_create(
            call=instance,
            proposal_role=Role.objects.get_system_role(
                proposal_role, content_type=proposal_type
            ),
            defaults={
                "project_role": Role.objects.get_system_role(
                    project_role, content_type=project_type
                )
            },
        )


def seed_proposal_field_config(sender, instance, created, **kwargs):
    """Materialise a call's Project details field configuration at creation.

    Deliberately a stored row rather than a lazy read of the Constance defaults:
    a call that resolved its defaults on every read would tighten retroactively
    the moment an operator added a field to DEFAULT_PROPOSAL_REQUIRED_FIELDS,
    invalidating drafts written under the old form. Seeding once means the
    installation default is a starting point, never a later imposition.
    """
    if not created:
        return
    states = models.CallProposalFieldConfig.default_states()
    columns = {
        models.CallProposalFieldConfig.column_for(field_name): state
        for field_name, state in states.items()
    }
    models.CallProposalFieldConfig.objects.get_or_create(
        call=instance, defaults=columns
    )


def attach_review_contribution(sender, instance, created=False, **kwargs):
    """Give every review a contribution on the step that collects reviews.

    Whichever way the review came about -- an accepted assignment, a call
    manager's direct assignment, an import -- so the step's gates count it.
    """
    contributions.attach_review(instance)
    if created or instance.tracker.has_changed("state"):
        _settle_approvals_later(instance.proposal)


def _settle_approvals_later(proposal):
    """Whoever reviews ``proposal`` may approve a report on it: one added is
    asked, one who left is not waited for. In a task of its own, as whoever
    changes a review holds that review's locks, not the proposal's."""
    waiting = models.ProposalWorkflowStepInstance.objects.filter(
        proposal=proposal,
        status=enums.WorkflowStepInstanceStatuses.ACTIVE,
        call_step__approved_by_step__isnull=False,
    )
    if not waiting.exists():
        return
    if dry_run_context.current() is not None:
        workflow_service.settle_approvals(proposal.pk)
        return
    proposal_uuid = str(proposal.uuid)
    transaction.on_commit(
        lambda: tasks.settle_contribution_approvals.delay(proposal_uuid)
    )


def attach_assignment_contribution(sender, instance, created=False, **kwargs):
    """Link an accepted assignment to its review's contribution.

    The contribution moves to the step the assignment's batch was made for.
    """
    if instance.status != enums.AssignmentItemStatuses.ACCEPTED or not (
        instance.review_id
    ):
        return
    # Idempotent: a contribution already linked is left as it is.
    contributions.attach_review(instance.review, assignment_item=instance)


def delete_contribution_completions(sender, instance, **kwargs):
    """Remove the answers kept for a contribution along with it."""
    checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(instance),
        scope_object_id=instance.id,
    ).delete()


def remember_call_forms(sender, instance, **kwargs):
    """The forms ``delete_call_forms`` looks at once the call is gone."""
    instance._own_form_ids = list(
        instance.owned_forms.values_list("checklist_id", flat=True)
    )


def delete_call_forms(sender, instance, **kwargs):
    """Delete a deleted call's own forms with it: left without an owner, they
    would turn into the organisation's form templates. One another call uses
    by now, or that holds answers, stays."""
    form = OuterRef("pk")
    checklist_models.Checklist.objects.filter(
        ~Exists(models.Call.objects.filter(compliance_checklist=form)),
        ~Exists(models.CallWorkflowStep.objects.filter(checklist=form)),
        ~Exists(checklist_models.Answer.objects.filter(question__checklist=form)),
        pk__in=getattr(instance, "_own_form_ids", ()),
    ).delete()


def notify_provider_about_offering_request(sender, instance, created=False, **kwargs):
    """A call asks to include an offering: tell its provider side, once the
    request is committed."""
    if not created or instance.state != models.RequestedOffering.States.REQUESTED:
        return
    # A loader may set the uuid as a plain string rather than a UUID.
    uuid = str(instance.uuid).replace("-", "")
    transaction.on_commit(
        lambda: tasks.notify_provider_about_offering_request.delay(uuid)
    )


def notify_provider_about_changed_terms(sender, instance, **kwargs):
    """The call changed a limit or a pool of an offering its provider has
    accepted: the offering's managers are told what the call now asks."""
    rule = (
        instance
        if isinstance(instance, models.CallOfferingComponent)
        else getattr(instance, "offering_component", None)
    )
    requested_offering = getattr(rule, "requested_offering", None)
    # A dry run copies the call's rules onto offerings nobody provides.
    if dry_run_context.current() is not None:
        return
    if (
        requested_offering is None
        or requested_offering.state != RequestedOfferingStates.ACCEPTED
    ):
        return
    uuid_hex = requested_offering.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_call_offering_terms_changed.delay(uuid_hex)
    )


# -- step discussions ----------------------------------------------------------
# Who belongs in a step discussion's room is worked out when its members are
# synced (step_discussions.people); these ask for a sync when that may have
# changed, and close a discussion when its step ends. Each does nothing while
# Matrix chat is disabled, but closing, which keeps the record's participants.


DISCUSSION_SETTINGS = (
    "has_discussion",
    "discussion_call_managers",
    "discussion_panel_members",
)
# The step's fields that say who works on it, and so who is in its
# discussions; as values() names them, with the attribute each is read by.
STEP_PEOPLE_FIELDS = {
    "completer": "completer",
    "completer_proposal_role": "completer_proposal_role_id",
    "contributor_source": "contributor_source",
    "delegable_to": "delegable_to",
    "contributors_lead_only": "contributors_lead_only",
    "per_requested_offering": "per_requested_offering",
}
_FOLLOWED_STEP_FIELDS = (*DISCUSSION_SETTINGS, *STEP_PEOPLE_FIELDS)


def remember_discussion_settings(sender, instance, update_fields=None, **kwargs):
    """Note a call step's discussion settings before it is saved, for
    ``follow_discussion_settings``."""
    instance._previous_discussion_settings = None
    if instance.pk is None:
        return
    if update_fields is not None and not set(_FOLLOWED_STEP_FIELDS) & {
        field.removesuffix("_id") for field in update_fields
    }:
        return
    instance._previous_discussion_settings = (
        models.CallWorkflowStep.objects.filter(pk=instance.pk)
        .values(*_FOLLOWED_STEP_FIELDS)
        .first()
    )


def follow_discussion_settings(sender, instance, created=False, **kwargs):
    """A step whose discussion is switched off closes its open discussions,
    their history exported: nothing opens on it any more, and a blind step
    -- which needs it off -- keeps no room showing who speaks."""
    previous = getattr(instance, "_previous_discussion_settings", None)
    if created or previous is None:
        return
    if previous["has_discussion"] and not instance.has_discussion:
        step_discussions.close_step_discussions(instance)
    elif instance.has_discussion and (
        any(
            previous[field] != getattr(instance, field)
            for field in ("discussion_call_managers", "discussion_panel_members")
        )
        or any(
            previous[field] != getattr(instance, attribute)
            for field, attribute in STEP_PEOPLE_FIELDS.items()
        )
    ):
        # The call's managers or the panel's members join or leave, or the
        # step is now worked on by others.
        step_discussions.resync_call_step(instance)


def resync_discussions_on_requested_resource(sender, instance, **kwargs):
    """A proposal requested an offering, or dropped one: its offering teams
    change."""
    step_discussions.resync_offering_requests([instance.proposal_id])


def resync_discussions_on_requested_offering(sender, instance, created=False, **kwargs):
    """A requested offering accepted, or no longer: the offering managers of
    the proposals requesting it change."""
    update_fields = kwargs.get("update_fields")
    if created or (update_fields is not None and "state" not in update_fields):
        return
    step_discussions.resync_offering_requests(
        models.RequestedResource.objects.filter(requested_offering=instance).values(
            "proposal_id"
        )
    )


def follow_step_for_discussions(sender, instance, created=False, **kwargs):
    """A proposal's step that is no longer active closes its discussion, and
    the round's once it was the last of its panel at a round step; one
    reaching a round step brings its evaluators into the round's discussion."""
    update_fields = kwargs.get("update_fields")
    if created or (update_fields is not None and "status" not in update_fields):
        return
    # A step without a discussion has none to close or resync: switching it
    # off closed them (follow_discussion_settings), and the nightly
    # close_stale_step_discussions catches any left behind.
    if not instance.call_step.has_discussion:
        return
    if instance.status != enums.WorkflowStepInstanceStatuses.ACTIVE:
        # A decision about to be held ends its step at the round's publication
        # (follow_proposal_for_discussions). Whoever decides holds the
        # proposal's lock, which publishing takes first: the round read here
        # is as the decision finds it.
        if (
            instance.is_allocation_decision
            and models.Round.objects.select_related("call")
            .get(pk=instance.proposal.round_id)
            .withholds_results
        ):
            return
        step_discussions.close_ended(instance)
    elif instance.run_id is None and instance.call_step.round_scoped:
        step_discussions.resync_round_step(
            instance.proposal.round_id, instance.call_step_id
        )


def follow_proposal_for_discussions(sender, instance, created=False, **kwargs):
    """A proposal rejected or withdrawn closes its discussions, and one whose
    held decision is released the decision's; one moved to another panel
    changes who is in them, and the round discussions of the panel it joins
    cover it from then on (as those of its old panel still do)."""
    if created:
        step_discussions.cover_proposal(instance)
        return
    tracker = instance.tracker
    if (
        tracker.has_changed("state")
        and instance.state in step_discussions.ENDED_PROPOSAL_STATES
    ):
        step_discussions.close_proposal(instance)
        return
    if tracker.has_changed("decision_held") and not instance.decision_held:
        step_discussions.close_released(instance)
    if tracker.has_changed("panel_id"):
        step_discussions.cover_proposal(instance)
        step_discussions.resync_proposal(instance)


def resync_discussions_on_contribution(sender, instance, **kwargs):
    """A contribution given, taken, handed on, declined or withdrawn."""
    update_fields = kwargs.get("update_fields")
    if update_fields is not None and not (
        {"status", "contributor", "delegate"} & set(update_fields)
    ):
        return
    step_discussions.resync_step(instance.proposal_step_id)


def resync_discussions_on_assignment(sender, instance, **kwargs):
    """An evaluator role assigned, revoked or its lead moved."""
    step_discussions.resync_proposal(instance.proposal)


def resync_discussions_on_conflict(sender, instance, **kwargs):
    """A conflict of interest recorded, recused for, dismissed or waived."""
    if instance.proposal_id:
        step_discussions.resync_proposal(instance.proposal)
    elif instance.call_id:
        step_discussions.resync_call(instance.call_id)


def resync_discussions_on_role_change(sender, instance, **kwargs):
    """A role on a call -- its managers, panel members, reviewers -- on a
    proposal's team, or on an offering's team granted or revoked."""
    scope = instance.scope
    if isinstance(scope, models.Call):
        # Only the discussions taking people from that role, and the user's.
        step_discussions.resync_call_role(
            scope.pk, instance.role.name, instance.user_id
        )
    elif isinstance(scope, models.Round):
        # A round's panel member or reviewer: as the call role they stand for.
        for permission in call_team.team_permissions_of(instance.role):
            step_discussions.resync_call_role(
                scope.call_id, call_team.call_role_of(permission), instance.user_id
            )
    elif isinstance(scope, models.Proposal):
        step_discussions.resync_proposal(scope)
    elif isinstance(scope, catalog_models.Offering):
        # An offering's team contributes to, or completes, the steps of the
        # proposals requesting it.
        step_discussions.resync_offering(scope.pk)


def resync_discussions_on_panel_members(sender, instance, action=None, **kwargs):
    """Members joined or left a panel: its discussions that take in the
    panel's members."""
    if action not in ("post_add", "post_remove", "post_clear"):
        return
    if isinstance(instance, models.CallPanel):
        step_discussions.resync_panel_members(instance)
        return
    # Taken off panels from the user's side: pk_set names the panels.
    for panel in models.CallPanel.objects.filter(pk__in=kwargs.get("pk_set") or ()):
        step_discussions.resync_panel_members(panel)


def follow_panel_for_discussions(sender, instance, created=False, **kwargs):
    """A panel added to the call, or its chair changed (as
    ``remember_panel_chair`` noted it); a rename changes nobody."""
    if created:
        step_discussions.resync_panel_added(instance.call_id)
        return
    if not hasattr(instance, "_previous_chair_id"):
        return
    if instance._previous_chair_id != instance.chair_id:
        step_discussions.resync_panel_chair(instance)


def follow_call_chairs_for_discussions(sender, instance, created=False, **kwargs):
    """The call's panel chair or vice-chair changed."""
    if created:
        return
    if instance.tracker.has_changed("panel_chair_id") or instance.tracker.has_changed(
        "panel_vice_chair_id"
    ):
        step_discussions.resync_call_chairs(instance.pk)
