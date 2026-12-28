"""Evaluator roles on a proposal: who holds them, and changing who does.

A call defines evaluator roles (``CallProposalRole``, e.g. a lead and a second
rapporteur); people hold them per proposal (``ProposalRoleAssignment``). This
module is the only code that reads those assignments. Permissions, step
completers, notification recipients, step contributors and read access all ask
``proposal_role_holders`` (or, for querysets over many proposals,
``proposals_held_by``), so the people who may act and the people who are told
are always one set.

Holders are evaluators, not the applicant team: nothing here grants a
``UserRole``, so they are never in ``get_users(proposal)``, never get applicant
mail and are never mapped onto the awarded project.

A holder counts once assigned and not revoked, and -- when the assignment
asked for it -- once they have confirmed having no conflict of interest. A
pick that waits for a call manager's approval
(``Call.evaluator_picks_need_approval``) counts for nobody until approved. On a
call that ``requires_expert_contract`` they count only while a signed expert
contract covers the proposal's round, checked whenever the role is used, not
only when it was given (``expert_contracts.in_force_q``). Until then the
assignment exists, can be revoked, but gives no access. A conflict of
interest recorded later stops it the same way, until it is dismissed or
waived; a recusal revokes it. So does a contract unsigned or deleted, until
a signed one covers the round again.

One person holds at most one evaluator role on a proposal.
"""

import logging

from django.db import transaction
from django.db.models import BooleanField, Exists, ExpressionWrapper, OuterRef, Q
from django.utils import timezone
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import get_users, has_user
from waldur_mastermind.proposal import (
    call_team,
    coi_declarations,
    coi_detection,
    expert_availability,
    expert_contracts,
    models,
    panels,
    reviewer_standing,
)
from waldur_mastermind.proposal.enums import (
    COIDetectionMethods,
    COIStatuses,
    ContributorSources,
    PickApprovalStates,
    ProposalRoleEligibility,
    ProposalStates,
    ResponsibleRoles,
    StepKinds,
    WorkflowStepInstanceStatuses,
    parse_contributor_source,
)
from waldur_mastermind.proposal.settings_groups import ReviewerSettings

# How a step or a contribution names a role in configuration strings:
# ``proposal_role:<pk or uuid>``.
ROLE_REF_PREFIX = "proposal_role:"

ELIGIBILITY_TO_CALL_ROLE = {
    ProposalRoleEligibility.CALL_MANAGER: RoleEnum.CALL_MANAGER,
    ProposalRoleEligibility.CALL_REVIEWER: RoleEnum.CALL_REVIEWER,
    ProposalRoleEligibility.CALL_PANEL_MEMBER: RoleEnum.CALL_PANEL_MEMBER,
}

# A recorded conflict stops an assignment until it is dismissed or waived.
BLOCKING_COI_STATUSES = (COIStatuses.PENDING, COIStatuses.RECUSED)

# Proposals in these states are settled: nobody is assigned to evaluate them.
CLOSED_PROPOSAL_STATES = (
    ProposalStates.DRAFT,
    ProposalStates.CANCELED,
    ProposalStates.REJECTED,
    ProposalStates.ACCEPTED,
)

logger = logging.getLogger(__name__)


# -- resolving --------------------------------------------------------------


def resolve_role(call, role_ref):
    """The role of ``call`` that ``role_ref`` names, or None.

    ``role_ref`` is a ``CallProposalRole``, its pk, its uuid, its key or a
    ``proposal_role:<pk or uuid>`` string. None names no role.
    """
    if role_ref is None:
        return None
    roles = models.CallProposalRole.objects.filter(call=call)
    if isinstance(role_ref, models.CallProposalRole):
        return role_ref if role_ref.call_id == call.pk else None
    if isinstance(role_ref, int):
        return roles.filter(pk=role_ref).first()
    ref = str(role_ref)
    if ref.startswith(ROLE_REF_PREFIX):
        ref = ref[len(ROLE_REF_PREFIX) :]
        if ref.isdigit():
            return roles.filter(pk=int(ref)).first()
    if len(ref.replace("-", "")) == 32:
        try:
            role = roles.filter(uuid=ref).first()
        except (ValueError, TypeError):
            role = None
        if role is not None:
            return role
    return roles.filter(key=ref).first()


def _standing_conflict():
    return models.ConflictOfInterest.objects.filter(
        user_id=OuterRef("user_id"),
        proposal_id=OuterRef("proposal_id"),
        status__in=BLOCKING_COI_STATUSES,
    )


def with_standing_conflict(assignments):
    """``assignments`` annotated with ``has_standing_conflict``: whether a
    conflict of interest stands between the holder and the proposal."""
    return assignments.annotate(has_standing_conflict=Exists(_standing_conflict()))


def _held(assignments):
    """Assignments their holder holds, given the role now or once they
    confirm having no conflict of interest.

    Not revoked, not a pick still waiting for a call manager's approval,
    with no conflict of interest standing between the holder and the
    proposal -- whenever it was recorded -- and not while the holder is on
    the applicant team: joining it is a conflict of its own (see
    ``revoke_on_joining_team``).
    """
    return (
        assignments.filter(revoked_at__isnull=True)
        .exclude(approval_state=PickApprovalStates.PROPOSED)
        .exclude(Exists(_standing_conflict()))
        .exclude(on_applicant_team_expression())
    )


def _contract_in_force():
    """On an assignment: its call requires no expert contract, or a signed
    one of the holder's covers the proposal's round."""
    return expert_contracts.in_force_q(OuterRef("user_id"), "proposal__round")


def with_expert_contract_state(assignments):
    """``assignments`` annotated with ``awaits_expert_contract_annotated``:
    not revoked, on a call requiring an expert contract, and none signed of
    the holder's covers the proposal's round -- one query for a list."""
    return assignments.annotate(
        awaits_expert_contract_annotated=ExpressionWrapper(
            Q(revoked_at__isnull=True) & ~_contract_in_force(),
            output_field=BooleanField(),
        )
    )


def awaits_expert_contract(assignment) -> bool:
    """Whether ``assignment`` gives nothing for want of its holder's signed
    expert contract (``with_expert_contract_state`` for one)."""
    annotated = getattr(assignment, "awaits_expert_contract_annotated", None)
    if annotated is not None:
        return annotated
    if assignment.revoked_at is not None:
        return False
    proposal = assignment.proposal
    return not expert_contracts.is_in_force(
        assignment.user, proposal.round.call, proposal.round
    )


def _effective(assignments):
    """Assignments that give their holder the role right now: held,
    confirmed when confirmation was asked for, and under a signed expert
    contract on a call requiring one."""
    return (
        _held(assignments)
        .filter(Q(coi_confirmation_required=False) | Q(coi_confirmed_at__isnull=False))
        .filter(_contract_in_force())
    )


def evaluator_form_q():
    """A ``Q`` on contributions: the completer's form of a step an evaluator
    role completes and nobody contributes to, filled by someone who was
    assigned that role on the proposal -- revoked or not. Theirs through the
    role; a form someone overseeing the call filled in is not."""
    step = "proposal_step__call_step__"
    return Q(
        **{
            f"{step}contributor_source__in": ("", ContributorSources.NONE),
            f"{step}completer": ResponsibleRoles.PROPOSAL_ROLE,
        }
    ) & Q(
        Exists(
            models.ProposalRoleAssignment.objects.filter(
                proposal_id=OuterRef("proposal_step__proposal_id"),
                user_id=OuterRef("contributor_id"),
                role_id=OuterRef(f"{step}completer_proposal_role_id"),
            )
        )
    )


def held_by(user):
    """The assignments ``user`` holds, including those still waiting for
    their conflict-of-interest confirmation -- confirming is what the holder
    comes for -- or for their expert contract, but none that a recorded
    conflict or the applicant team blocks."""
    return _held(models.ProposalRoleAssignment.objects.filter(user=user))


def held_on_call(call):
    """The assignments held on the proposals of ``call``, as ``held_by``
    counts them for their holder."""
    return _held(
        models.ProposalRoleAssignment.objects.filter(proposal__round__call=call)
    )


def active_assignments(proposal, role_ref=None):
    """The proposal's assignments not revoked, of one role or of all.

    Includes those still waiting for their holder's conflict-of-interest
    confirmation: these count against ``max_holders`` and for the step gate,
    but give no access until confirmed. Includes picks waiting for a call
    manager's approval too: these count against ``max_holders``, hold the
    person's place on the proposal and keep the step waiting.
    """
    assignments = models.ProposalRoleAssignment.objects.filter(
        proposal=proposal, revoked_at__isnull=True
    )
    if role_ref is not None:
        role = resolve_role(proposal.round.call, role_ref)
        if role is None:
            return assignments.none()
        assignments = assignments.filter(role=role)
    return assignments


def assignment_history(proposal):
    """Every assignment of the proposal, revoked ones included."""
    return models.ProposalRoleAssignment.objects.filter(proposal=proposal)


def proposal_role_holders(proposal, role_ref=None, lead_only=False):
    """Users holding ``role_ref`` (or any evaluator role) on ``proposal``.

    The one resolver for "who holds this role here": step completers, step
    contributors, notification recipients and read access all use it. An
    unknown role resolves to nobody. ``lead_only`` keeps the lead alone,
    on the same terms as any holder: not revoked, no conflict standing.
    """
    if role_ref is not None:
        role = resolve_role(proposal.round.call, role_ref)
        if role is None:
            return User.objects.none()
        assignments = models.ProposalRoleAssignment.objects.filter(
            proposal=proposal, role=role
        )
    else:
        assignments = models.ProposalRoleAssignment.objects.filter(proposal=proposal)
    if lead_only:
        assignments = assignments.filter(is_lead=True)
    return User.objects.filter(
        id__in=_effective(assignments).values_list("user_id", flat=True)
    )


def role_holder_ids(call, proposal_ids, role_ref, lead_only=False) -> set[int]:
    """``proposal_role_holders`` of one role of ``call`` over several of its
    proposals at once: the ids of whoever holds it on any of them, on the
    same terms. Two queries however many proposals."""
    role = resolve_role(call, role_ref)
    if role is None or not proposal_ids:
        return set()
    assignments = models.ProposalRoleAssignment.objects.filter(
        proposal_id__in=proposal_ids, role=role
    )
    if lead_only:
        assignments = assignments.filter(is_lead=True)
    return set(_effective(assignments).values_list("user_id", flat=True))


def holds_role(user, proposal, role_ref=None) -> bool:
    if user is None or user.is_anonymous:
        return False
    return proposal_role_holders(proposal, role_ref).filter(pk=user.pk).exists()


def completer_is_lead_only(call_step) -> bool:
    """Whether only the lead of the step's evaluator role completes it.

    A lead-only step completed by the very role whose lead contributes to it
    -- the lead rapporteur writing and completing the consolidated report --
    is the lead's to complete, and to reject the proposal at. The role's
    other holders still work on it, reading what it reads.
    """
    if not call_step.contributors_lead_only:
        return False
    contributing = resolve_role(call_step.call, call_step.contributor_source)
    return lead_only_completion(
        call_step.contributors_lead_only,
        call_step.completer,
        call_step.completer_proposal_role_id,
        contributing.pk if contributing is not None else None,
    )


def lead_only_completion(
    contributors_lead_only, completer, completer_role, contributing_role
) -> bool:
    """``completer_is_lead_only`` from the step's configuration alone.

    ``completer_role`` and ``contributing_role`` name the evaluator roles
    completing and contributing to the step in one vocabulary -- both ids,
    or both keys as a call document has them.
    """
    return bool(
        contributors_lead_only
        and completer == ResponsibleRoles.PROPOSAL_ROLE
        and completer_role is not None
        and contributing_role is not None
        and completer_role == contributing_role
    )


def step_completers(proposal, call_step):
    """Users completing ``call_step`` on ``proposal`` through its evaluator
    role: the role's holders, or its lead alone when
    ``completer_is_lead_only``. Nobody for a step another role completes.

    The one answer for who acts on such a step, and who is told it awaits
    them, so the two never differ.
    """
    if (
        call_step.completer != ResponsibleRoles.PROPOSAL_ROLE
        or call_step.completer_proposal_role_id is None
    ):
        return User.objects.none()
    return proposal_role_holders(
        proposal,
        call_step.completer_proposal_role_id,
        lead_only=completer_is_lead_only(call_step),
    )


def completes_step(user, proposal, call_step) -> bool:
    """Whether ``user`` is one of ``step_completers``."""
    if user is None or user.is_anonymous:
        return False
    return step_completers(proposal, call_step).filter(pk=user.pk).exists()


def proposals_held_by(user):
    """Ids of the proposals ``user`` holds an evaluator role on.

    ``proposal_role_holders`` across every proposal at once, for querysets.
    """
    if user is None or user.is_anonymous:
        return models.ProposalRoleAssignment.objects.none().values_list(
            "proposal_id", flat=True
        )
    return (
        _effective(models.ProposalRoleAssignment.objects.filter(user=user))
        .order_by()
        .values_list("proposal_id", flat=True)
    )


def roles_held_by(user, lead_only=False):
    """``(proposal id, role id)`` of the evaluator roles ``user`` holds now.

    ``holds_role`` across every proposal at once; ``lead_only`` keeps those
    the user leads, as ``proposal_role_holders`` does.
    """
    if user is None or user.is_anonymous:
        return set()
    assignments = models.ProposalRoleAssignment.objects.filter(user=user)
    if lead_only:
        assignments = assignments.filter(is_lead=True)
    return set(_effective(assignments).order_by().values_list("proposal_id", "role_id"))


def assignments_of(user):
    """Every assignment ``user`` was given, revoked ones included."""
    return models.ProposalRoleAssignment.objects.filter(user=user)


def all_assignments():
    """Every assignment on every proposal, revoked ones included -- for
    listings that narrow it down to what the viewer may see."""
    return models.ProposalRoleAssignment.objects.all()


def get_assignment(assignment_uuid):
    """The assignment with ``assignment_uuid``, revoked or not, or None."""
    return all_assignments().filter(uuid=assignment_uuid).first()


def role_is_assigned(role) -> bool:
    """Whether ``role`` was ever assigned on a proposal, revoked ones
    included: such a role is history and cannot be deleted."""
    return models.ProposalRoleAssignment.objects.filter(role=role).exists()


# -- eligibility and conflicts -----------------------------------------------


def eligible_users(role, proposal=None):
    """Users who may hold ``role`` by its ``eligible_from``, on ``proposal``
    when given.

    The reviewers of a proposal are the reviewers of its round who
    submitted a review of it -- any of them when the proposal skipped its
    reviews; without a proposal, the call's reviewers. A
    call role is held for the proposal's round (``call_team``); without a
    proposal, on the call or any of its rounds. A role held through the
    proposal's panel is for its chair or its members; without a proposal, or
    for one with no panel, for nobody.
    """
    if panels.is_panel_based(role):
        return panels.eligible_users(role, proposal)
    call_round = proposal.round if proposal is not None else None
    if role.eligible_from == ProposalRoleEligibility.PROPOSAL_REVIEWERS:
        users = call_team.role_holders(
            role.call, RoleEnum.CALL_REVIEWER, call_round
        ).filter(is_active=True)
        if proposal is None or _reviews_skipped(proposal):
            return users
        return users.filter(
            id__in=models.Review.objects.filter(
                proposal=proposal, state=models.Review.States.SUBMITTED
            ).values_list("reviewer_id", flat=True)
        )
    call_role = ELIGIBILITY_TO_CALL_ROLE.get(role.eligible_from)
    if call_role is not None:
        return call_team.role_holders(role.call, call_role, call_round).filter(
            is_active=True
        )
    if role.eligible_from == ProposalRoleEligibility.ANY_USER:
        return User.objects.filter(is_active=True)
    return User.objects.none()


def _reviews_skipped(proposal) -> bool:
    """Whether the proposal skipped every step its reviewers would have
    reviewed it on, by their run condition: a role for one of them is then
    for any reviewer of its round."""
    steps = list(
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal=proposal,
            run__isnull=True,
            call_step__contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
        ).values_list("status", "completed_at")
    )
    return (
        all(status == WorkflowStepInstanceStatuses.SKIPPED for status, _ in steps)
        # A step skipped as disabled never ended.
        and any(ended for _, ended in steps)
    )


def is_eligible(user, role, proposal=None) -> bool:
    return eligible_users(role, proposal).filter(pk=user.pk).exists()


def depends_on_proposal(role) -> bool:
    """Whether who may hold ``role`` is known only per proposal."""
    return (
        role.eligible_from == ProposalRoleEligibility.PROPOSAL_REVIEWERS
        or panels.is_panel_based(role)
    )


# -- the applicant team --------------------------------------------------------
#
# The applicant team is the proposal's team as it stands: everyone holding an
# active role on the proposal (its managers, administrators and members). The
# author is on it only while they still hold one of those roles -- removed
# from the team, they are nobody to the proposal. Nothing grants access
# through ``created_by``.


def is_on_applicant_team(user, proposal) -> bool:
    """Whether ``user`` is on the proposal's team now."""
    if user is None or user.is_anonymous:
        return False
    return has_user(proposal, user)


def answers_for_applicant(user, instance) -> bool:
    """Whether ``user`` completing ``instance`` answers the applicant's own
    step in their place: a step the applicant completes, by someone off
    the applicant team. A step of the applicant's kind that the call gives
    its own team to complete is theirs to complete, not an answer for the
    applicant."""
    call_step = instance.call_step
    return (
        call_step.kind == StepKinds.APPLICANT_ACTION
        and call_step.completer == ResponsibleRoles.APPLICANT
        and not is_on_applicant_team(user, instance.proposal)
    )


def applicant_team_user_ids(proposal) -> set[int]:
    """Ids of everyone on the proposal's team now."""
    return set(get_users(proposal).values_list("id", flat=True))


def applicant_team_proposal_ids(user):
    """Ids of the proposals ``user`` is on the team of, for querysets."""
    return (
        UserRole.objects.filter(
            user=user,
            is_active=True,
            content_type__app_label="proposal",
            content_type__model="proposal",
        )
        .order_by()
        .values_list("object_id", flat=True)
    )


def on_applicant_team_expression(proposal_ref="proposal_id", user_ref="user_id"):
    """``Exists`` over a team role held by the row's user on the row's
    proposal, both named by the outer query's fields."""
    return Exists(
        UserRole.objects.filter(
            # Matched by natural key rather than a ContentType lookup, so
            # building the queryset touches no database.
            content_type__app_label="proposal",
            content_type__model="proposal",
            object_id=OuterRef(proposal_ref),
            user_id=OuterRef(user_ref),
            is_active=True,
        )
    )


def has_reviewer_profile(user) -> bool:
    return models.ReviewerProfile.objects.filter(user=user).exists()


def recorded_conflicts(user, proposal):
    """Conflicts of interest recorded between ``user`` and ``proposal`` that
    still stand, with or without a reviewer profile."""
    return models.ConflictOfInterest.objects.filter(
        user=user,
        proposal=proposal,
        status__in=BLOCKING_COI_STATUSES,
    )


def users_with_recorded_conflicts(proposal):
    return set(
        models.ConflictOfInterest.objects.filter(
            proposal=proposal, status__in=BLOCKING_COI_STATUSES
        ).values_list("user_id", flat=True)
    )


def standing_conflicts_by_user(proposal, user_ids) -> dict:
    """``{user id: conflict}``: the latest conflict of interest standing
    between each of ``user_ids`` and ``proposal``, for those with one. One
    query however many users."""
    conflicts: dict = {}
    for conflict in (
        models.ConflictOfInterest.objects.filter(
            proposal=proposal,
            user_id__in=user_ids,
            status__in=BLOCKING_COI_STATUSES,
        )
        .only("id", "user_id", "coi_type", "evidence_description", "detected_at")
        .order_by("user_id", "-detected_at", "-id")
    ):
        conflicts.setdefault(conflict.user_id, conflict)
    return conflicts


def conflict_refusal(conflict) -> str:
    """Why its person is not assigned for the recorded ``conflict``: its
    type and its evidence, as the call's managers read them in its
    record."""
    reason = (conflict.evidence_description or "").strip().rstrip(".")
    message = (
        "A conflict of interest is recorded for this user and proposal "
        f"({conflict.get_coi_type_display().lower()})"
    )
    return f"{message}: {reason}." if reason else f"{message}."


def detect_conflicts(
    proposal, role, user, *, triggered_by=None, discloses_conflicts=True
):
    """Run automatic conflict-of-interest detection between ``user`` and
    ``proposal`` before ``user`` is assigned ``role`` on it, recording what
    it finds as pending -- which ``assign`` then refuses, with its reason.
    Returns the conflicts recorded now.

    Call it before, and outside, the transaction ``assign`` runs in: the
    refusal rolls that back, and the conflict it was refused for must stay
    on record for the call's managers to dismiss, waive or recuse. Once they
    dismiss or waive it, detecting again records nothing
    (``coi_detection.record_conflicts_for_pair``), so the assignment goes
    through.

    Nothing for a user without a reviewer profile -- there is nothing to
    compare them with: they are assigned on their own declaration
    (``coi_declaration_only``) -- nor for a proposal not open to evaluators,
    a user who may not hold the role or is on the applicant team, all
    refused anyway, nor while the platform turns automated detection off.
    Nor for a role any user may hold, asked for by someone who may not read
    who is conflicted with the proposal (``discloses_conflicts``, a step's
    completer, say): whether naming anyone at all is refused would tell them
    what that person's reviewer profile says. A conflict on record still
    refuses them.

    ``triggered_by`` is who asked, None for the workflow. A detection that
    fails is logged and records nothing: the assignment is checked against
    what is on record, as before.
    """
    if not ReviewerSettings.load().coi_detection_enabled:
        return []
    if proposal.state in CLOSED_PROPOSAL_STATES:
        return []
    if (
        role.eligible_from == ProposalRoleEligibility.ANY_USER
        and not discloses_conflicts
    ):
        return []
    profile = (
        models.ReviewerProfile.objects.filter(user=user).select_related("user").first()
    )
    if profile is None:
        return []
    if is_on_applicant_team(user, proposal) or not is_eligible(user, role, proposal):
        return []
    requested_by = triggered_by.uuid.hex if triggered_by else "the workflow"
    try:
        # A savepoint: a detector failing on a query leaves the caller's
        # transaction -- the step starting, say -- usable.
        with transaction.atomic():
            conflicts = coi_detection.record_conflicts_for_pair(
                profile,
                proposal,
                models.CallCOIConfiguration.objects.filter(
                    call_id=proposal.round.call_id
                ).first(),
            )
    except Exception:
        logger.exception(
            "Conflict-of-interest detection failed between user %s and "
            "proposal %s before assigning the role %s, asked by %s",
            user.uuid.hex,
            proposal.uuid.hex,
            role.key,
            requested_by,
        )
        return []
    for conflict in conflicts:
        logger.info(
            "Conflict of interest %s (%s) detected between user %s and "
            "proposal %s before assigning the role %s, asked by %s",
            conflict.uuid.hex,
            conflict.coi_type,
            user.uuid.hex,
            proposal.uuid.hex,
            role.key,
            requested_by,
        )
    return conflicts


# -- the assignment step -----------------------------------------------------


def coi_confirmation_required(role, assigned_in=None) -> bool:
    """Whether a new holder of ``role`` confirms having no conflict first.

    The step the holder is assigned in decides; outside a step, any enabled
    assignment step of the call for the role that asks for it does.
    """
    if assigned_in is not None:
        return assigned_in.call_step.requires_coi_confirmation
    return models.CallWorkflowStep.objects.filter(
        call_id=role.call_id,
        kind=StepKinds.ASSIGNMENT,
        assigns_roles=role,
        is_enabled=True,
        requires_coi_confirmation=True,
    ).exists()


def active_assignment_step(proposal, role=None):
    """The proposal's active assignment step (assigning ``role`` among its
    roles, when given), else None. Of several steps running at once, the
    first such."""
    instances = (
        proposal.workflow_step_instances.filter(
            status=WorkflowStepInstanceStatuses.ACTIVE,
            call_step__kind=StepKinds.ASSIGNMENT,
        )
        .select_related("call_step")
        .order_by("order", "id")
    )
    for instance in instances:
        roles = instance.call_step.assigns_roles.all()
        if role is not None:
            roles = roles.filter(pk=role.pk)
        if roles.exists():
            return instance
    return None


def active_instances_of_kind(proposal, kind):
    """The proposal's active step instances of ``kind``, in path order."""
    return (
        proposal.workflow_step_instances.filter(
            status=WorkflowStepInstanceStatuses.ACTIVE, call_step__kind=kind
        )
        .select_related("call_step", "proposal")
        .order_by("order", "id")
    )


def holder_blocked_by(assignment) -> str:
    """Why the holder of ``assignment`` cannot work on the proposal yet, as
    the end of a sentence naming them, with what to do about it.

    ``assignment`` is annotated by ``with_standing_conflict`` (and, to spare
    a query, ``with_expert_contract_state``). A conflict recorded against the
    holder stops them until it is dismissed or waived: the way forward is to
    replace them. A holder waiting for the expert contract the call requires
    waits for its signature to be recorded. A holder who has not confirmed
    having no conflict only has to confirm.
    """
    if assignment.has_standing_conflict:
        return (
            "has a recorded conflict of interest with this proposal: replace "
            "them, or dismiss or waive the conflict."
        )
    if awaits_expert_contract(assignment):
        return (
            "has no signed expert contract for this round: record its "
            "signature, or replace them."
        )
    if assignment.coi_confirmation_required and not assignment.coi_confirmed_at:
        return "has not yet confirmed having no conflict of interest."
    return "cannot work on this proposal now."


def missing_lead(proposal, call_step) -> str | None:
    """Why a step only the lead contributes to waits, or None when it need
    not: the evaluator role it names has no lead able to contribute."""
    if not call_step.contributors_lead_only:
        return None
    role = resolve_role(proposal.round.call, call_step.contributor_source)
    if role is None:
        return None
    if proposal_role_holders(proposal, role, lead_only=True).exists():
        return None
    lead = (
        with_expert_contract_state(
            with_standing_conflict(active_assignments(proposal, role))
        )
        .filter(is_lead=True)
        .first()
    )
    if lead is not None:
        return f"The lead of the role '{role.name}' {holder_blocked_by(lead)}"
    return (
        f"Only the lead of the role '{role.name}' contributes to this step; "
        "mark one holder as the lead."
    )


def missing_holders(proposal, call_step, reads_as_manager=False) -> str | None:
    """Why an assignment step cannot complete yet, or None when it can.

    Each of the step's roles needs at least ``min_holders`` holders and, when
    it has a lead, the lead marked.

    That no reviewer has submitted a review of the proposal yet, which holds
    back a role for its reviewers, is the call managers' alone
    (``reads_as_manager``, ``permissions.user_reads_as_call_manager``): it
    tells how the reviewers' work stands. Others read the holders missing.
    """
    if call_step.kind != StepKinds.ASSIGNMENT:
        return None
    for role in call_step.assigns_roles.all():
        assignments = active_assignments(proposal, role)
        proposed = assignments.filter(approval_state=PickApprovalStates.PROPOSED)
        if (waiting := proposed.count()) > 0:
            return (
                f"{waiting} {'pick' if waiting == 1 else 'picks'} for the role "
                f"'{role.name}' {'awaits' if waiting == 1 else 'await'} a call "
                "manager's approval."
            )
        # A holder waiting for their expert contract holds the role in name
        # only: they do not count until it is signed (#1620).
        in_force = assignments.filter(_contract_in_force())
        count = in_force.count()
        waiting = assignments.count() - count
        if count < role.min_holders and waiting:
            return (
                f"{count} of {role.min_holders} required holders of the role "
                f"'{role.name}' are in effect: {waiting} "
                f"{'waits' if waiting == 1 else 'wait'} for a signed expert "
                "contract."
            )
        if count < role.min_holders and panels.is_panel_based(role):
            reason = _panel_staffing_gap(proposal, role)
            if reason:
                return reason
        if (
            reads_as_manager
            and count < role.min_holders
            and depends_on_proposal(role)
            and not eligible_users(role, proposal).exists()
        ):
            return (
                f"The role '{role.name}' is for the reviewers of the proposal, "
                "and no reviewer has submitted a review of it yet."
            )
        if count < role.min_holders:
            return (
                f"{count} of {role.min_holders} required holders of the role "
                f"'{role.name}' are assigned."
            )
        if role.allows_lead and not in_force.filter(is_lead=True).exists():
            if assignments.filter(is_lead=True).exists():
                return (
                    f"The lead of the role '{role.name}' waits for a signed "
                    "expert contract."
                )
            return f"Mark one holder of the role '{role.name}' as the lead."
    return None


def _panel_staffing_gap(proposal, role) -> str | None:
    """Why the proposal's panel cannot give ``role`` the holders it needs,
    with what to do about it, or None when it can."""
    panel = panels.panel_of(proposal)
    if panel is None:
        return (
            f"The role '{role.name}' is held through the proposal's panel, and "
            "the proposal has none: set its panel."
        )
    available = eligible_users(role, proposal).exclude(
        id__in=applicant_team_user_ids(proposal)
    )
    available = available.exclude(id__in=users_with_recorded_conflicts(proposal))
    available = expert_availability.narrow(role, available, proposal.round)
    if role.eligible_from == ProposalRoleEligibility.PANEL_CHAIR:
        if panels.chair_of_panel(panel, proposal.round) is None:
            return (
                f"The panel '{panel.name}' has no chair for the proposal's "
                "round: set its chair, or move the proposal to another panel."
            )
        if not available.exists() and not active_assignments(proposal, role).exists():
            return (
                f"The chair of the panel '{panel.name}' cannot take this "
                "proposal (a conflict of interest, or the applicant team): move "
                "the proposal to another panel, or change the panel's chair."
            )
        return None
    held = active_assignments(proposal, role).values_list("user_id", flat=True)
    if available.exclude(id__in=held).count() + held.count() < role.min_holders:
        if expert_availability.applies_to(role):
            return (
                f"The panel '{panel.name}' has too few members available for "
                f"the round and able to take this proposal for the "
                f"{role.min_holders} required holders of the role "
                f"'{role.name}': mark more members available, add members to "
                "the panel, or move the proposal to another panel."
            )
        return (
            f"The panel '{panel.name}' has too few members able to take this "
            f"proposal for the {role.min_holders} required holders of the role "
            f"'{role.name}': add members to the panel, or move the proposal to "
            "another panel."
        )
    return None


# -- changing holders --------------------------------------------------------


def lock_role_holders(proposal, role):
    """Lock the proposal, then ``role``, before its holders change: they are
    counted against max_holders and the lead is moved between them, so two
    changes at once would both see room for one more, and a step completing
    meanwhile would count holders about to go. The proposal first, as every
    step action takes it. Returns the proposal as locked."""
    locked = models.Proposal.objects.select_for_update(of=("self",)).get(pk=proposal.pk)
    models.CallProposalRole.objects.select_for_update().filter(pk=role.pk).first()
    return locked


@transaction.atomic
def assign(
    proposal,
    role,
    user,
    *,
    assigned_by,
    assigned_in=None,
    is_lead=False,
    discloses_conflicts=True,
    proposed=False,
):
    """Make ``user`` a holder of ``role`` on ``proposal``.

    Refused with a ``ValidationError`` for a role of another call, a draft or
    settled proposal, someone on the applicant team, an ineligible user, an
    expert not available for the proposal's round where the role asks for
    it, a user with a recorded conflict of interest, one holder too many, a
    lead the role does not have, or someone already holding an evaluator
    role on the proposal. A lead replaces the previous one.

    A ``proposed`` pick waits for a call manager's approval
    (``approve_pick``): until then it holds its place among the holders and
    gives nothing.

    Without ``discloses_conflicts`` -- for whoever may not read who is
    conflicted with the proposal -- a recorded conflict is refused as an
    ineligible user is, so the refusal does not tell one from the other;
    else with the conflict's type and evidence. For a role filled from the
    call's people, the candidate list (``role_assignment_candidates``) does
    tell the assigner which eligible candidates a recorded conflict rules
    out -- without its type or evidence; for a role any user may hold it
    does not.

    A conflict is refused only once recorded: the caller runs
    ``detect_conflicts`` first, outside this transaction, so that one
    detected for this very assignment is recorded and stays on record.
    """
    if role.call_id != proposal.round.call_id:
        raise serializers.ValidationError({"role": "The role belongs to another call."})
    if proposal.state == ProposalStates.DRAFT:
        raise serializers.ValidationError(
            "Evaluators are assigned once the proposal is submitted."
        )
    if proposal.state in CLOSED_PROPOSAL_STATES:
        raise serializers.ValidationError(
            f"The proposal is {proposal.get_state_display().lower()}; "
            "evaluators are no longer assigned."
        )
    lock_role_holders(proposal, role)
    if is_on_applicant_team(user, proposal):
        raise serializers.ValidationError(
            {"user": "A member of the applicant team cannot evaluate the proposal."}
        )
    # A reviewer the operator has suspended or blocked takes on no evaluation.
    standing_error = reviewer_standing.standing_error(user)
    if standing_error:
        raise serializers.ValidationError({"user": standing_error})
    # Someone the call requires a signed expert contract of, without one, is
    # assigned all the same: the role waits for the contract, giving nothing
    # until it is signed (``expert_activation``).
    if not discloses_conflicts and (
        not is_eligible(user, role, proposal)
        or recorded_conflicts(user, proposal).exists()
    ):
        # True either way, and the same either way: nothing tells a
        # conflict from not being eligible.
        raise serializers.ValidationError(
            {"user": f"The user may not hold the role '{role.name}' on this proposal."}
        )
    if not is_eligible(user, role, proposal):
        raise serializers.ValidationError(
            {
                "user": (
                    f"The user may not hold the role '{role.name}': it is for "
                    f"{role.get_eligible_from_display().lower()}."
                )
            }
        )
    conflict = (
        recorded_conflicts(user, proposal).order_by("-detected_at", "-id").first()
    )
    if conflict is not None:
        raise serializers.ValidationError({"user": conflict_refusal(conflict)})
    expert_availability.check_available(user, role, proposal.round)
    held = active_assignments(proposal).filter(user=user).select_related("role")
    held = held.first()
    if held is not None:
        if held.role_id == role.pk:
            message = f"The user already holds the role '{role.name}'."
        else:
            message = (
                f"The user already holds the role '{held.role.name}' on this "
                "proposal; one person holds one evaluator role per proposal."
            )
        raise serializers.ValidationError({"user": message})
    assignments = active_assignments(proposal, role)
    if role.max_holders is not None and assignments.count() >= role.max_holders:
        raise serializers.ValidationError(
            {
                "user": (
                    f"The role '{role.name}' already has its {role.max_holders} "
                    f"holder{'s' if role.max_holders != 1 else ''}."
                )
            }
        )
    if is_lead and not role.allows_lead:
        raise serializers.ValidationError(
            {"is_lead": f"The role '{role.name}' has no lead."}
        )
    if is_lead:
        assignments.filter(is_lead=True).update(is_lead=False)
    return models.ProposalRoleAssignment.objects.create(
        proposal=proposal,
        role=role,
        user=user,
        is_lead=is_lead,
        assigned_by=assigned_by,
        assigned_in=assigned_in,
        coi_confirmation_required=coi_confirmation_required(role, assigned_in),
        coi_declaration_only=not has_reviewer_profile(user),
        approval_state=(
            PickApprovalStates.PROPOSED if proposed else PickApprovalStates.NOT_REQUIRED
        ),
    )


@transaction.atomic
def revoke(assignment, revoked_by, reason=""):
    """Take the role away; the row stays as history, with ``reason`` when it
    was not taken away by hand. Under the role holders' lock, as assigning
    and moving the lead are."""
    lock_role_holders(assignment.proposal, assignment.role)
    assignment = models.ProposalRoleAssignment.objects.select_for_update().get(
        pk=assignment.pk
    )
    if assignment.revoked_at is not None:
        raise serializers.ValidationError("The assignment is already revoked.")
    assignment.revoked_at = timezone.now()
    assignment.revoked_by = revoked_by
    assignment.revoked_reason = reason
    assignment.is_lead = False
    assignment.save(
        update_fields=[
            "revoked_at",
            "revoked_by",
            "revoked_reason",
            "is_lead",
            "modified",
        ]
    )
    return assignment


def assign_panel_chairs(instance):
    """Assign the proposal's panel chair to each role of the assignment step
    ``instance`` held by the chair of the proposal's panel, as the step
    starts.

    For roles of at most one holder that have none yet. Through ``assign``,
    so the chair confirms having no conflict of interest before they gain
    access when the step asks for it, and a chair who may not take the
    proposal -- on its applicant team, a conflict on record -- is not
    assigned: the step then waits, and says why (``missing_holders``).
    Returns the assignments made.
    """
    call_step = instance.call_step
    if call_step.kind != StepKinds.ASSIGNMENT:
        return []
    proposal = instance.proposal
    chair = panels.chair_of(proposal)
    if chair is None:
        return []
    made = []
    for role in call_step.assigns_roles.filter(
        eligible_from=ProposalRoleEligibility.PANEL_CHAIR
    ):
        if role.max_holders is None or role.max_holders > 1:
            continue
        if active_assignments(proposal, role).exists():
            continue
        # Detected outside ``assign``'s savepoint, so that a conflict it is
        # refused for stays on record with the step starting. Recording one
        # here, mid-activation, is safe: it settles the chair's slots
        # (``handlers.settle_slots_on_conflict``), taking the proposal's and
        # the active steps' locks in this same transaction, and can complete
        # a step only from contributions already submitted -- the stage being
        # entered has none yet, its slots were made just now. Moving the
        # proposal to another panel records it as any conflict recorded
        # while steps run is, with the same effect.
        detect_conflicts(proposal, role, chair)
        try:
            assignment = assign(
                proposal, role, chair, assigned_by=None, assigned_in=instance
            )
        except serializers.ValidationError as error:
            # Not the refusal itself: it may quote a conflict's evidence.
            conflict = (
                recorded_conflicts(chair, proposal)
                .order_by("-detected_at", "-id")
                .first()
            )
            logger.info(
                "Panel chair %s not assigned as %s on proposal %s: %s",
                chair.uuid.hex,
                role.key,
                proposal.uuid.hex,
                f"conflict of interest {conflict.uuid.hex} ({conflict.coi_type})"
                if conflict is not None
                else error.detail,
            )
            continue
        made.append(assignment)
    return made


RECUSAL_REASON = "Recused for a conflict of interest."


def revoke_on_recusal(user, proposal, revoked_by):
    """Revoke ``user``'s evaluator roles on ``proposal`` once they recuse
    themselves from it for a conflict of interest. Returns the revoked
    assignments."""
    revoked = [
        revoke(assignment, revoked_by, reason=RECUSAL_REASON)
        for assignment in active_assignments(proposal).filter(user=user)
    ]
    for assignment in revoked:
        logger.info(
            "Evaluator role assignment %s on proposal %s revoked: the holder "
            "recused for a conflict of interest.",
            assignment.uuid.hex,
            proposal.uuid.hex,
        )
    return revoked


LOST_ELIGIBILITY_REASON = "No longer eligible for the role."


def revoke_no_longer_eligible(call, user_ids, revoked_by=None):
    """Revoke the evaluator roles of the people ``user_ids`` on ``call``'s
    proposals that they may no longer hold by the role's ``eligible_from``:
    they left the call role, or the panel, they held it through. A role open
    to any user is never lost this way. Returns the revoked assignments."""
    assignments = (
        models.ProposalRoleAssignment.objects.filter(
            proposal__round__call=call,
            user_id__in=user_ids,
            revoked_at__isnull=True,
        )
        .exclude(role__eligible_from=ProposalRoleEligibility.ANY_USER)
        .select_related("role__call", "proposal__panel", "user")
        .order_by("id")
    )
    revoked = []
    for assignment in assignments:
        if is_eligible(assignment.user, assignment.role, assignment.proposal):
            continue
        revoked.append(revoke(assignment, revoked_by, reason=LOST_ELIGIBILITY_REASON))
        logger.info(
            "Evaluator role assignment %s on proposal %s revoked: the holder "
            "is no longer eligible for the role.",
            assignment.uuid.hex,
            assignment.proposal.uuid.hex,
        )
    return revoked


JOINED_TEAM_REASON = "Joined the applicant team."


def revoke_on_joining_team(user, proposal, revoked_by):
    """Revoke ``user``'s evaluator roles on ``proposal`` once they join its
    applicant team: nobody evaluates a proposal they apply with. Returns the
    revoked assignments."""
    revoked = [
        revoke(assignment, revoked_by, reason=JOINED_TEAM_REASON)
        for assignment in active_assignments(proposal).filter(user=user)
    ]
    for assignment in revoked:
        logger.info(
            "Evaluator role assignment %s on proposal %s revoked: the holder "
            "joined the applicant team.",
            assignment.uuid.hex,
            proposal.uuid.hex,
        )
    return revoked


@transaction.atomic
def set_lead(assignment):
    """Mark the holder as the role's lead on the proposal, in place of any
    other."""
    lock_role_holders(assignment.proposal, assignment.role)
    assignment = models.ProposalRoleAssignment.objects.get(pk=assignment.pk)
    if assignment.revoked_at is not None:
        raise serializers.ValidationError("The assignment is revoked.")
    if not assignment.role.allows_lead:
        raise serializers.ValidationError(
            {"is_lead": f"The role '{assignment.role.name}' has no lead."}
        )
    active_assignments(assignment.proposal, assignment.role).filter(
        is_lead=True
    ).exclude(pk=assignment.pk).update(is_lead=False)
    assignment.is_lead = True
    assignment.save(update_fields=["is_lead", "modified"])
    return assignment


@transaction.atomic
def confirm_no_conflict(assignment):
    """The holder declares having no conflict of interest with the proposal,
    in the words of the declaration they were shown, which the assignment
    keeps (``coi_declarations``).

    Refused while a conflict is on record, and while the holder waits for
    the expert contract the call requires: they confirm once the proposal
    can open to them. A holder without a reviewer profile gives automatic
    conflict detection nothing to check, which the assignment records.
    """
    assignment = models.ProposalRoleAssignment.objects.select_for_update().get(
        pk=assignment.pk
    )
    if assignment.revoked_at is not None:
        raise serializers.ValidationError("The assignment is revoked.")
    if assignment.is_proposed:
        raise serializers.ValidationError(
            "The pick waits for a call manager's approval."
        )
    if assignment.coi_confirmed_at is not None:
        raise serializers.ValidationError("Already confirmed.")
    if recorded_conflicts(assignment.user, assignment.proposal).exists():
        raise serializers.ValidationError(
            "A conflict of interest is recorded for you and this proposal; "
            "ask the call manager to resolve it."
        )
    # The holder confirms once they can read what they confirm.
    if awaits_expert_contract(assignment):
        proposal = assignment.proposal
        raise serializers.ValidationError(
            expert_contracts.awaiting_message(proposal.round.call, proposal.round)
        )
    assignment.coi_confirmed_at = timezone.now()
    assignment.coi_declaration_text = coi_declarations.for_assignment(assignment)
    assignment.coi_declaration_only = not has_reviewer_profile(assignment.user)
    assignment.save(
        update_fields=[
            "coi_confirmed_at",
            "coi_declaration_text",
            "coi_declaration_only",
            "modified",
        ]
    )
    return assignment


# -- approving picks -------------------------------------------------------------

REJECTED_PICK_REASON = "Pick rejected by the call's managers."


def _lock_pick(assignment):
    assignment = models.ProposalRoleAssignment.objects.select_for_update().get(
        pk=assignment.pk
    )
    if not assignment.is_proposed:
        raise serializers.ValidationError(
            {"assignment_uuid": "The pick does not wait for an approval."}
        )
    return assignment


@transaction.atomic
def approve_pick(assignment, approved_by):
    """A call manager approves a proposed pick: it takes effect from now on,
    as a pick made by the call's managers would. Refused while a conflict of
    interest stands between the expert and the proposal: reject the pick, or
    settle the conflict first. The caller holds the role holders' lock."""
    assignment = _lock_pick(assignment)
    conflict = (
        recorded_conflicts(assignment.user, assignment.proposal)
        .order_by("-detected_at", "-id")
        .first()
    )
    if conflict is not None:
        # Only those overseeing the call approve: they read the conflict.
        raise serializers.ValidationError(
            {
                "assignment_uuid": (
                    f"{conflict_refusal(conflict)} Reject the pick, or dismiss "
                    "or waive the conflict first."
                )
            }
        )
    assignment.approval_state = PickApprovalStates.APPROVED
    assignment.approval_decided_by = approved_by
    assignment.approval_decided_at = timezone.now()
    assignment.save(
        update_fields=[
            "approval_state",
            "approval_decided_by",
            "approval_decided_at",
            "modified",
        ]
    )
    return assignment


@transaction.atomic
def reject_pick(assignment, rejected_by, reason):
    """A call manager rejects a proposed pick, saying why: it is revoked,
    and its maker -- the panel chair, say -- reads the reason and picks
    someone else. The caller holds the role holders' lock."""
    assignment = _lock_pick(assignment)
    now = timezone.now()
    assignment.approval_state = PickApprovalStates.REJECTED
    assignment.approval_decided_by = rejected_by
    assignment.approval_decided_at = now
    assignment.approval_reason = reason
    assignment.revoked_at = now
    assignment.revoked_by = rejected_by
    assignment.revoked_reason = REJECTED_PICK_REASON
    assignment.is_lead = False
    assignment.save(
        update_fields=[
            "approval_state",
            "approval_decided_by",
            "approval_decided_at",
            "approval_reason",
            "revoked_at",
            "revoked_by",
            "revoked_reason",
            "is_lead",
            "modified",
        ]
    )
    return assignment


# -- workload --------------------------------------------------------------------


def round_workload(role, call_round, user_ids=None) -> dict[int, dict[str, int]]:
    """How many proposals of ``call_round`` each person holds ``role`` on,
    picks waiting for approval included, as ``{user id: {"lead": n,
    "second": n}}``; ``user_ids`` narrows it to those. A holder not marked
    the lead counts as second."""
    assignments = models.ProposalRoleAssignment.objects.filter(
        role=role, proposal__round=call_round, revoked_at__isnull=True
    )
    if user_ids is not None:
        assignments = assignments.filter(user_id__in=user_ids)
    workload: dict[int, dict[str, int]] = {}
    for user_id, is_lead in assignments.values_list("user_id", "is_lead"):
        counts = workload.setdefault(user_id, {"lead": 0, "second": 0})
        counts["lead" if is_lead else "second"] += 1
    return workload


# -- checking a proposal for a conflict ----------------------------------------

# Applicant attributes the conflict check shows, as far as the call's
# applicant visibility config exposes them to its evaluators.
CONFLICT_CHECK_ATTRIBUTES = ("full_name", "organization", "affiliations")


def conflict_check(assignment):
    """What the holder of ``assignment`` reads to decide whether they have a
    conflict of interest with its proposal, before the proposal opens to
    them (``conflict_check_of_proposal``)."""
    proposal = assignment.proposal
    return conflict_check_of_proposal(
        proposal, conflict_check_fields(proposal.round.call)
    )


def conflict_check_fields(call) -> set[str]:
    """The applicant attributes ``call`` shows its evaluators to decide on a
    conflict of interest."""
    return set(
        models.CallApplicantVisibilityConfig.get_exposed_fields_for_call(call)
    ) & set(CONFLICT_CHECK_ATTRIBUTES)


def conflict_check_of_proposal(proposal, exposed):
    """What tells an evaluator whether they have a conflict of interest with
    ``proposal``: its title and summary, the ``exposed`` attributes of its
    applicant team (``conflict_check_fields``), and the offerings it
    requests."""
    team = [
        {attribute: getattr(member, attribute, None) for attribute in sorted(exposed)}
        for member in User.objects.filter(
            id__in=applicant_team_user_ids(proposal)
        ).order_by("first_name", "last_name", "id")
    ]
    offerings = sorted(
        set(
            proposal.requestedresource_set.values_list(
                "requested_offering__offering__name", flat=True
            )
        )
        - {None}
    )
    return {
        "proposal_name": proposal.name,
        "project_summary": proposal.project_summary,
        "applicants": team,
        "requested_offerings": offerings,
    }


@transaction.atomic
def report_conflict(assignment, coi_type, description, severity=None):
    """The holder reports a conflict of interest with the proposal: it is
    recorded as pending, which stops the role at once (``_effective``) and
    ends the slots it gave (``handlers.settle_slots_on_conflict``), until
    the call's managers settle it: recusing them revokes the role,
    dismissing or waiving it gives it back. Before or after they confirmed
    having none: a conflict may come to light later."""
    assignment = models.ProposalRoleAssignment.objects.select_for_update().get(
        pk=assignment.pk
    )
    if assignment.revoked_at is not None:
        raise serializers.ValidationError("The assignment is revoked.")
    proposal = assignment.proposal
    if recorded_conflicts(assignment.user, proposal).exists():
        raise serializers.ValidationError(
            "A conflict of interest is already recorded for you and this proposal."
        )
    return record_reported_conflict(
        assignment.user, proposal, coi_type, description, severity
    )


def record_reported_conflict(user, proposal, coi_type, description, severity=None):
    """Record the conflict of interest ``user`` reports having with
    ``proposal``, as pending; the severity is the call's for the type unless
    given."""
    call = proposal.round.call
    return models.ConflictOfInterest.objects.create(
        user=user,
        reviewer=models.ReviewerProfile.objects.filter(user=user).first(),
        call=call,
        proposal=proposal,
        coi_type=coi_type,
        severity=severity
        or coi_detection.default_severity(
            coi_type, models.CallCOIConfiguration.objects.filter(call=call).first()
        ),
        detection_method=COIDetectionMethods.SELF_DISCLOSED,
        evidence_description=description,
        status=COIStatuses.PENDING,
    )


# -- whether the call has enough people ------------------------------------------

# The people a call role names, singular and plural, as the Team tab lists them.
_POOL_NOUNS = {
    RoleEnum.CALL_MANAGER: ("call manager", "call managers"),
    RoleEnum.CALL_REVIEWER: ("reviewer", "reviewers"),
    RoleEnum.CALL_PANEL_MEMBER: ("panel member", "panel members"),
}

# A step's ``call_role:<role>`` contributor source, as the call role it names.
CONTRIBUTOR_CALL_ROLES = {
    "call_manager": RoleEnum.CALL_MANAGER,
    "reviewer": RoleEnum.CALL_REVIEWER,
    "panel_member": RoleEnum.CALL_PANEL_MEMBER,
}


def eligible_count(role):
    """How many people may hold ``role`` on the call now; None when anyone
    may. For a role held through the proposal's panel, how many may on the
    call's smallest panel."""
    if panels.is_panel_based(role):
        return panels.smallest_panel(role.call, role.eligible_from)[1]
    if role.eligible_from == ProposalRoleEligibility.ANY_USER or (
        depends_on_proposal(role)
    ):
        return None
    call_role = ELIGIBILITY_TO_CALL_ROLE.get(role.eligible_from)
    if call_role is not None:
        return call_team.fewest_holders(role.call, call_role)[1]
    return eligible_users(role).count()


def _call_role_shortfall(count, needed, role_name, what):
    if count >= needed:
        return None
    singular, plural = _POOL_NOUNS[role_name]
    have = (
        f"no {plural}"
        if count == 0
        else f"only {count} {singular if count == 1 else plural}"
    )
    return f"The call has {have}, but {what}: add {plural} in the call's Team tab."


def holders_shortfall(role, needed=None):
    """Why the call cannot staff ``role`` on a proposal -- fewer people may
    hold it than ``needed``, its minimum of holders by default -- or None."""
    needed = needed or role.min_holders or 0
    if panels.is_panel_based(role) and needed:
        return _panel_shortfall(role, needed)
    call_role = ELIGIBILITY_TO_CALL_ROLE.get(role.eligible_from)
    if call_role is None or not needed:
        return None
    return _call_role_shortfall(
        call_team.fewest_holders(role.call, call_role)[1],
        needed,
        call_role,
        f"each proposal needs {needed} "
        f"{'holder' if needed == 1 else 'holders'} of the role '{role.name}'",
    )


def _panel_shortfall(role, needed):
    """Why some panel of the call cannot staff ``role``, held through the
    proposal's panel, on its proposals, or None."""
    panel, count = panels.smallest_panel(role.call, role.eligible_from)
    if panel is None:
        return (
            f"The role '{role.name}' is held through the proposal's panel, but "
            "the call has no panels: add them in the call's Panels tab."
        )
    if count >= needed:
        return None
    if role.eligible_from == ProposalRoleEligibility.PANEL_CHAIR:
        return (
            f"The panel '{panel.name}' has no chair, but each of its proposals "
            f"needs its chair as the role '{role.name}': set one in the call's "
            "Panels tab."
        )
    have = (
        "no members"
        if count == 0
        else f"only {count} member{'s' if count != 1 else ''}"
    )
    return (
        f"The panel '{panel.name}' has {have}, but each proposal needs {needed} "
        f"{'holder' if needed == 1 else 'holders'} of the role '{role.name}': "
        "add members in the call's Panels tab."
    )


def contributors_shortfall(call_step):
    """Why the call cannot give the step the contributions it needs, or
    None: the evaluator role or the call role it takes them from has fewer
    people than its minimum."""
    try:
        source, parameter = parse_contributor_source(call_step.contributor_source)
    except ValueError:
        return None
    needed = call_step.min_contributions or 0
    if source == ContributorSources.PROPOSAL_ROLE:
        role = resolve_role(call_step.call, call_step.contributor_source)
        if role is None:
            return None
        return holders_shortfall(role, max(needed, role.min_holders or 0))
    if (
        source == ContributorSources.CALL_ROLE
        and parameter == ResponsibleRoles.PANEL_CHAIR
    ):
        call = call_step.call
        seated = call_team.fewest_chairs(call)[1]
        if seated >= needed:
            return None
        have = (
            "neither a panel chair nor a vice-chair"
            if not seated
            else "only one of a panel chair and a vice-chair"
        )
        return (
            f"The call has {have}, but the step needs {needed} "
            f"{'contribution' if needed == 1 else 'contributions'} from the "
            "panel chair and vice-chair: set them in the call's Team tab."
        )
    if source == ContributorSources.CALL_ROLE and needed:
        role_name = CONTRIBUTOR_CALL_ROLES[parameter]
        return _call_role_shortfall(
            call_team.fewest_holders(call_step.call, role_name)[1],
            needed,
            role_name,
            f"the step needs {needed} "
            f"{'contribution' if needed == 1 else 'contributions'}",
        )
    if source == ContributorSources.ASSIGNED_REVIEWERS and needed:
        # Only reviewers who may still be given reviews count, in the pool
        # of the round with the fewest on a call whose team is per round.
        accepted = call_team.fewest_in_pool(call_step.call)
        if accepted < needed:
            have = "no reviewer" if accepted == 0 else f"only {accepted}"
            return (
                f"The step needs {needed} reviews per proposal, but {have} "
                f"{'has' if accepted < 2 else 'have'} accepted to review for "
                "the call: invite more reviewers to the call's reviewer pool."
            )
    return None
