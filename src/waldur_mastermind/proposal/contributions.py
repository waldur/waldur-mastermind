"""Contributions: the unit of work inside a proposal's workflow step.

A call step says who contributes to it (``contributor_source``) and whether
it has one contribution per requested offering (``per_requested_offering``).
When the step starts, the slots known up front are created: one per
requested offering, or one per holder of an evaluator role. Reviewers get
theirs when they take a review on, and everybody else -- holders of a call
role, the offering managers of a step that is not split per offering, or
whoever completes a step without contributors -- the first time they open
the step's form.

The step's form is answered per contribution, in a checklist completion
scoped to the contribution, so the answers of one contributor, or of one
step, never mix with another's.
"""

import math
from collections import defaultdict
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import cast
from uuid import UUID

from django.contrib.contenttypes.models import ContentType
from django.db import IntegrityError, transaction
from django.db.models import (
    Avg,
    Count,
    Exists,
    F,
    Max,
    OuterRef,
    Prefetch,
    Q,
    prefetch_related_objects,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_core.checklist.enums import QuestionTypes
from waldur_core.core.models import User
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions import models as permissions_models
from waldur_core.permissions.enums import RoleEnum
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.proposal import (
    call_team,
    change_requests,
    coi_declarations,
    dry_run_context,
    evaluation_tracks,
    expert_contracts,
    models,
    proposal_roles,
    review_scale,
    round_reports,
    round_schedule,
)
from waldur_mastermind.proposal import permissions as proposal_permissions
from waldur_mastermind.proposal.enums import (
    CLOSED_CONTRIBUTION_STATUSES,
    NEGATIVE_CONTRIBUTION_OUTCOMES,
    OPEN_CONTRIBUTION_STATUSES,
    SCORE_SPREAD_ABOVE,
    SENT_TO_REVIEWER_BATCH_STATUSES,
    TRACKS,
    AssignmentItemStatuses,
    ChangeRequestParts,
    ChangeRequestResolutions,
    ContributionApprovalStatuses,
    ContributionOutcomes,
    ContributorSources,
    DelegationTargets,
    RequestedOfferingStates,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
    parse_contributor_source,
    parse_delegation_target,
)

Statuses = StepContributionStatuses

# Sources whose contributors are the holders of a role: someone who no
# longer holds it no longer fills its slots.
ROLE_SOURCES = (ContributorSources.PROPOSAL_ROLE, ContributorSources.CALL_ROLE)


def role_slot_q():
    """A ``Q`` on contributions: the person slots a role gives -- on a step
    of an evaluator role's or a call role's holders, or an evaluator's
    completer's form (``proposal_roles.evaluator_form_q``). Someone who no
    longer holds the role no longer fills them."""
    q = proposal_roles.evaluator_form_q()
    for source in ROLE_SOURCES:
        q |= Q(proposal_step__call_step__contributor_source__startswith=f"{source}:")
    return q


def contract_slot_q():
    """A ``Q`` on contributions: the person slots an expert contract decides
    (``expert_contracts``) -- on a step of an evaluator role's holders or of
    the panel's members or chair seat, and an evaluator's completer's form
    (``proposal_roles.evaluator_form_q``). Not a reviewer's or a call
    manager's."""
    step = "proposal_step__call_step__"
    return (
        proposal_roles.evaluator_form_q()
        | Q(
            **{
                f"{step}contributor_source__startswith": (
                    f"{ContributorSources.PROPOSAL_ROLE}:"
                )
            }
        )
        | Q(
            **{
                f"{step}contributor_source__in": (
                    f"{ContributorSources.CALL_ROLE}:{ResponsibleRoles.PANEL_MEMBER}",
                    f"{ContributorSources.CALL_ROLE}:{ResponsibleRoles.PANEL_CHAIR}",
                )
            }
        )
    )


# Completers whose role an expert contract decides, on a call requiring one.
_CONTRACT_GATED_COMPLETERS = (
    ResponsibleRoles.PANEL_MEMBER,
    ResponsibleRoles.PANEL_CHAIR,
    ResponsibleRoles.PROPOSAL_ROLE,
)


class ContributionError(ValueError):
    """The contribution cannot be acted on as asked."""


# =============================================================================
# Who contributes
# =============================================================================


def proposal_role_holders(proposal, role_ref, lead_only=False):
    """Users holding the evaluator role ``role_ref`` on ``proposal``.

    ``role_ref`` is the step's whole contributor source,
    ``proposal_role:<pk or uuid>``. Each holder gets a contribution of their
    own when the step starts, and may open its form. Resolved by the
    evaluator-roles resolver, so contributors are the active holders who
    confirmed they have no conflict of interest. ``lead_only`` keeps the
    role's lead alone.
    """
    return proposal_roles.proposal_role_holders(proposal, role_ref, lead_only=lead_only)


def step_role_contributors(proposal, call_step):
    """The holders of the evaluator role a ``proposal_role`` step names who
    contribute to it: all of them, or the lead alone on a lead-only step."""
    return proposal_role_holders(
        proposal,
        call_step.contributor_source,
        lead_only=call_step.contributors_lead_only,
    )


def conflicted_contributor_ids(proposal) -> set[int]:
    """Ids of the people whose own contributions to the proposal's evaluation
    no longer count: a conflict of interest with it stands -- recorded, or
    recused for -- or they are on its applicant team, a conflict of its own.
    """
    return proposal_roles.users_with_recorded_conflicts(
        proposal
    ) | proposal_roles.applicant_team_user_ids(proposal)


def _excluding_conflicted(contributions, instance):
    """``contributions`` to the step ``instance`` without the per-person ones
    of conflicted people (``conflicted_contributor_ids``). A per-offering
    slot is its offering team's, whoever on it submitted it, and an
    applicant step is the applicant team's own."""
    if instance.call_step.kind == StepKinds.APPLICANT_ACTION:
        return contributions
    conflicted = conflicted_contributor_ids(instance.proposal)
    if not conflicted:
        return contributions
    # A person's slot written by the one it was handed to is theirs as
    # much as its holder's.
    return contributions.exclude(
        requested_offering__isnull=True, contributor_id__in=conflicted
    ).exclude(requested_offering__isnull=True, delegate_id__in=conflicted)


def standing_q() -> Q:
    """The contributions whose verdict is their offering's, of a query on
    ``StepContribution``: every one but, where an offering has several
    assessments, those that decide nothing.

    The assessment picked stands. With none picked it is the offering's own,
    or, once that was taken out of the work, the one other submitted.
    """
    siblings = models.StepContribution.objects.filter(
        proposal_step=OuterRef("proposal_step"),
        requested_offering=OuterRef("requested_offering"),
    ).exclude(pk=OuterRef("pk"))
    return (
        Q(is_picked=True)
        | (Q(is_additional=False) & ~Exists(siblings.filter(is_picked=True)))
        | (
            Q(is_additional=True, status=Statuses.SUBMITTED)
            & ~Exists(
                siblings.filter(
                    Q(is_picked=True)
                    | Q(status=Statuses.SUBMITTED)
                    | Q(is_additional=False, status__in=OPEN_CONTRIBUTION_STATUSES)
                )
            )
        )
    )


def awaited_q() -> Q:
    """The contributions a step waits for while they are open, of a query on
    ``StepContribution``: every one but an additional assessment nobody asked
    for. One reopened to be revised holds it: it may be the one that stood."""
    return Q(is_additional=False) | Q(Exists(open_reopenings()))


def stands(contribution) -> bool:
    """Whether ``contribution`` is one of ``standing_q``."""
    return (
        models.StepContribution.objects.filter(pk=contribution.pk)
        .filter(standing_q())
        .exists()
    )


def offerings_awaiting_pick(instance) -> set[int]:
    """Ids of the requested offerings of the active step ``instance`` with
    several submitted assessments and none picked: it completes, other than
    by declining, once each has its pick. None on a step that is over, whose
    outcome was settled without."""
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE:
        return set()
    return set(
        instance.contributions.filter(
            requested_offering__isnull=False, status=Statuses.SUBMITTED
        )
        .values("requested_offering_id")
        .order_by("requested_offering_id")
        .annotate(submitted=Count("id"), picked=Count("id", filter=Q(is_picked=True)))
        .filter(submitted__gt=1, picked=0)
        .values_list("requested_offering_id", flat=True)
    )


def counted_contributions(instance):
    """The step's submitted contributions that count towards its gates.

    On a lead-only step, those of the role's current lead: a contribution
    submitted by an earlier lead stays on record but no longer counts. The
    same goes, while the step is active, for an earlier holder's on a step
    whose contribution others approve. Nor
    does one whose contributor has since turned out to be conflicted (see
    ``conflicted_contributor_ids``): it stays on record, but neither counts
    towards the step's gates nor decides its outcome. Of several assessments
    of one offering only the one that stands counts (``standing_q``).
    """
    submitted = _excluding_conflicted(
        instance.contributions.filter(standing_q(), status=Statuses.SUBMITTED),
        instance,
    )
    call_step = instance.call_step
    if call_step.contributors_lead_only:
        submitted = submitted.filter(
            contributor__in=step_role_contributors(instance.proposal, call_step)
        )
    elif (
        call_step.approved_by_step_id
        and call_step.contributor_source_kind == ContributorSources.PROPOSAL_ROLE
        and instance.status == WorkflowStepInstanceStatuses.ACTIVE
    ):
        # The report of an earlier holder is not the one to approve: whoever
        # holds the role now writes theirs.
        submitted = submitted.filter(
            contributor__in=step_role_contributors(instance.proposal, call_step)
        )
    return submitted


def step_counts(instance) -> dict:
    """Counts of the work on the step ``instance``, for its dashboard labels
    (``status_labels.PLACEHOLDERS``). Counts only: nobody is named, and an
    offering assessed more than once counts once.

    - ``invited``: the people asked to contribute -- every slot the step
      gave out, withdrawn ones aside, and on a step taking reviews from
      assigned reviewers the invitations sent for it not yet taken on;
    - ``accepted``: contributions taken on or submitted;
    - ``declined``: contributions declined, and invitations declined;
    - ``submitted``: contributions counting towards the step's gates
      (``counted_contributions``);
    - ``expected``: the step's minimum of contributions, else the slots
      still open or submitted.
    """
    call_step = instance.call_step
    contributions = instance.contributions.filter(standing_q())
    by_status = {}
    for status in contributions.values_list("status", flat=True):
        by_status[status] = by_status.get(status, 0) + 1
    invited = sum(n for status, n in by_status.items() if status != Statuses.WITHDRAWN)
    declined = by_status.get(Statuses.DECLINED, 0)
    if call_step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS:
        items = (
            models.AssignmentItem.objects.filter(
                proposal_id=instance.proposal_id,
                batch__status__in=SENT_TO_REVIEWER_BATCH_STATUSES,
                review__isnull=True,
            )
            .filter(Q(batch__call_step=call_step) | Q(batch__call_step__isnull=True))
            .values_list("status", flat=True)
        )
        for status in items:
            if status in (
                AssignmentItemStatuses.PENDING,
                AssignmentItemStatuses.DECLINED,
                AssignmentItemStatuses.EXPIRED,
            ):
                invited += 1
            if status == AssignmentItemStatuses.DECLINED:
                declined += 1
    submitted = counted_contributions(instance).count()
    expected = call_step.min_contributions or sum(
        by_status.get(status, 0)
        for status in (*OPEN_CONTRIBUTION_STATUSES, Statuses.SUBMITTED)
    )
    return {
        "invited": invited,
        "accepted": by_status.get(Statuses.ACCEPTED, 0)
        + by_status.get(Statuses.SUBMITTED, 0),
        "declined": declined,
        "submitted": submitted,
        "expected": expected,
        "reports_submitted": submitted,
        "reports_expected": expected,
    }


def requested_offerings_of(proposal, call_step=None):
    """The accepted offerings the proposal requests resources from; on a
    step of an extension or closing, the call offerings its award
    provisioned resources on."""
    if call_step is not None and call_step.is_post_award:
        # Not one whose order the provider refused: it provisioned nothing
        # there to extend or report on.
        ids = (
            models.AwardedResource.objects.filter(
                proposal=proposal, resource__isnull=False
            )
            .annotate(refused=models.awarded_order_refused())
            .filter(refused=False)
            .values_list("requested_offering_id", flat=True)
            .distinct()
        )
    else:
        ids = (
            models.RequestedResource.objects.filter(
                proposal=proposal,
                requested_offering__state=RequestedOfferingStates.ACCEPTED,
            )
            .values_list("requested_offering_id", flat=True)
            .distinct()
        )
    return (
        models.RequestedOffering.objects.filter(id__in=ids)
        .select_related("offering")
        .order_by("id")
    )


def offering_ids_managed_by(user):
    """Ids of the offerings whose team ``user`` is on."""
    return permissions_models.UserRole.objects.filter(
        user=user,
        is_active=True,
        role__name=RoleEnum.OFFERING_MANAGER,
        content_type=ContentType.objects.get_for_model(catalog_models.Offering),
    ).values_list("object_id", flat=True)


def offering_ids_with_role_of(user):
    """Ids of the offerings ``user`` holds any active role on: those they
    manage, and those whose per-offering slots may be handed to them."""
    return permissions_models.UserRole.objects.filter(
        user=user,
        is_active=True,
        content_type=ContentType.objects.get_for_model(catalog_models.Offering),
    ).values_list("object_id", flat=True)


def offering_team_providers_by_proposal(proposal_ids, offering_ids) -> dict:
    """Per proposal id, the providers, by name, of those offerings among
    ``offering_ids`` that the proposal requests: whose offering team the
    holder of those roles opens it as. Each as ``{uuid, name}``; one query
    for them all."""
    if not offering_ids:
        return {pk: [] for pk in proposal_ids}
    return _requested_providers_by_proposal(
        proposal_ids, Q(requested_offering__offering_id__in=offering_ids)
    )


def requested_providers_by_proposal(proposal_ids) -> dict:
    """Per proposal id, the providers, by name, of every offering the
    proposal requests. Each as ``{uuid, name}``; one query for them all."""
    return _requested_providers_by_proposal(proposal_ids, Q())


def _requested_providers_by_proposal(proposal_ids, offerings_q) -> dict:
    result = {pk: [] for pk in proposal_ids}
    if not proposal_ids:
        return result
    rows = (
        models.RequestedResource.objects.filter(
            offerings_q,
            proposal_id__in=proposal_ids,
            requested_offering__offering__customer__isnull=False,
        )
        .values_list(
            "proposal_id",
            "requested_offering__offering__customer__uuid",
            "requested_offering__offering__customer__name",
        )
        .distinct()
        .order_by("requested_offering__offering__customer__name")
    )
    for proposal_id, uuid, name in rows:
        providers = result.setdefault(proposal_id, [])
        if all(item["uuid"] != uuid.hex for item in providers):
            providers.append({"uuid": uuid.hex, "name": name})
    return result


def offering_team_providers(proposal, offering_ids) -> list[dict]:
    """``offering_team_providers_by_proposal`` of one proposal."""
    return offering_team_providers_by_proposal([proposal.pk], offering_ids)[proposal.pk]


def offering_team_provider_uuid(user, proposal) -> str | None:
    """The provider whose offering team ``user`` opens ``proposal`` as, or
    None: the first by name when they are on several."""
    providers = offering_team_providers(proposal, list(offering_ids_with_role_of(user)))
    return providers[0]["uuid"] if providers else None


def offering_role_holder_ids(offering_id):
    """Ids of the users holding any active role on the offering: its
    managers, and whoever a deployment's own offering roles name -- a
    technical reviewer, a call coordinator. A role that grants no permissions
    opens nothing on the provider side of the marketplace."""
    return permissions_models.UserRole.objects.filter(
        is_active=True,
        user__is_active=True,
        content_type=ContentType.objects.get_for_model(catalog_models.Offering),
        object_id=offering_id,
    ).values("user_id")


def oversees_step(user, proposal) -> bool:
    """Staff and the call's managers, who may act on any contribution."""
    return Access(user).oversees(proposal)


def may_contribute(user, instance) -> bool:
    """Whether ``user`` is one of the step's contributors.

    Says nothing about oversight (see ``oversees_step``) nor about whether
    the step is active. Nobody on the applicant team contributes to the
    proposal's evaluation, whatever role brought them to it.
    """
    call_step = instance.call_step
    proposal = instance.proposal
    if call_step.kind != StepKinds.APPLICANT_ACTION and (
        proposal_roles.is_on_applicant_team(user, proposal)
    ):
        return False
    try:
        source, parameter = parse_contributor_source(call_step.contributor_source)
    except ValueError:
        return False
    if source == ContributorSources.NONE:
        return proposal_permissions.user_holds_step_role(user, proposal, call_step)
    if source == ContributorSources.REQUESTED_OFFERING_TEAM:
        return proposal_permissions.offering_manager_user_ids_for_proposal(
            proposal, call_step
        ).filter(user=user).exists() or (
            call_step.per_requested_offering
            and not proposal_roles.recorded_conflicts(user, proposal).exists()
            and instance.contributions.filter(
                requested_offering__offering_id__in=offering_ids_managed_by(user)
            ).exists()
        )
    if source == ContributorSources.ASSIGNED_REVIEWERS:
        # A slot of theirs counts while it does: not once declined,
        # withdrawn or expired, nor while a conflict of interest stands.
        holds_slot = (
            instance.contributions.filter(contributor=user)
            .exclude(status__in=CLOSED_CONTRIBUTION_STATUSES)
            .exists()
            and not proposal_roles.recorded_conflicts(user, proposal).exists()
        )
        return holds_slot or proposal_permissions.user_holds_step_role(
            user, proposal, call_step
        )
    if source == ContributorSources.CALL_ROLE:
        if parameter == ResponsibleRoles.PANEL_CHAIR:
            return proposal_permissions.chairs_panel_for(user, proposal)
        role_name = proposal_permissions.RESPONSIBLE_ROLE_TO_CALL_ROLE.get(parameter)
        return bool(
            role_name
            and proposal_permissions.holds_call_role_on_proposal(
                user, proposal, role_name
            )
        )
    if source == ContributorSources.PROPOSAL_ROLE:
        return step_role_contributors(proposal, call_step).filter(pk=user.pk).exists()
    return False


def peers_read_each_other(call_step) -> bool:
    """Whether a step's contributors read each other's contributions.

    Outside a blind review, the offering teams assessing a proposal as a
    whole -- the managers of the requested offerings see their peers'
    technical assessments -- and the holders of an evaluator role who
    complete the step they contribute to, such as the rapporteurs drafting
    their questions together. Everyone else reads their own. Reviewers judge
    independently, and a slot per requested offering is its team's alone.
    """
    if call_step.blind_review or call_step.per_requested_offering:
        return False
    source = call_step.contributor_source_kind
    if source == ContributorSources.REQUESTED_OFFERING_TEAM:
        return True
    if source == ContributorSources.PROPOSAL_ROLE:
        return _completer_is_a_contributor(call_step)
    return (
        source == ContributorSources.NONE
        and call_step.completer == ResponsibleRoles.OFFERING_MANAGER
    )


def _completer_is_a_contributor(call_step) -> bool:
    """Whether completing the step is its contributors' own role.

    The offering managers completing a technical assessment are its
    contributors, as are the reviewers completing a review step and the
    rapporteurs completing the reports they write; holding that role makes
    nobody an overseer of the others' work.
    """
    try:
        source, parameter = parse_contributor_source(call_step.contributor_source)
    except ValueError:
        return True
    role = call_step.completer
    if source == ContributorSources.NONE:
        return True
    if source == ContributorSources.REQUESTED_OFFERING_TEAM:
        return role == ResponsibleRoles.OFFERING_MANAGER
    if source == ContributorSources.ASSIGNED_REVIEWERS:
        return role == ResponsibleRoles.REVIEWER
    if source == ContributorSources.CALL_ROLE:
        return role == parameter
    if source == ContributorSources.PROPOSAL_ROLE:
        if role != ResponsibleRoles.PROPOSAL_ROLE:
            return False
        contributing = proposal_roles.resolve_role(
            call_step.call, call_step.contributor_source
        )
        return (
            contributing is None
            or contributing.pk == call_step.completer_proposal_role_id
        )
    return False


def _completer_oversees(user, instance) -> bool:
    """Whether ``user`` completes the step without contributing to it.

    A step whose completer role is not its contributors' -- a panel
    completing a step the offering teams contribute to, say -- is overseen
    by the holders of that role. Whoever is also one of the step's
    contributors oversees nothing: on a blind step they read their own
    contribution, like every other contributor.
    """
    call_step = instance.call_step
    if call_step.completer == ResponsibleRoles.APPLICANT:
        return False
    if _completer_is_a_contributor(call_step):
        return False
    if not proposal_permissions.user_holds_step_role(
        user, instance.proposal, call_step
    ):
        return False
    return not may_contribute(user, instance)


# =============================================================================
# Reading earlier steps' outputs
# =============================================================================

# A step reads its input steps once its work has started.
STARTED_STEP_STATUSES = (
    WorkflowStepInstanceStatuses.ACTIVE,
    WorkflowStepInstanceStatuses.COMPLETED,
    WorkflowStepInstanceStatuses.EXPIRED,
)

# How a user reads an input step's outputs: as an evaluator of a later step,
# or as the applicant on a later applicant step.
EVALUATOR_SIDE = "evaluator"
APPLICANT_SIDE = "applicant"


def _reopenings():
    """The reopenings of the contribution at hand (an outer query's)."""
    return models.ProposalChangeRequest.objects.filter(contribution=OuterRef("pk"))


def open_reopenings():
    """The reopenings of the contribution at hand (an outer query's) its
    contributor has not answered yet."""
    return _reopenings().filter(closed_at__isnull=True)


def being_revised_q() -> Q:
    """Contributions to a completed step their contributor is revising: they
    were reopened after the proposal moved on
    (``workflow_service.reopen_contribution``), and the step stays completed.
    Their slot may have lapsed since with their contributor's standing."""
    return Q(
        status__in=(*OPEN_CONTRIBUTION_STATUSES, LAPSED),
        proposal_step__status=WorkflowStepInstanceStatuses.COMPLETED,
    ) & Q(Exists(open_reopenings()))


def workable_q() -> Q:
    """Open contributions that can be worked on now: their step is active,
    or completed and they are being revised."""
    return Q(status__in=OPEN_CONTRIBUTION_STATUSES) & (
        Q(proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE) | being_revised_q()
    )


def revisions(proposal):
    """The contributions being revised on ``proposal`` (``being_revised_q``)."""
    return models.StepContribution.objects.filter(
        being_revised_q(), proposal_step__proposal=proposal
    )


def open_reopening(contribution):
    """The reopening its contributor is answering, or None. Read off the
    prefetched ``change_requests`` where they are."""
    for change_request in contribution.change_requests.all():
        if change_request.is_open:
            return change_request
    return None


def is_being_revised(contribution) -> bool:
    """``being_revised_q`` for one contribution its contributor still holds."""
    return (
        contribution.status in OPEN_CONTRIBUTION_STATUSES
        and contribution.proposal_step.status == WorkflowStepInstanceStatuses.COMPLETED
        and open_reopening(contribution) is not None
    )


def revises_own(user, instance) -> bool:
    """Whether ``user`` has a contribution to the completed step ``instance``
    to revise."""
    access = Access(user)
    return any(
        access.can_fill(contribution)
        for contribution in fillable_contributions(user, instance).filter(
            being_revised_q()
        )
    )


def steps_reading(input_instance):
    """The proposal's started steps that take ``input_instance``'s step as an
    input and come after it in the proposal's path. A step of a post-award
    run is read within its run."""
    readers = models.ProposalWorkflowStepInstance.objects.filter(
        proposal_id=input_instance.proposal_id,
        input_steps=input_instance.call_step_id,
        status__in=STARTED_STEP_STATUSES,
    )
    if input_instance.run_id:
        readers = readers.filter(run_id=input_instance.run_id)
    return readers.filter(
        Q(order__gt=input_instance.order)
        | Q(order=input_instance.order, id__gt=input_instance.pk)
    ).select_related("call_step", "proposal__round__call")


def input_instances(instance):
    """The proposal's instances of ``instance``'s input steps -- as fixed
    when the proposal was submitted -- that come before it in the proposal's
    path, in that order. One the proposal skipped is not read. A step of a
    post-award run reads the evaluation and its own run, never another run.
    """
    input_step_ids = list(instance.input_steps.values_list("id", flat=True))
    if not input_step_ids:
        return models.ProposalWorkflowStepInstance.objects.none()
    sources = models.ProposalWorkflowStepInstance.objects.filter(
        proposal_id=instance.proposal_id, call_step_id__in=input_step_ids
    )
    if instance.run_id:
        sources = sources.filter(Q(run__isnull=True) | Q(run_id=instance.run_id))
    else:
        sources = sources.filter(run__isnull=True)
    return (
        sources.exclude(status=WorkflowStepInstanceStatuses.SKIPPED)
        .filter(
            Q(order__lt=instance.order) | Q(order=instance.order, id__lt=instance.pk)
        )
        .select_related(
            "call_step__checklist",
            "call_step__completer_proposal_role",
            "proposal__round__call",
        )
        .order_by("order", "id")
    )


def awaits_results(instance, results_released=None) -> bool:
    """Whether how the proposal's step ``instance`` ended is still kept from
    the applicant side: its call step shows it at results publication
    (``CallWorkflowStep.applicant_visibility_timing``) and the proposal's
    decision has not been released to the applicant yet. Until then the
    applicant team reads the step as under evaluation: no outcome, no
    conditions, no contributions, no released report. ``results_released``
    answers ``Proposal.results_released`` for a proposal, cached by the
    caller."""
    call_step = instance.call_step
    if call_step is None or not call_step.shown_at_results_publication:
        return False
    proposal = instance.proposal
    released = (
        results_released(proposal)
        if results_released is not None
        else proposal.results_released()
    )
    return not released


def holds_step_work(user, instance) -> bool:
    """Whether ``user`` holds the work of the proposal's step ``instance``.

    On an applicant step, anyone on the applicant team. Elsewhere its
    contributors and its completer as they stand now -- holders of an
    evaluator role through the role resolver, so not once revoked or while a
    conflict of interest stands -- and never someone on the applicant team.
    A contribution left over from before does not count: on a step of
    assigned reviewers only a review still in the work does.
    """
    proposal = instance.proposal
    call_step = instance.call_step
    on_team = proposal_roles.is_on_applicant_team(user, proposal)
    if call_step.kind == StepKinds.APPLICANT_ACTION:
        return on_team
    if on_team:
        return False
    if proposal_permissions.user_holds_step_role(user, proposal, call_step):
        return True
    if call_step.delegable_to and accepted_delegations(user, instance):
        # The work of a slot handed to them, once they accepted it.
        return True
    if call_step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS:
        return (
            instance.contributions.filter(contributor=user)
            .exclude(status__in=CLOSED_CONTRIBUTION_STATUSES)
            .exists()
        )
    if call_step.contributors_lead_only:
        # Only the lead writes; every holder of the role still works on
        # the step, reading what it reads.
        return proposal_roles.holds_role(user, proposal, call_step.contributor_source)
    return may_contribute(user, instance)


def takes_part_in_step(user, instance, access=None) -> bool:
    """Whether ``user`` takes part in the proposal's step ``instance``.

    They hold its work -- complete it or contribute to it, through a call
    role or an evaluator role (``holds_step_work``) -- or hold the work of a
    later started step that reads it as an input. Says nothing about
    oversight: the call's managers read every step without taking part.
    """
    access = access or Access(user)
    return access.holds_step_work(instance) or access.input_side(instance) is not None


def is_input_output(contribution, side, access=None, revised=False) -> bool:
    """Whether ``contribution`` is part of its step's output for ``side``.

    Only what was submitted -- on a step without contributors, the form its
    completer submitted by completing it. For evaluators, every slot of a
    per-offering step, as for the applicant -- except a provider assessing
    one of the step's offerings, who reads only the slots of their own,
    unless they oversee the call (``access`` says which). For the applicant only the
    public part: the submitted contributions of a step with contributors of
    its own. A reviewer's form, and the form of whoever completes a step
    without contributors, stay with the call team; the reviews themselves
    are shown in their applicant-safe form. Per-offering conclusions wait
    for a held decision like everything else about it, and everything a step
    shown at results publication produced waits for the decision's release.
    ``revised`` asks of a contribution being revised whether it was part of
    it, and so is marked as such; the applicant is never told.
    """
    instance = contribution.proposal_step
    call_step = instance.call_step
    source = call_step.contributor_source_kind
    if revised:
        if side == APPLICANT_SIDE:
            return False
    elif contribution.status != Statuses.SUBMITTED:
        return False
    if side == APPLICANT_SIDE:
        if source in (ContributorSources.NONE, ContributorSources.ASSIGNED_REVIEWERS):
            return False
        if contribution.is_per_offering and instance.proposal.decision_held:
            return False
        # A step shown at results publication tells the applicant nothing
        # before then, its contributions included.
        if access is not None:
            return not access.awaits_results(instance)
        return not awaits_results(instance)
    if contribution.is_per_offering:
        if access is None:
            return False
        if access.user.is_support or access.oversees(instance.proposal):
            return True
        if access.on_team(contribution.requested_offering):
            # A colleague's additional assessment is not the team's, but for
            # whoever picks the one that stands.
            return (
                not contribution.is_additional
                or contribution.contributor_id == access.user.pk
                or access.picks_for(contribution)
            )
        # One provider does not read another's assessment of its partition;
        # the evaluators of later steps, such as rapporteurs, read them all.
        return not assesses_a_slot_of(access, instance)
    return True


def assesses_a_slot_of(access, instance) -> bool:
    """Whether ``access``'s user is on the team of any offering with a slot on
    the per-offering step ``instance``."""
    offering_ids = access._cached(
        ("slot_offerings", instance.pk),
        lambda: frozenset(
            instance.contributions.filter(requested_offering__isnull=False).values_list(
                "requested_offering__offering_id", flat=True
            )
        ),
    )
    return bool(offering_ids & access.managed_offering_ids())


ASSESSMENT_FIELDS = (
    "id",
    "requested_offering_id",
    "contributor_id",
    "status",
    "is_additional",
    "is_picked",
)


def _assessments_by_step(proposal_id) -> dict[int, list[dict]]:
    """The per-offering slots (``ASSESSMENT_FIELDS``) of each step of a
    proposal."""
    by_step = {}
    for row in models.StepContribution.objects.filter(
        proposal_step__proposal_id=proposal_id, requested_offering__isnull=False
    ).values("proposal_step_id", *ASSESSMENT_FIELDS):
        by_step.setdefault(row["proposal_step_id"], []).append(row)
    return by_step


def _standing_ids(rows) -> frozenset[int]:
    """Of a step's per-offering slots (``ASSESSMENT_FIELDS``), the one of
    each offering whose verdict is the offering's."""
    by_offering = {}
    for row in rows:
        by_offering.setdefault(row["requested_offering_id"], []).append(row)
    standing = set()
    for slots in by_offering.values():
        own = [row for row in slots if not row["is_additional"]]
        chosen = [row for row in slots if row["is_picked"]]
        if not chosen and all(
            row["status"] in CLOSED_CONTRIBUTION_STATUSES for row in own
        ):
            submitted = [row for row in slots if row["status"] == Statuses.SUBMITTED]
            chosen = submitted if len(submitted) == 1 else []
        standing.update(row["id"] for row in chosen or own)
    return frozenset(standing)


class Access:
    """What one user may do with contributions, worked out once per request.

    Listing a step's contributions asks the same questions of every row --
    does the user oversee the step, is the user on this offering's team --
    so the answers are kept per step and per call rather than asked again.
    """

    def __init__(self, user, staff=None):
        self.user = user
        # Whether the request acts as staff (``has_staff_access``): a staff
        # user's personal access token without the staff scope does not.
        self.staff = user.is_staff if staff is None else staff
        self._memo = {}

    def _cached(self, key, compute):
        if key not in self._memo:
            self._memo[key] = compute()
        return self._memo[key]

    def managed_offering_ids(self):
        return self._cached(
            "offerings", lambda: frozenset(offering_ids_managed_by(self.user))
        )

    def on_team(self, requested_offering) -> bool:
        return requested_offering.offering_id in self.managed_offering_ids()

    def offering_scope(self, proposal):
        """The offerings whose part of ``proposal`` the user reads, or None
        for all of it (``permissions.offering_scope``)."""
        return self._cached(
            ("offering_scope", proposal.pk),
            lambda: proposal_permissions.offering_scope(self.user, proposal),
        )

    def award_scope(self, proposal):
        """The offerings whose part of ``proposal``'s award the user reads,
        or None for all of it (``permissions.award_scope``)."""
        return self._cached(
            ("award_scope", proposal.pk),
            lambda: proposal_permissions.award_scope(self.user, proposal),
        )

    def run_scope(self, proposal):
        """The offerings whose part of ``proposal``'s runs the user reads,
        or None for all of it (``permissions.run_scope``)."""
        return self._cached(
            ("run_scope", proposal.pk),
            lambda: proposal_permissions.run_scope(self.user, proposal),
        )

    def oversees(self, proposal) -> bool:
        """Staff and the call's managers and organisers, who may act on any
        contribution -- never on a proposal whose applicant team they are on
        (``permissions.oversees_as_call_team``)."""
        if self.on_applicant_team(proposal):
            return False
        if self.staff:
            return True
        call = proposal.round.call
        return self._cached(
            ("oversees", call.pk),
            lambda: proposal_permissions.manages_call_workflow(self.user, call),
        )

    def reads_all(self, instance) -> bool:
        """Whether the user reads every contribution of the step.

        Staff and support, the call's managers, and a completer of the step
        who is not one of its contributors.
        """
        if self.staff or self.user.is_support:
            return True
        if self.oversees(instance.proposal):
            return True
        return self._cached(
            ("completer", instance.pk),
            lambda: _completer_oversees(self.user, instance),
        )

    def may_contribute(self, instance) -> bool:
        return self._cached(
            ("contributes", instance.pk),
            lambda: may_contribute(self.user, instance),
        )

    def on_applicant_team(self, proposal) -> bool:
        return self._cached(
            ("applicant", proposal.pk),
            lambda: proposal_roles.is_on_applicant_team(self.user, proposal),
        )

    def assume_off_applicant_teams(self, proposal_ids):
        """Record that the user is on none of these proposals' applicant
        teams, for a caller that has already left out those they are on --
        an export of many proposals -- so ``on_applicant_team`` does not ask
        again for each."""
        for pk in proposal_ids:
            self._memo.setdefault(("applicant", pk), False)

    def holds_step_work(self, instance) -> bool:
        return self._cached(
            ("work", instance.pk), lambda: holds_step_work(self.user, instance)
        )

    def results_released(self, proposal) -> bool:
        """``Proposal.results_released``, asked once per proposal."""
        return self._cached(
            ("results_released", proposal.pk), proposal.results_released
        )

    def awaits_results(self, instance) -> bool:
        """Whether how ``instance`` ended is still kept from the applicant
        side: a step shown at results publication on a proposal whose
        decision is not released yet (``awaits_results``)."""
        return awaits_results(instance, self.results_released)

    def input_side(self, input_instance):
        """How the user reads ``input_instance``'s outputs as the input of a
        later step whose work they hold: ``EVALUATOR_SIDE``,
        ``APPLICANT_SIDE`` or None. An evaluator's reading wins."""

        def compute():
            side = None
            for later in steps_reading(input_instance):
                if not self.holds_step_work(later):
                    continue
                if later.call_step.kind != StepKinds.APPLICANT_ACTION:
                    return EVALUATOR_SIDE
                side = APPLICANT_SIDE
            return side

        return self._cached(("input", input_instance.pk), compute)

    def reads_as_applicant_response(self, contribution) -> bool:
        """Whether the user reads ``contribution`` as the applicant team's
        submitted answer on an applicant step, such as a response to
        reviews: one member submits it, the whole team reads it."""
        instance = contribution.proposal_step
        return (
            instance.call_step.kind == StepKinds.APPLICANT_ACTION
            and contribution.status == Statuses.SUBMITTED
            and self.on_applicant_team(instance.proposal)
        )

    def reads_as_released(self, contribution) -> bool:
        """Whether the user reads ``contribution`` as part of a report
        released to the applicant: the applicant team, once released as it
        was written, and not while the decision is held -- nor, on a step
        shown at results publication, before the decision is released."""
        instance = contribution.proposal_step
        proposal = instance.proposal
        return (
            instance.released_at is not None
            and instance.call_step.release_to_applicant
            and not instance.released_text
            and contribution.status == Statuses.SUBMITTED
            and not proposal.decision_held
            and not self.awaits_results(instance)
            and self.on_applicant_team(proposal)
        )

    def reads_as_input(self, contribution) -> bool:
        """Whether the user reads ``contribution`` as an output of a step
        that feeds a later step whose work they hold."""
        side = self.input_side(contribution.proposal_step)
        return side is not None and is_input_output(contribution, side, self)

    def reads_as_approver(self, contribution) -> bool:
        """Whether the user reads ``contribution`` as one of those asked to
        approve it (``CallWorkflowStep.approved_by_step``): only as it was
        submitted, never while it is written or revised, not before their own
        evaluation is in -- it is to be written without this one -- and not
        once a conflict of interest with the proposal stands against them."""
        instance = contribution.proposal_step
        if (
            instance.call_step.approved_by_step_id is None
            or contribution.status != Statuses.SUBMITTED
            or not any(
                row.approver_id == self.user.pk
                and row.version_id is None
                and row.status != ContributionApprovalStatuses.SUPERSEDED
                for row in contribution.approvals.all()
            )
        ):
            return False
        # Read afresh, whatever was asked: theirs may be reopened since.
        if not self._cached(
            ("evaluated", instance.pk), lambda: self._has_evaluated(instance)
        ):
            return False
        return self._cached(
            ("unconflicted", instance.proposal_id),
            lambda: self.user.pk not in conflicted_contributor_ids(instance.proposal),
        )

    def _has_evaluated(self, instance) -> bool:
        """Whether the user's own work on the step approving ``instance``'s
        contribution is submitted, and still theirs."""
        slot = (
            models.StepContribution.objects.filter(
                proposal_step__proposal_id=instance.proposal_id,
                proposal_step__call_step_id=instance.call_step.approved_by_step_id,
                contributor=self.user,
                is_additional=False,
                status=Statuses.SUBMITTED,
            )
            .select_related("proposal_step__call_step", "proposal_step__proposal")
            .first()
        )
        if slot is None:
            return False
        approving = slot.proposal_step
        return (
            approving.call_step.contributor_source_kind not in ROLE_SOURCES
            or may_contribute(self.user, approving)
        )

    def delegate_id(self, contribution):
        """The id of the person the slot is handed to while they may take
        it over (``effective_delegate_id``), else None."""
        return self._cached(
            ("delegate", contribution.pk), lambda: effective_delegate_id(contribution)
        )

    def is_delegate(self, contribution) -> bool:
        """Whether the slot is handed to the user, accepted or not."""
        return self.delegate_id(contribution) == self.user.pk

    def is_filler(self, contribution) -> bool:
        """Whether the user fills the contribution.

        The person it is handed to, once they accepted it (and on the
        contribution they submitted): its holders then only read it. Else
        its holders (``owns_slot``).
        """
        delegate_id = self.delegate_id(contribution)
        if delegate_id is not None:
            return delegate_id == self.user.pk and contribution.status in (
                Statuses.ACCEPTED,
                Statuses.SUBMITTED,
            )
        return self.owns_slot(contribution)

    def owns_slot(self, contribution) -> bool:
        """Whether the contribution is the user's own, or their team's.

        Never an evaluation's for someone on the applicant team: an offering
        manager who joins it no longer fills their offering's slot. Nor, on a
        step of the holders of a role, for someone who no longer holds it --
        revoked, recused, or with a conflict of interest on record: the slot
        stays theirs on record, but is no longer theirs to fill or read.
        """
        instance = contribution.proposal_step
        if instance.call_step.kind != StepKinds.APPLICANT_ACTION and (
            self.on_applicant_team(instance.proposal)
        ):
            return False
        if contribution.is_per_offering:
            if contribution.is_additional and (
                # A colleague's own assessment is not the team's to write,
                contribution.contributor_id != self.user.id
                # nor one's own any longer with a conflict of interest: it
                # is a person's, as a slot of a role is.
                or self.has_conflict(instance.proposal)
            ):
                return False
            return self.on_team(contribution.requested_offering)
        if contribution.contributor_id != self.user.id:
            return False
        if instance.call_step.contributor_source_kind in ROLE_SOURCES:
            return self.may_contribute(instance)
        return True

    def can_fill(self, contribution) -> bool:
        """Whether the user may answer and submit ``contribution``.

        Never once it is submitted. An additional assessment is its author's
        alone to write. Staff and the call's managers otherwise always may. A contributor only while the step is active, or the
        contribution reopened after it (``is_being_revised``), and the
        contribution open: a per-offering slot is anyone on that offering's
        team, a per-person slot its contributor alone. On a call requiring
        expert contracts, the completer's form of a step the panel, its
        chair or an evaluator role completes only while the role completes
        it for them, under a signed contract (``awaits_contract_for_form``).
        """
        instance = contribution.proposal_step
        if contribution.status == Statuses.SUBMITTED:
            # Unless changes asked of the team unlock the answers of a
            # post-award run's applicant step: its own fillers revise them.
            return run_form_unlocked(instance) and self.is_filler(contribution)

        if contribution.is_additional and (
            contribution.contributor_id != self.user.id
            # A call manager's own included.
            or self.has_conflict(instance.proposal)
        ):
            return False
        if self.oversees(instance.proposal):
            return True
        if (
            instance.status != WorkflowStepInstanceStatuses.ACTIVE
            and not is_being_revised(contribution)
        ):
            return False
        if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
            return False
        if self.awaits_contract_for_form(contribution):
            return False
        return self.is_filler(contribution)

    def picks_for(self, contribution) -> bool:
        """Whether the user picks the assessment of ``contribution``'s
        offering that stands: whoever completes the step does, an offering
        manager for their own offering alone, and nobody else on the team of
        a rival offering. The call's managers do for any."""
        if not contribution.is_per_offering:
            return False
        instance = contribution.proposal_step
        proposal = instance.proposal
        if self.on_applicant_team(proposal):
            return False
        if self.oversees(proposal):
            return True
        if self.has_conflict(proposal):
            return False
        if not self.on_team(contribution.requested_offering) and (
            instance.call_step.completer == ResponsibleRoles.OFFERING_MANAGER
            # On a rival offering's team, whatever else they are here.
            or assesses_a_slot_of(self, instance)
        ):
            return False
        return self._cached(
            ("completes", instance.pk),
            lambda: proposal_permissions.user_completes_step(
                self.user, proposal, instance.call_step
            ),
        )

    def has_conflict(self, proposal) -> bool:
        """Whether a conflict of interest with ``proposal`` is on record."""
        return self._cached(
            ("conflict", proposal.pk),
            lambda: proposal_roles.recorded_conflicts(self.user, proposal).exists(),
        )

    def assessments(self, instance) -> list[dict]:
        """The step's per-offering slots, as ``may_pick`` and
        ``may_add_assessment`` read them; one query per proposal, as a list
        of its contributions takes in several steps."""
        by_step = self._cached(
            ("assessments", instance.proposal_id),
            lambda: _assessments_by_step(instance.proposal_id),
        )
        return by_step.get(instance.pk, [])

    def stands(self, contribution) -> bool:
        """Whether ``contribution``'s verdict is its offering's, so that a
        reader who sees only some of the offering's assessments is not told
        another's: ``standing_q``, but for an own slot taken out of the work
        while another assessment stands in for it."""
        if not contribution.is_per_offering:
            return True
        instance = contribution.proposal_step
        return contribution.pk in self._cached(
            ("standing", instance.pk),
            lambda: _standing_ids(self.assessments(instance)),
        )

    def awaits_contract_for_form(self, contribution) -> bool:
        """Whether ``contribution`` is the user's own completer's form of a
        step a contract-gated role completes -- the panel's, its chair's or
        an evaluator role's -- on a call requiring expert contracts, with
        that role not completing the step for them now: no signed contract
        covers the round. The form stays as it is; it is not theirs to
        answer or submit until one does."""
        instance = contribution.proposal_step
        call_step = instance.call_step
        return (
            contribution.contributor_id == self.user.pk
            and not call_step.collects_contributions
            and call_step.completer in _CONTRACT_GATED_COMPLETERS
            and instance.proposal.round.call.requires_expert_contract
            and not self.may_contribute(instance)
        )

    def can_read(self, contribution) -> bool:
        """Whether the user may read ``contribution`` and its answers.

        Those who read every contribution of the step (``reads_all``), and
        its fillers, and those asked to approve it once it is submitted
        (``reads_as_approver``). A per-offering slot is nobody else's business but the
        applicant's, whatever ``blind_review`` says. A per-person slot is
        also its peers', where peers read each other's work
        (``peers_read_each_other``).

        The applicant team reads its own work on an applicant step, drafts
        included. Of the evaluation, it reads what was submitted to a step
        shown to applicants when the call shows its reviews to submitters,
        as the step list shows their verdicts -- never the outcome of a
        per-offering slot while the decision is held for the round's
        publication, nor anything of a step shown at results publication
        before the decision is released -- and a released report
        (``reads_as_released``). Never
        a contribution still being written: its outcome, comment and answers
        are not the evaluators' word yet.
        """
        instance = contribution.proposal_step
        proposal = instance.proposal
        if self.reads_all(instance) or self.is_filler(contribution):
            return True
        if self.owns_slot(contribution):
            # Handed to someone else, the slot is still its holders' to read.
            return True
        if (
            contribution.is_additional
            and contribution.status == Statuses.SUBMITTED
            and self.picks_for(contribution)
        ):
            # Whoever picks the assessment that stands reads them all.
            return True
        if self.reads_as_input(contribution):
            return True
        if self.reads_as_approver(contribution):
            return True
        if self.reads_as_released(contribution):
            return True
        if self.reads_as_applicant_response(contribution):
            return True
        if self.on_applicant_team(proposal):
            if instance.call_step.kind == StepKinds.APPLICANT_ACTION:
                return contribution.status not in CLOSED_CONTRIBUTION_STATUSES
            return (
                instance.call_step.applicant_visible
                and contribution.status == Statuses.SUBMITTED
                and proposal.round.call.reviews_visible_to_submitters
                and not (contribution.is_per_offering and proposal.decision_held)
                and not self.awaits_results(instance)
            )
        if contribution.is_per_offering:
            return False
        return peers_read_each_other(instance.call_step) and self.may_contribute(
            instance
        )

    def reads_recommended_limits(self, contribution) -> bool:
        """Whether the user reads the amounts ``contribution`` recommends
        (``StepContribution.recommended_limits``).

        Whoever reads the contribution (``can_read``) -- the call team, the
        offering's team, the evaluators of a later step reading it as input
        -- except the applicant team, which reads them only in a report
        released to it (``reads_as_released``), never on the strength of
        the step being shown to applicants.
        """
        if not self.can_read(contribution):
            return False
        if hides_confidential_answers(self, contribution):
            return self.reads_as_released(contribution)
        return True

    def conceals_contributor(self, contribution) -> bool:
        """Whether who contributed is hidden from the user.

        From the applicant team, unless the call reveals reviewer identity
        to submitters, as on the reviews; the applicant's own contribution, and
        a step the applicant completes, are theirs to know. From the
        evaluators of a later step reading a blind review as its input:
        those reading every contribution of the step -- the call's managers,
        staff -- still know who wrote what.
        """
        instance = contribution.proposal_step
        proposal = instance.proposal
        if self.reads_all(instance):
            return False
        if contribution.contributor_id == self.user.id:
            return False
        if not self.on_applicant_team(proposal):
            approving_step = instance.call_step.approved_by_step
            return instance.call_step.blind_review or (
                # Blind reviewers approving a report are not told whose.
                approving_step is not None and approving_step.blind_review
            )
        if instance.call_step.completer == ResponsibleRoles.APPLICANT:
            return False
        return not proposal.round.call.reviewer_identity_visible_to_submitters


# Where people are kept from who wrote what, they are numbered in an order
# that says nothing about them: not when they were assigned, took the work
# on or wrote it, nor where they stand on another step.
ANONYMOUS_ORDER = ("uuid",)


def anonymous_labels(proposal):
    """Stable labels for the people evaluating ``proposal``, for readers who
    are not to know who they are.

    ``(review_labels, contributor_labels)``: a review by its number among
    the proposal's reviews, as ``ProposalReviewSerializer`` labels them
    ("Reviewer 2"), keyed by review id; any other contribution by its
    number among the contributions to its own step ("Contributor 1"), keyed
    by contribution id. Both are numbered in ``ANONYMOUS_ORDER``, so a label
    stays the same from one reading to the next.
    """
    review_labels = {
        pk: gettext_lazy("Reviewer %(index)s") % {"index": index}
        for index, pk in enumerate(
            proposal.review_set.order_by(*ANONYMOUS_ORDER).values_list("pk", flat=True),
            start=1,
        )
    }
    contributor_labels = {}
    numbers = {}
    for pk, step_id in (
        models.StepContribution.objects.filter(
            proposal_step__proposal=proposal,
            contributor__isnull=False,
            review__isnull=True,
        )
        .exclude(proposal_step__call_step__kind=StepKinds.APPLICANT_ACTION)
        .order_by("proposal_step_id", *ANONYMOUS_ORDER)
        .values_list("pk", "proposal_step_id")
    ):
        numbers[step_id] = numbers.get(step_id, 0) + 1
        contributor_labels[pk] = gettext_lazy("Contributor %(index)s") % {
            "index": numbers[step_id]
        }
    return review_labels, contributor_labels


def anonymous_label(contribution, labels) -> str:
    """The label ``contribution``'s contributor goes by where concealed;
    ``labels`` is ``anonymous_labels`` of its proposal."""
    review_labels, contributor_labels = labels
    if contribution.review_id and contribution.review_id in review_labels:
        return str(review_labels[contribution.review_id])
    return str(contributor_labels.get(contribution.pk, gettext_lazy("Contributor")))


def listing_order(call_step):
    """How a step's contributions are listed: in ``ANONYMOUS_ORDER`` on a
    blind step, whose readers may not know who wrote them, so the place of
    one in the list tells no more than its label; by when they were made
    otherwise. Additional assessments come after the offerings' own."""
    if call_step.blind_review:
        return ("is_additional", *ANONYMOUS_ORDER)
    return ("is_additional", "created", "id")


def review_is_blind(review) -> bool:
    """Whether ``review`` was written in a blind review: the step it was
    given in, else the call's review step, keeps reviewers from each other."""
    step = review_step(review)
    return bool(step and step.blind_review)


def review_step(review):
    """The call step ``review`` is given in: its contribution's step, else the
    call's review step. None when the call has neither."""
    try:
        return review.contribution.proposal_step.call_step
    except models.StepContribution.DoesNotExist:
        pass
    return models.CallWorkflowStep.review_step_for(review.proposal.round.call)


def review_criteria(review) -> list:
    """The criteria the reviewer scores ``review`` on, in their order."""
    step = review_step(review)
    return list(step.criteria.all()) if step else []


def review_max_score(review) -> Decimal:
    """The highest score ``review``, a draft included, can have."""
    scale = review.proposal.round.call.review_scale
    return scale.total_max(len(review_criteria(review)) if scale.sums else 0)


def criterion_key(criterion) -> str:
    """The key of ``criterion`` in a review's ``criteria_scores``."""
    return UUID(str(criterion.uuid)).hex


def weighted_review_score(criteria, scores: dict, scale) -> Decimal | None:
    """The overall score ``scores`` give a review on ``criteria``: their
    average weighted by each criterion's weight, rounded half up to the
    nearest score of ``scale``; or, on a scale that sums, that average times
    the number of criteria, to two decimals.

    Criteria without a score are left out: of an average, they do not count;
    to a sum, they add nothing yet. None when none is scored.
    """
    weighted = [
        (criterion.weight, Fraction(str(scores[criterion_key(criterion)])))
        for criterion in criteria
        if scores.get(criterion_key(criterion)) is not None
    ]
    if not weighted:
        return None
    if scale.sums:
        total_weight = sum(criterion.weight for criterion in criteria)
    else:
        total_weight = sum(weight for weight, _ in weighted)
    total = sum(weight * score for weight, score in weighted)
    return scale.aggregate(total / total_weight, len(criteria))


def reviews_in_step(step):
    """The reviews given in ``step``: those of its contributions, and -- when
    it is its call's review step -- those that belong to no step's
    contribution, which ``review_step`` places there."""
    in_step = Q(contribution__proposal_step__call_step=step)
    review_step_of_call = models.CallWorkflowStep.review_step_for(step.call)
    if review_step_of_call and review_step_of_call.pk == step.pk:
        in_step |= Q(contribution__isnull=True, proposal__round__call_id=step.call_id)
    return models.Review.objects.filter(in_step)


def step_has_scored_reviews(step) -> bool:
    """Whether a reviewer has scored ``step``'s criteria, or submitted a
    review in it: from then on its criteria stand as the reviewers saw them."""
    return (
        reviews_in_step(step)
        .filter(
            ~Q(criteria_scores={}) | Q(state=models.Review.States.SUBMITTED),
        )
        .exists()
    )


def access_for(request):
    """The ``Access`` of the request's user, made once per request."""
    access = getattr(request, "_contribution_access", None)
    if access is None or access.user != request.user:
        access = Access(request.user, has_staff_access(request))
        request._contribution_access = access
    return access


def _may_open_own_slot(user, instance) -> bool:
    """Whether a per-person slot is made for ``user`` the first time they ask.

    Never on a per-offering step, whose slots are the offerings'. On a step
    of assigned reviewers a reviewer's slot comes with the review they took
    on; the holders of the step's completer role may still fill its form,
    but only reviews count towards its gates.
    """
    call_step = instance.call_step
    if call_step.per_requested_offering:
        return False
    if oversees_step(user, instance.proposal):
        return True
    return may_contribute(user, instance)


def fills_own_form(access, user, instance, contribution) -> bool:
    """Whether ``user`` answers ``contribution``'s form for themselves.

    Their own contribution, or their team's, while they may still fill it;
    with no contribution yet, the slot of their own their first answer makes.
    Not someone reading another's form, nor staff or a call manager filling
    it in for its contributor.
    """
    if contribution is None:
        return _may_open_own_slot(user, instance)
    return access.is_filler(contribution) and access.can_fill(contribution)


# =============================================================================
# Slots
# =============================================================================


def _get_or_create_person_slot(instance, user, **defaults):
    defaults.setdefault("due_at", instance.deadline)
    lookup = {
        "proposal_step": instance,
        "contributor": user,
        "requested_offering": None,
        "review": None,
    }
    try:
        with transaction.atomic():
            contribution, _ = models.StepContribution.objects.get_or_create(
                **lookup, defaults=defaults
            )
    except IntegrityError:
        contribution = models.StepContribution.objects.get(**lookup)
    return contribution


# =============================================================================
# Run conditions
# =============================================================================


def run_condition_match(instance):
    """Whether ``instance``'s run condition holds on its proposal, and the
    requested offerings it holds for.

    Returns ``(holds, requested_offering_ids)``. A step without a condition
    always runs, for every offering (``None``). Otherwise the condition step
    -- the proposal's instance of the step it names -- must have ended with
    one of its outcomes, or one of its counted contributions must have. When
    per-offering contributions match, the ids of their requested offerings
    say which offerings the step runs for; ``None`` when the step's own
    outcome matched, or contributions not tied to an offering did. A
    condition step that was skipped or lapsed holds only for a condition
    naming ``expired``; one that never ended, or was withdrawn, never holds.
    """
    condition = instance.run_condition or {}
    if not condition:
        return True, None
    if SCORE_SPREAD_ABOVE in condition:
        return _scores_diverge(instance, condition), None
    if TRACKS in condition:
        return run_conditions_hold([instance])[instance.pk], None
    outcomes = set(condition.get("outcomes") or [])
    source = (
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id=instance.proposal_id, step=condition.get("step")
        )
        .select_related("call_step", "proposal")
        .first()
    )
    if source is None:
        return False, None
    if source.status in (
        WorkflowStepInstanceStatuses.SKIPPED,
        WorkflowStepInstanceStatuses.EXPIRED,
    ):
        return WorkflowStepOutcomes.EXPIRED in outcomes, None
    if source.status != WorkflowStepInstanceStatuses.COMPLETED:
        return False, None
    matched = counted_contributions(source).filter(outcome__in=outcomes)
    offering_ids = set(
        matched.filter(requested_offering__isnull=False).values_list(
            "requested_offering_id", flat=True
        )
    )
    if offering_ids:
        return True, offering_ids
    if matched.exists() or source.outcome in outcomes:
        return True, None
    return False, None


def _scores_diverge(instance, condition) -> bool:
    """Whether the scores the condition step's counted contributions gave
    the proposal lie more than the condition's points apart. Fewer than two
    scores never diverge; nor does a step that did not complete."""
    source = (
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id=instance.proposal_id, step=condition.get("step")
        )
        .select_related("call_step", "proposal")
        .first()
    )
    if source is None or source.status != WorkflowStepInstanceStatuses.COMPLETED:
        return False
    spread = score_spread(source)
    return spread is not None and spread > float(condition[SCORE_SPREAD_ABOVE])


def _on_track(source, condition) -> bool:
    """Whether the proposal takes one of the condition's evaluation tracks,
    once ``source``, the step assigning them, has ended. One that was skipped
    or lapsed leaves the proposal on the default track."""
    if source is None or source.status not in (
        WorkflowStepInstanceStatuses.COMPLETED,
        WorkflowStepInstanceStatuses.SKIPPED,
        WorkflowStepInstanceStatuses.EXPIRED,
    ):
        return False
    track = evaluation_tracks.track_of(source.proposal, source.evaluation_tracks)
    return track in condition[TRACKS]


def ruled_out_by_track(instances) -> set:
    """The ids of those of ``instances``, steps still to come, that their
    proposal's evaluation track already leaves out. In one query."""
    on_tracks = [i for i in instances if TRACKS in (i.run_condition or {})]
    if not on_tracks:
        return set()
    sources = {
        (source.proposal_id, source.step): source
        for source in models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id__in={i.proposal_id for i in on_tracks},
            step__in={i.run_condition.get("step") for i in on_tracks},
            status__in=(
                WorkflowStepInstanceStatuses.COMPLETED,
                WorkflowStepInstanceStatuses.SKIPPED,
                WorkflowStepInstanceStatuses.EXPIRED,
            ),
        ).select_related("proposal")
    }
    return {
        instance.pk
        for instance in on_tracks
        if (
            source := sources.get(
                (instance.proposal_id, instance.run_condition.get("step"))
            )
        )
        is not None
        and not _on_track(source, instance.run_condition)
    }


def run_condition_holds(instance) -> bool:
    return run_condition_match(instance)[0]


def run_conditions_hold(instances) -> dict:
    """``run_condition_holds`` of many step instances at once: instance id
    to whether its run condition holds, in a fixed number of queries.

    The condition steps are read in one query, which settles a condition
    whose step is missing, has not completed, was skipped or lapsed, or
    ended with one of the condition's outcomes. Of a step that completed
    otherwise, its submitted contributions with one of the outcomes are read
    in one more, with the conflicts and applicant teams of their proposals
    in two more when a per-person one is among them: a per-offering one
    counts, and a per-person one does unless its contributor or delegate is
    conflicted (``counted_contributions``). Two cases are left to
    ``run_condition_holds``, one instance at a time: a spread of scores on a
    step that completed (``contribution_scores``), and a matching
    contribution on a lead-only step, which counts only from the role's
    current lead.
    """
    result = {}
    conditional = []
    for instance in instances:
        if instance.run_condition:
            conditional.append(instance)
        else:
            result[instance.pk] = True
    if not conditional:
        return result
    sources = {}
    for source in (
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id__in={i.proposal_id for i in conditional},
            step__in={i.run_condition.get("step") for i in conditional},
        )
        .select_related("call_step", "proposal")
        # The first of them, as ``run_condition_match`` takes it.
        .order_by("created", "id")
    ):
        sources.setdefault((source.proposal_id, source.step), source)
    undecided = []
    for instance in conditional:
        condition = instance.run_condition
        source = sources.get((instance.proposal_id, condition.get("step")))
        if SCORE_SPREAD_ABOVE in condition:
            if (
                source is None
                or source.status != WorkflowStepInstanceStatuses.COMPLETED
            ):
                result[instance.pk] = False
            else:
                result[instance.pk] = run_condition_holds(instance)
            continue
        if TRACKS in condition:
            result[instance.pk] = _on_track(source, condition)
            continue
        outcomes = set(condition.get("outcomes") or [])
        if source is None:
            result[instance.pk] = False
        elif source.status in (
            WorkflowStepInstanceStatuses.SKIPPED,
            WorkflowStepInstanceStatuses.EXPIRED,
        ):
            result[instance.pk] = WorkflowStepOutcomes.EXPIRED in outcomes
        elif source.status != WorkflowStepInstanceStatuses.COMPLETED:
            result[instance.pk] = False
        elif source.outcome in outcomes:
            result[instance.pk] = True
        else:
            undecided.append((instance, source, outcomes))
    if not undecided:
        return result
    matching = defaultdict(list)
    for row in models.StepContribution.objects.filter(
        standing_q(),
        proposal_step_id__in={source.pk for _, source, _ in undecided},
        status=Statuses.SUBMITTED,
        outcome__in=set().union(*(outcomes for _, _, outcomes in undecided)),
    ).values(
        "proposal_step_id",
        "outcome",
        "requested_offering_id",
        "contributor_id",
        "delegate_id",
    ):
        matching[row["proposal_step_id"]].append(row)
    # ``conflicted_contributor_ids`` of the proposals a per-person
    # contribution of a step that excludes them matched on.
    proposal_ids = {
        source.proposal_id
        for _, source, outcomes in undecided
        if source.call_step.kind != StepKinds.APPLICANT_ACTION
        and any(
            row["outcome"] in outcomes and row["requested_offering_id"] is None
            for row in matching[source.pk]
        )
    }
    conflicted = defaultdict(set)
    if proposal_ids:
        for proposal_id, user_id in models.ConflictOfInterest.objects.filter(
            proposal_id__in=proposal_ids,
            status__in=proposal_roles.BLOCKING_COI_STATUSES,
        ).values_list("proposal_id", "user_id"):
            conflicted[proposal_id].add(user_id)
        for proposal_id, user_id in permissions_models.UserRole.objects.filter(
            is_active=True,
            # ``get_users`` reads the team through the active users' manager.
            user__is_active=True,
            content_type=ContentType.objects.get_for_model(models.Proposal),
            object_id__in=proposal_ids,
        ).values_list("object_id", "user_id"):
            conflicted[proposal_id].add(user_id)
    for ids in conflicted.values():
        # As for an ``__in`` lookup: nobody is matched as None.
        ids.discard(None)
    for instance, source, outcomes in undecided:
        rows = [row for row in matching[source.pk] if row["outcome"] in outcomes]
        if not rows:
            result[instance.pk] = False
        elif source.call_step.contributors_lead_only:
            result[instance.pk] = run_condition_holds(instance)
        else:
            excluded = (
                set()
                if source.call_step.kind == StepKinds.APPLICANT_ACTION
                else conflicted[source.proposal_id]
            )
            result[instance.pk] = any(
                row["requested_offering_id"] is not None
                or (
                    row["contributor_id"] not in excluded
                    and row["delegate_id"] not in excluded
                )
                for row in rows
            )
    return result


def create_contributions(instance):
    """Create the slots a step's contributors are known by when it starts.

    One per accepted requested offering on a per-offering step -- of a
    conditional step, only for the offerings its condition held for -- one
    per holder of the evaluator role a ``proposal_role`` step names. Slots
    made earlier (a review taken on before the step started) get the step's
    deadline. Returns the step's contributions.
    """
    call_step = instance.call_step
    proposal = instance.proposal
    try:
        source, _ = parse_contributor_source(call_step.contributor_source)
    except ValueError:
        source = ContributorSources.NONE
    if call_step.per_requested_offering:
        requested_offerings = requested_offerings_of(proposal, call_step)
        _, matched_offering_ids = run_condition_match(instance)
        if matched_offering_ids is not None:
            # Only narrows: never an offering the proposal does not request.
            requested_offerings = requested_offerings.filter(
                id__in=matched_offering_ids
            )
        for requested_offering in requested_offerings:
            slot, created = models.StepContribution.objects.get_or_create(
                proposal_step=instance,
                requested_offering=requested_offering,
                is_additional=False,
                defaults={"due_at": instance.deadline},
            )
            if created:
                hand_to_default_delegate(slot)
    elif source == ContributorSources.PROPOSAL_ROLE:
        for user in step_role_contributors(proposal, call_step):
            _get_or_create_person_slot(instance, user)
    if instance.deadline:
        instance.contributions.filter(due_at__isnull=True).update(
            due_at=instance.deadline
        )
    return instance.contributions.all()


def hand_to_default_delegate(slot):
    """Hand a new per-offering slot to its offering's default delegate, when
    the provider named one, the step lets the slot be handed within the
    offering's team, and the delegate may still take it."""
    requested_offering = slot.requested_offering
    if requested_offering is None or requested_offering.default_delegate_id is None:
        return
    target, _ = delegation_target(slot.proposal_step.call_step)
    if target != DelegationTargets.OFFERING_TEAM:
        return
    delegate_user = requested_offering.default_delegate
    if not is_eligible_delegate(delegate_user, slot):
        return
    slot.delegate = delegate_user
    slot.delegated_by = None
    slot.delegated_at = timezone.now()
    slot.save(update_fields=[*DELEGATION_FIELDS, "modified"])
    if dry_run_context.current() is not None:
        return
    # tasks imports this module; notification_rules defers the same import.
    from waldur_mastermind.proposal import tasks

    uuid_hex, delegate_uuid = slot.uuid.hex, delegate_user.uuid.hex
    transaction.on_commit(
        lambda: tasks.notify_contribution_delegated.delay(
            uuid_hex, tasks.DelegationEvents.DELEGATED, delegate_uuid, None
        )
    )


# A slot whose contributor no longer may fill it -- their role revoked or
# lapsed, a conflict of interest recorded, the lead moved to another holder
# -- lapses with their standing. Unlike one the call's managers withdrew or
# its contributor declined, a lapsed slot comes back once they may
# contribute again.
LAPSED = Statuses.EXPIRED


def sync_lead_slots(proposal, role):
    """Move the slot of the proposal's active lead-only steps of ``role`` to
    the role's current lead.

    Called once the lead may have changed: a holder marked as the lead, the
    lead revoked, or the lead's conflict-of-interest confirmation in. The
    open slots of the role's other holders, past and present, lapse
    (``LAPSED``); what they submitted stays. The lead gets a slot, or the
    one that lapsed from them earlier back -- not one the call's managers
    withdrew.
    """
    instances = models.ProposalWorkflowStepInstance.objects.filter(
        proposal=proposal,
        status=WorkflowStepInstanceStatuses.ACTIVE,
        call_step__contributors_lead_only=True,
    ).select_related("call_step")
    call = proposal.round.call
    for instance in instances:
        call_step = instance.call_step
        named = proposal_roles.resolve_role(call, call_step.contributor_source)
        if named is None or named.pk != role.pk:
            continue
        leads = list(step_role_contributors(proposal, call_step))
        lead_ids = [lead.pk for lead in leads]
        holder_ids = (
            proposal_roles.assignment_history(proposal)
            .filter(role=role)
            .values_list("user_id", flat=True)
        )
        now = timezone.now()
        instance.contributions.filter(
            contributor_id__in=holder_ids,
            requested_offering__isnull=True,
            review__isnull=True,
            status__in=OPEN_CONTRIBUTION_STATUSES,
        ).exclude(contributor_id__in=lead_ids).update(status=LAPSED, modified=now)
        for lead in leads:
            slot = _get_or_create_person_slot(instance, lead)
            if slot.status == LAPSED and _still_due(slot, instance, now):
                slot.status = Statuses.PENDING
                # Back, it no longer waits on a later deadline to reopen
                # (``contribution_deadlines.reopen_lapsed``).
                slot.lapsed_at = None
                slot.save(update_fields=["status", "lapsed_at", "modified"])


def extended_q(prefix: str = "") -> Q:
    """Contributions given a date of their own later than their step's
    deadline (``contribution_deadlines.is_extended``); ``prefix`` leads to
    one."""
    return Q(
        **{
            f"{prefix}extended_at__isnull": False,
            f"{prefix}due_at__gt": F(f"{prefix}proposal_step__deadline"),
        }
    )


# The statuses in which a contribution given more time moves its step's
# expiry to its own date: still to come in, or in and waiting for the
# step's completer.
EXTENDING_STATUSES = frozenset({*OPEN_CONTRIBUTION_STATUSES, Statuses.SUBMITTED})


def extends_step_q() -> Q:
    """Contributions that move their step's expiry to their own date: given
    a date later than its deadline, and open or submitted. The step is due
    at the latest of those dates
    (``contribution_deadlines.effective_deadline``). An additional assessment
    of an offering moves nothing, unless it was reopened: the step waits for
    it then (``awaited_q``), and for the pick once it is in again."""
    return (
        Q(status__in=EXTENDING_STATUSES)
        & extended_q()
        & (Q(is_additional=False) | Q(Exists(_reopenings())))
    )


def holds_step_q(now) -> Q:
    """Contributions that hold their step past its deadline
    (``extends_step_q``) with their date still ahead. Such a step expires at
    the latest of those dates unless completed first
    (``contribution_deadlines.step_waits_past_deadline``)."""
    return extends_step_q() & Q(due_at__gt=now)


def latest_extended_due(instance):
    """The latest date one of the step's contributions was given past its
    deadline while open or submitted (``extends_step_q``), or None: the step
    is due then (``contribution_deadlines.effective_deadline``)."""
    return instance.contributions.filter(extends_step_q()).aggregate(
        latest=Max("due_at")
    )["latest"]


def _still_due_q(now) -> Q:
    """Slots that may come back with their contributor's standing: all but
    those past their own date on a step held past its deadline by a
    contribution given more time: those lapsed at their date while the step
    waits for the others (``contribution_deadlines.lapse_past_due``), and
    come back only should its deadline move ahead again (``reopen_lapsed``).
    A step past its deadline for any other reason -- waiting on the
    applicant's changes, or not yet swept -- reopens its slots as ever."""
    holding = models.StepContribution.objects.filter(
        proposal_step=OuterRef("proposal_step")
    ).filter(holds_step_q(now))
    # The stubs do not know that a Q stays one next to an Exists.
    return cast(
        Q,
        Q(proposal_step__deadline__isnull=True)
        | Q(proposal_step__deadline__gt=now)
        | Q(extended_at__isnull=False, due_at__gt=now)
        | ~Exists(holding),
    )


def _still_due(slot, instance, now) -> bool:
    """``_still_due_q`` for one slot of the step ``instance``."""
    deadline = instance.deadline
    return (
        deadline is None
        or deadline > now
        or (
            slot.extended_at is not None
            and slot.due_at is not None
            and slot.due_at > now
        )
        or not instance.contributions.filter(holds_step_q(now)).exists()
    )


def sync_role_slots(user, proposal, slots_q=None):
    """Bring ``user``'s slots on the proposal's steps of an evaluator role or
    a call role in line with whether they may contribute to them now.

    Called once that may have changed: their role revoked or given, a
    conflict of interest recorded, recused for, dismissed or waived, their
    confirmation of having none in, their expert contract signed or not on
    a call requiring one. The completer's form of a step an evaluator role
    completes is such a slot too, when its role gave it to them
    (``role_slot_q``) -- never one of someone overseeing the call.
    ``slots_q`` narrows the slots looked at. An open slot of someone who may no
    longer contribute lapses (``LAPSED``); what they submitted stays on
    record (see ``counted_contributions`` for whether it still counts). A
    slot that lapsed from someone who may contribute again reopens while its
    step is active. A slot the call's managers withdrew stays withdrawn, and
    one they declined themselves stays declined. Returns whether any slot
    changed.
    """
    slots = (
        models.StepContribution.objects.filter(
            proposal_step__proposal=proposal,
            contributor=user,
            requested_offering__isnull=True,
            review__isnull=True,
            status__in=(*OPEN_CONTRIBUTION_STATUSES, LAPSED),
        )
        .filter(role_slot_q() if slots_q is None else slots_q)
        .select_related("proposal_step__call_step", "proposal_step__proposal")
    )
    withdrawn, reopened, revised = [], [], []
    oversees = None
    for slot in slots:
        instance = slot.proposal_step
        call_step = instance.call_step
        if (
            not call_step.collects_contributions
            and call_step.completer == ResponsibleRoles.PROPOSAL_ROLE
        ):
            # A completer's form stays with someone overseeing the call,
            # who may fill it in whatever role they hold.
            if oversees is None:
                oversees = oversees_step(user, proposal)
            if oversees:
                continue
        if slot.status in OPEN_CONTRIBUTION_STATUSES:
            if not may_contribute(user, instance):
                withdrawn.append(slot.pk)
        elif may_contribute(user, instance):
            if instance.status == WorkflowStepInstanceStatuses.ACTIVE:
                reopened.append(slot.pk)
            elif open_reopening(slot) is not None:
                revised.append(slot.pk)
    now = timezone.now()
    # Each only while the slot still stands as it was read: one submitted,
    # or a step decided, meanwhile is left as it is.
    changed = 0
    if withdrawn:
        changed += models.StepContribution.objects.filter(
            pk__in=withdrawn, status__in=OPEN_CONTRIBUTION_STATUSES
        ).update(status=LAPSED, modified=now)
    if reopened:
        changed += (
            models.StepContribution.objects.filter(
                pk__in=reopened,
                status=LAPSED,
                proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE,
            )
            .filter(_still_due_q(now))
            # Back, it no longer waits on a later deadline to reopen
            # (``contribution_deadlines.reopen_lapsed``).
            .update(status=Statuses.PENDING, lapsed_at=None, modified=now)
        )
    if revised:
        # Being revised after its step: the step's own deadline is past.
        changed += models.StepContribution.objects.filter(
            pk__in=revised, status=LAPSED
        ).update(status=Statuses.PENDING, lapsed_at=None, modified=now)
    return bool(changed)


def fillable_contributions(user, instance):
    """The step's contributions ``user`` may fill as a contributor. An
    offering's slot is its team's, and an additional assessment of it its
    author's while on that team, unless a conflict of interest recorded with
    the proposal keeps them off it."""
    team_slots = (
        Q(pk__in=[])
        if proposal_roles.recorded_conflicts(user, instance.proposal).exists()
        else Q(requested_offering__offering_id__in=offering_ids_managed_by(user))
        & (Q(is_additional=False) | Q(contributor=user))
    )
    return instance.contributions.filter(
        Q(contributor=user, requested_offering__isnull=True)
        | team_slots
        | Q(delegate=user)
    )


def resolve_contribution(user, instance, contribution_uuid=None, create=True):
    """The contribution ``user`` acts on in a step, or None.

    Named by ``contribution_uuid``: that contribution of the step. Otherwise
    the caller's own: the one open contribution they may fill, else the one
    they filled last, else -- where the step makes slots on demand and
    ``create`` is set -- a new one of their own. Raises ``ContributionError``
    when the caller may fill several open contributions and names none.
    """
    if contribution_uuid:
        try:
            return instance.contributions.filter(uuid=contribution_uuid).first()
        except ValueError:
            return None
    own = fillable_contributions(user, instance)
    open_ones = list(own.filter(status__in=OPEN_CONTRIBUTION_STATUSES)[:2])
    if len(open_ones) > 1:
        raise ContributionError(
            "You may fill several contributions to this step; name one with "
            "contribution_uuid."
        )
    if open_ones:
        return open_ones[0]
    latest = own.order_by("-modified").first()
    if latest is not None:
        return latest
    if create and _may_open_own_slot(user, instance):
        return _get_or_create_person_slot(instance, user)
    return None


# =============================================================================
# Permissions on one contribution
# =============================================================================


def run_form_unlocked(instance) -> bool:
    """Whether the open request for changes in ``instance``'s post-award run
    unlocks the answers of ``instance``, the run's applicant step."""
    return bool(
        instance.run_id
        and instance.call_step.kind == StepKinds.APPLICANT_ACTION
        and change_requests.run_part_unlocked(instance.run, ChangeRequestParts.RUN_FORM)
    )


def user_can_fill(user, contribution) -> bool:
    """Whether ``user`` may answer and submit ``contribution``; see ``Access``."""
    return Access(user).can_fill(contribution)


def user_can_read(user, contribution) -> bool:
    """Whether ``user`` may read ``contribution`` and its answers; see ``Access``."""
    return Access(user).can_read(contribution)


def approvals_prefetch():
    """The approvals of contributions, with whom and what each is about."""
    return Prefetch(
        "approvals",
        models.ContributionApproval.objects.select_related("approver", "version"),
    )


def readable_contributions(
    user, proposal, instance=None, access=None, with_handed_over=False
):
    """The proposal's contributions ``user`` may read, by step order.

    Their forms' completions and answers come loaded, so listing them costs
    the same few queries however many there are. ``with_handed_over`` adds
    the slots handed to the user that they have yet to accept -- for the
    list of contributions, never with their answers.
    """
    access = access or Access(user)
    contributions = (
        models.StepContribution.objects.filter(proposal_step__proposal=proposal)
        .select_related(
            "proposal_step__call_step__checklist",
            "proposal_step__proposal__round__call",
            "requested_offering__offering",
            "contributor",
            "delegate",
            "picked_by",
            "review",
        )
        .prefetch_related(
            "change_requests__requested_by",
            approvals_prefetch(),
        )
        .order_by(
            "proposal_step__order",
            "proposal_step_id",
            "is_additional",
            "created",
            "id",
        )
    )
    if instance is not None:
        contributions = contributions.filter(proposal_step=instance)
    readable = [
        c
        for c in contributions
        if access.can_read(c) or (with_handed_over and access.is_delegate(c))
    ]
    # Within a blind step in its anonymous order (see ``listing_order``);
    # the sort is stable, so other steps keep theirs.
    readable.sort(
        key=lambda c: (
            c.proposal_step.order,
            c.proposal_step_id,
            c.is_additional,
            c.uuid.hex if c.proposal_step.call_step.blind_review else "",
        )
    )
    prefetch_answers(readable)
    return readable


# =============================================================================
# Answers
# =============================================================================


def prefetch_answers(contributions):
    """Load the form completions and answers of ``contributions`` in bulk.

    ``get_checklist_completion``, ``latest_answers`` and
    ``unanswered_required_count`` then answer from what was loaded.
    """
    if not contributions:
        return
    completions = checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(models.StepContribution),
        scope_object_id__in=[c.pk for c in contributions],
    ).select_related("checklist")
    by_scope = {}
    for completion in completions:
        completion._prefetched_answers = []
        by_scope.setdefault(completion.scope_object_id, {})[completion.checklist_id] = (
            completion
        )
    answers = checklist_models.Answer.objects.filter(
        completion__in=[c for scoped in by_scope.values() for c in scoped.values()]
    ).select_related("question", "user")
    completions_by_id = {
        completion.pk: completion
        for scoped in by_scope.values()
        for completion in scoped.values()
    }
    for answer in answers:
        completions_by_id[answer.completion_id]._prefetched_answers.append(answer)
    questions = form_questions(
        {
            c.proposal_step.call_step.checklist_id
            for c in contributions
            if c.proposal_step.call_step.checklist_id
        }
    )
    # Contributions to one step, or to one offering's assessment, read the
    # same earlier answers: looked up once for them all.
    outside = {}
    for contribution in contributions:
        key = (contribution.proposal_step_id, contribution.requested_offering_id)
        if key not in outside:
            outside[key] = _outside_conditions(contribution)
        contribution._outside_conditions = outside[key]
        contribution._checklist_completions = by_scope.get(contribution.pk, {})
        for completion in contribution._checklist_completions.values():
            completion.scope = contribution
            completion.outside_conditions = outside[key]
        contribution._checklist_questions = questions


def form_questions(checklist_ids):
    """Checklist id -> the top-level questions of each of the forms, in
    display order, with what visibility and progress read loaded: for
    ``Checklist.get_progress`` over many sets of answers."""
    questions = {checklist_id: [] for checklist_id in checklist_ids}
    if not questions:
        return questions
    for question in (
        checklist_models.Question.objects.filter(
            checklist_id__in=checklist_ids, parent__isnull=True
        )
        .order_by("order", "id")
        # As ``Checklist.get_visibility_questions``: a multi-select's minimum
        # counts only its own options.
        .prefetch_related(
            Prefetch(
                "dependencies",
                checklist_models.QuestionDependency.objects.select_related(
                    "depends_on_question"
                ),
            ),
            "question_options",
            "children__question_options",
            "children__dependencies",
        )
    ):
        questions[question.checklist_id].append(question)
    return questions


def hides_confidential_answers(access, contribution) -> bool:
    """Whether the reader leaves out the answers kept from the applicant
    (``Question.hidden_from_applicant``) when reading ``contribution``.

    Anyone on the proposal's applicant team, on every step but an applicant
    step: as for ``Access.owns_slot``, the applicant team reads the
    evaluation from the applicant's side only.
    """
    instance = contribution.proposal_step
    return instance.call_step.kind != StepKinds.APPLICANT_ACTION and (
        access.on_applicant_team(instance.proposal)
    )


def confidential_question_ids(checklist_id) -> set[int]:
    """The ids of the questions of a form whose answers the applicant never
    reads."""
    return set(
        checklist_models.Question.objects.filter(
            checklist_models.hidden_from_applicant_q(), checklist_id=checklist_id
        ).values_list("id", flat=True)
    )


def latest_answers(completion):
    """The answer standing for each question of ``completion``."""
    prefetched = getattr(completion, "_prefetched_answers", None)
    if prefetched is None:
        return completion.get_latest_answers()
    return checklist_utils.latest_answers_by_question(prefetched)


def _outside_conditions(contribution):
    """What decides the conditions of the contribution's form on other forms."""
    prefetched = getattr(contribution, "_outside_conditions", None)
    if prefetched is not None:
        return prefetched
    return checklist_utils.OUTSIDE_CONDITIONS["proposal.stepcontribution"](contribution)


def blank_form(contribution, checklist):
    """The unsaved completion of ``checklist`` for ``contribution``, which has
    none yet and may be unsaved itself: it shows what a form with no answers
    does, conditions on earlier steps' answers included."""
    completion = checklist_models.ChecklistCompletion(checklist=checklist)
    completion.outside_conditions = _outside_conditions(contribution)
    return completion


def form_progress(contribution, checklist, answers=None, questions=None):
    """Progress of ``contribution`` through ``checklist``, answered or not."""
    completion = contribution.get_checklist_completion(checklist)
    if completion is None:
        return blank_form(contribution, checklist).get_progress({}, questions)
    if answers is None:
        answers = latest_answers(completion)
    return completion.get_progress(answers, questions)


def unanswered_required_count(contribution, excluded=frozenset()):
    """How many required questions of the step's form the contribution leaves
    open, leaving out the questions in ``excluded``: those the reader may not
    see (``confidential_question_ids``)."""
    checklist = contribution.proposal_step.call_step.checklist
    if checklist is None:
        return 0
    unanswered = getattr(contribution, "_unanswered_required_ids", None)
    if unanswered is None:
        questions = getattr(contribution, "_checklist_questions", {}).get(checklist.id)
        progress = form_progress(contribution, checklist, questions=questions)
        unanswered = progress.unanswered_required_question_ids
        contribution._unanswered_required_ids = unanswered
    return len(unanswered - set(excluded))


def contribution_completions(instance):
    """Completions of the step's form held by its contributions still counting."""
    checklist_id = instance.call_step.checklist_id
    contribution_ids = _excluding_conflicted(
        instance.contributions.filter(standing_q()).exclude(
            status__in=CLOSED_CONTRIBUTION_STATUSES
        ),
        instance,
    ).values_list("id", flat=True)
    return checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(models.StepContribution),
        scope_object_id__in=contribution_ids,
        checklist_id=checklist_id,
    )


def _rating_value(answer):
    """The number a ``rating`` answer gives, or None."""
    value = answer.answer_data
    if isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _rating_answers(instance, contribution_ids) -> dict[int, dict]:
    """The ``rating`` answers in the completions of the step's form the
    contributions hold: contribution id to question to number."""
    checklist_id = instance.call_step.checklist_id
    if not checklist_id:
        return {}
    completions = checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(models.StepContribution),
        scope_object_id__in=contribution_ids,
        checklist_id=checklist_id,
    )
    found = {}
    for completion in completions:
        ratings = {
            answer.question: value
            for answer in latest_answers(completion).values()
            if answer.question.question_type == QuestionTypes.RATING
            and (value := _rating_value(answer)) is not None
        }
        if ratings:
            found[completion.scope_object_id] = ratings
    return found


def _submitted_reviews(counted):
    return models.Review.objects.filter(
        contribution__in=counted, state=models.Review.States.SUBMITTED
    )


def _form_score(instance, ratings) -> float:
    """What one form's ``ratings`` score the proposal: their sum on a call
    that sums its criteria, else their mean."""
    if instance.proposal.round.call.review_scale.sums:
        # Exact enough that tenths add up to what they read as.
        return round(math.fsum(ratings), 6)
    return sum(ratings) / len(ratings)


def step_score(instance):
    """The score ``instance``'s counted contributions gave the proposal.

    The mean summary score of their submitted reviews; failing those, that
    of the ``rating`` answers in their completions of the step's form (a
    consensus report grades the proposal that way): the mean of them all, or
    on a call that sums its criteria the mean of each form's sum; else None.
    The individual answers stay the step's: only the score leaves here.
    """
    counted = counted_contributions(instance)
    score = _submitted_reviews(counted).aggregate(avg=Avg("summary_score"))["avg"]
    if score is not None:
        return score
    forms = [
        list(ratings.values())
        for ratings in _rating_answers(instance, counted.values("id")).values()
    ]
    if not forms:
        return None
    if instance.proposal.round.call.review_scale.sums:
        return sum(_form_score(instance, ratings) for ratings in forms) / len(forms)
    ratings = [value for form in forms for value in form]
    return sum(ratings) / len(ratings)


def criterion_averages(instance) -> list[tuple]:
    """``(name, score)`` of each criterion ``step_score`` is made of, in
    order, averaged over the step's counted work: the step's criteria where
    its reviews scored them, the rating questions of its form otherwise. A
    review without criterion scores has its summary score as its only
    criterion, of no name of its own."""
    counted = counted_contributions(instance)
    reviews = list(_submitted_reviews(counted).filter(summary_score__isnull=False))
    if reviews:
        averages = []
        for criterion in instance.call_step.criteria.all():
            key = criterion_key(criterion)
            scores = [
                score
                for review in reviews
                if (score := (review.criteria_scores or {}).get(key)) is not None
            ]
            if scores:
                averages.append((criterion.name, math.fsum(scores) / len(scores)))
        return averages or [
            (
                "Overall score",
                math.fsum(float(r.summary_score) for r in reviews) / len(reviews),
            )
        ]
    by_question = defaultdict(list)
    for ratings in _rating_answers(instance, counted.values("id")).values():
        for question, value in ratings.items():
            by_question[question].append(value)
    return [
        (question.description, math.fsum(values) / len(values))
        for question, values in sorted(
            by_question.items(), key=lambda item: (item[0].order, item[0].pk)
        )
    ]


def reviews_max_score(call, reviews):
    """The highest score ``reviews``, of ``call``, could have; None when
    they sum different numbers of criteria, and so have different ones."""
    highest = {
        call.review_scale.total_max(len(criteria_scores or {}))
        for criteria_scores in reviews.values_list("criteria_scores", flat=True)
    }
    return highest.pop() if len(highest) == 1 else None


def step_max_score(instance):
    """The highest score ``step_score`` could give: of the step's reviews,
    else of the rating questions of its form -- their sum on a call that sums
    its criteria, else what they have in common. None when a question sets no
    highest value, or a mean is taken over different ones."""
    call_step = instance.call_step
    call = instance.proposal.round.call
    reviews = _submitted_reviews(counted_contributions(instance))
    if reviews.filter(summary_score__isnull=False).exists():
        return call.review_scale.total_max(len(call_step.criteria.all()))
    checklist = call_step.checklist
    if checklist is None:
        return None
    highest = [
        review_scale.effective_scale(question, call, checklist)[1]
        for question in checklist.questions.filter(
            question_type=QuestionTypes.RATING, parent__isnull=True
        )
    ]
    if not highest or None in highest:
        return None
    if call.review_scale.sums:
        return sum(highest)
    return highest[0] if len(set(highest)) == 1 else None


def contribution_scores(instance) -> list[float]:
    """The score each of ``instance``'s counted contributions gave the
    proposal, as ``step_score`` reads them: a submitted review's summary
    score, else that of the ``rating`` answers in the contribution's
    completion of the step's form. Contributions without one are left out."""
    counted = list(counted_contributions(instance))
    if not counted:
        return []
    scores = {}
    for review in (
        _submitted_reviews(counted)
        .filter(summary_score__isnull=False)
        .select_related("contribution")
    ):
        scores[review.contribution.pk] = float(review.summary_score)
    unscored = [c.pk for c in counted if c.pk not in scores]
    for pk, ratings in _rating_answers(instance, unscored).items():
        scores[pk] = _form_score(instance, list(ratings.values()))
    return [scores[c.pk] for c in counted if c.pk in scores]


def score_spread(instance) -> float | None:
    """How far apart the scores of ``instance``'s contributions lie: the
    highest less the lowest; None with fewer than two."""
    scores = contribution_scores(instance)
    if len(scores) < 2:
        return None
    return max(scores) - min(scores)


def unanswered_required_questions(instance):
    """Required questions of the step's form no contribution has answered.

    A step whose form is the call's compliance checklist also counts the
    applicant's answers to it, which stay on the proposal: before steps had
    contributions, such a step read exactly those.

    Each contributor sees the questions their own answers show, so a question
    stays open while it is shown to any of them and nobody has answered it. A
    draft, or an unticked confirmation, is not an answer.
    """
    checklist = instance.call_step.checklist
    completions = list(contribution_completions(instance))
    proposal = instance.proposal
    if checklist.id == proposal.round.call.compliance_checklist_id:
        compliance = proposal.get_checklist_completion_for(checklist)
        if compliance is not None:
            completions.append(compliance)
    answers_by_completion = defaultdict(list)
    for answer in checklist_models.Answer.objects.filter(completion__in=completions):
        answers_by_completion[answer.completion_id].append(answer)
    questions = list(checklist.get_visibility_questions())
    answered = set()
    shown_required = set()
    for completion in completions or [
        blank_form(models.StepContribution(proposal_step=instance), checklist)
    ]:
        answers = checklist_utils.latest_answers_by_question(
            answers_by_completion[completion.pk] if completion.pk else []
        )
        # Every completion here is of this form: spare a query for each.
        completion.checklist = checklist
        progress = completion.get_progress(answers, questions)
        answered |= progress.answered_question_ids
        shown_required |= progress.unanswered_required_question_ids
    return checklist.questions.filter(id__in=shown_required - answered)


def form_blocks_completion(call_step) -> bool:
    """Whether the step's form, unanswered, stops completing it: a required
    one. A round step's form is answered in its round reports, which are
    submitted only once it is, so it blocks nothing here."""
    return bool(
        call_step.checklist_id
        and call_step.checklist_required
        and not call_step.round_scoped
    )


def blocking_required_questions(instance, call_step=None):
    """The required questions of the step's form left unanswered that stop
    anyone completing it other than by declining, a call manager included
    (``workflow_service._enforce_step_gates``): none unless the form is
    required (``form_blocks_completion``). ``call_step`` is the instance's,
    when the caller holds it."""
    if not form_blocks_completion(call_step or instance.call_step):
        return checklist_models.Question.objects.none()
    return unanswered_required_questions(instance)


def open_offering_slots(instance, call_step=None) -> int:
    """How many requested offerings of a per-offering step are still to be
    assessed: it completes, other than by declining, once each offering's own
    slot is in or taken out of the work, and so is an additional assessment
    reopened to be revised (``awaited_q``)."""
    if not (call_step or instance.call_step).per_requested_offering:
        return 0
    return (
        instance.contributions.filter(
            awaited_q(),
            requested_offering__isnull=False,
            status__in=OPEN_CONTRIBUTION_STATUSES,
        )
        .values("requested_offering_id")
        .distinct()
        .count()
    )


def has_own_work(call_step) -> bool:
    return (
        call_step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS
        or call_step.collects_contributions
    )


def work_noun(call_step) -> str:
    """What the step's gates count as its work (``gate_work``): a review on
    a step of reviews or without contributors, a contribution otherwise."""
    if call_step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS:
        return "review"
    return "contribution" if call_step.collects_contributions else "review"


def gate_work(instance, call_step=None):
    """The submitted reviews a step's gates read, how much work came in, and
    what to call it.

    On a step with contributors, this step's own work; on a step without,
    the proposal's submitted reviews, as before steps had contributions.
    """
    call_step = call_step or instance.call_step
    if call_step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS:
        # A reviewer's contribution is their review.
        submitted = models.Review.objects.filter(
            contribution__proposal_step=instance,
            contribution__status=Statuses.SUBMITTED,
            state=models.Review.States.SUBMITTED,
        )
        return submitted, submitted.count(), f"{work_noun(call_step)}s"
    if call_step.collects_contributions:
        submitted_contributions = counted_contributions(instance)
        submitted = models.Review.objects.filter(
            contribution__in=submitted_contributions,
            state=models.Review.States.SUBMITTED,
        )
        return submitted, submitted_contributions.count(), f"{work_noun(call_step)}s"
    submitted = instance.proposal.review_set.filter(
        state=models.Review.States.SUBMITTED
    )
    return submitted, submitted.count(), f"{work_noun(call_step)}s"


def work_shortfall(instance, call_step=None, work=None):
    """``(count, required, noun)`` while the step has less work in than its
    ``min_contributions`` (``gate_work``, or ``work`` where the caller has
    it), which stops completing it other than by declining; None
    otherwise."""
    call_step = call_step or instance.call_step
    required = call_step.min_contributions
    if required is None:
        return None
    _, count, noun = work or gate_work(instance, call_step)
    return (count, required, noun) if count < required else None


def format_score(score) -> str:
    return "none yet" if score is None else f"{float(score):.2f}"


def gate_score(instance, call_step=None, work=None):
    """The score ``instance``'s ``min_score_threshold`` is checked against,
    and the input step instance it comes from (None: not an input step).

    A step without contributors that reads input steps takes the score of
    the latest completed input step that has one (``step_score``): a
    consensus grading made after the experts' reviews outranks them, and
    the reviews count when no grading was made. Otherwise -- no input step
    scored the proposal, the step has none, or it has work of its own -- the
    average of the reviews ``gate_work`` reads (``work`` where the caller
    has it), as before.
    """
    call_step = call_step or instance.call_step
    if not has_own_work(call_step):
        for source in reversed(list(input_instances(instance))):
            if source.status != WorkflowStepInstanceStatuses.COMPLETED:
                continue
            score = step_score(source)
            if score is not None:
                return score, source
    submitted, _, _ = work or gate_work(instance, call_step)
    return submitted.aggregate(avg=Avg("summary_score"))["avg"], None


def gate_max_score(instance, source, work=None):
    """The highest value the score ``gate_score`` gave ``instance``, from
    the input step ``source`` if any, could have; None when it has no one
    highest value."""
    if source is not None:
        return step_max_score(source)
    submitted, _, _ = work or gate_work(instance)
    return reviews_max_score(
        instance.proposal.round.call, submitted.filter(summary_score__isnull=False)
    )


def score_shortfall(instance, call_step=None, work=None):
    """``(score, source, threshold)`` while the step's score (``gate_score``,
    given ``work`` where the caller has it) is below its
    ``min_score_threshold``, which stops completing it other than by
    declining; None otherwise."""
    call_step = call_step or instance.call_step
    threshold = call_step.min_score_threshold
    if threshold is None:
        return None
    score, source = gate_score(instance, call_step, work)
    if score is None and unscored_by_track(instance):
        return None
    if score is None or score < threshold:
        return score, source, threshold
    return None


def unscored_by_track(instance) -> bool:
    """Whether nobody scores the proposal because of its evaluation track:
    the steps where people evaluate it as a whole were skipped, one at least
    for its track. A minimum score of the allocation decision does not apply
    then, or no proposal of such a track could be awarded."""
    if not instance.is_allocation_decision:
        return False
    evaluating = [
        earlier
        for earlier in models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id=instance.proposal_id,
            run__isnull=True,
            call_step__kind=StepKinds.ASSESSMENT,
            call_step__per_requested_offering=False,
        )
        # What comes after the decision scores nothing for it.
        .filter(
            Q(order__lt=instance.order) | Q(order=instance.order, id__lt=instance.pk)
        )
        .select_related("call_step")
        if has_own_work(earlier.call_step)
    ]
    skipped = WorkflowStepInstanceStatuses.SKIPPED
    return all(earlier.status == skipped for earlier in evaluating) and any(
        # One disabled when the proposal was submitted never ended.
        TRACKS in (earlier.run_condition or {}) and earlier.completed_at is not None
        for earlier in evaluating
    )


def lapse_dropped(instance):
    """Close the open work of a step the proposal no longer runs, its
    evaluation track having changed. It comes back with the step
    (``reopen_dropped``)."""
    open_ = instance.contributions.filter(status__in=OPEN_CONTRIBUTION_STATUSES)
    change_requests.close_open_of_contributions(
        open_, ChangeRequestResolutions.CANCELLED
    )
    open_.update(status=LAPSED, modified=timezone.now())


def reopen_dropped(instance):
    """Bring back the work ``lapse_dropped`` closed, for those who may still
    contribute. A review closed then stays closed: its reviewer was told."""

    def may_go_on(slot):
        if slot.is_additional:
            return not _author_is_out(slot)
        if slot.requested_offering_id is not None:
            return True
        return slot.contributor is not None and may_contribute(
            slot.contributor, instance
        )

    lapsed = instance.contributions.filter(status=LAPSED, review__isnull=True)
    current = [
        slot.pk
        for slot in lapsed.select_related("contributor", "requested_offering")
        if may_go_on(slot)
    ]
    lapsed.filter(pk__in=current).update(
        status=Statuses.PENDING, due_at=None, lapsed_at=None, modified=timezone.now()
    )


def can_be_declined(call_step) -> bool:
    """Whether completing the step may decline the proposal: that outcome
    passes every gate of ``workflow_service._enforce_step_gates``."""
    return WorkflowStepOutcomes.DECLINED in call_step.allowed_outcomes


def completion_conditions(call_step, reads_score=False) -> list[str]:
    """What the step's settings require before anyone completes it other than
    by declining, each to follow "once": the gates of
    ``workflow_service._enforce_step_gates`` past its form -- its requested
    offerings assessed, a minimum of work in and, for a reader of the step's
    score (``reads_score``), a minimum score.

    From the settings alone, never from where the step stands: the reason
    a step waits is read by its evaluators too, who may not learn whether
    its score passes, nor how their peers' work stands. Nor whether the step
    has a score threshold at all, as its settings show the call team alone
    (``permissions.user_can_view_step_scores``): without ``reads_score``
    the score is left out entirely.
    """
    conditions = []
    if call_step.per_requested_offering:
        conditions.append("the requested offerings are assessed")
    if call_step.allows_additional_assessments:
        conditions.append("one assessment is picked for each offering that has several")
    minimum = call_step.min_contributions
    if minimum:
        noun = work_noun(call_step)
        conditions.append(
            f"a {noun} is submitted"
            if minimum == 1
            else f"{minimum} {noun}s are submitted"
        )
    if reads_score and call_step.min_score_threshold is not None:
        conditions.append(
            f"its score reaches {format_score(call_step.min_score_threshold)}"
        )
    return conditions


def completion_may_be_gated(call_step) -> bool:
    """Whether the step's settings let a gate stop a call manager acting on
    it at all, for a list that cannot afford the queries.

    A required form does, whatever the outcome: homeport disables
    completing the step until it is answered. Every other gate
    (``completion_conditions``) leaves declining open, so it holds the
    manager only on a step that cannot be declined.
    """
    if form_blocks_completion(call_step):
        return True
    if can_be_declined(call_step):
        return False
    return bool(
        call_step.per_requested_offering
        or call_step.min_contributions
        or call_step.min_score_threshold is not None
    )


def adopt_proposal_answers(proposal):
    """Move answers to a step's form kept on the proposal into contributions.

    Answers written before steps had contributions -- an older export, a
    demo preset -- sit on the proposal's completion of the form, told apart
    by their user. Each answering user gets a contribution of their own on
    the proposal's first step using that form, and their answers move to it
    unchanged: submitted on a step that is over, open on one still to
    finish. The applicant's compliance answers stay on the proposal.
    Each proposal's answers move together or not at all. Returns the
    number of answers moved.
    """
    call = proposal.round.call
    completions = checklist_models.ChecklistCompletion.objects.filter(
        scope_content_type=ContentType.objects.get_for_model(models.Proposal),
        scope_object_id=proposal.id,
    )
    if call.compliance_checklist_id:
        completions = completions.exclude(checklist_id=call.compliance_checklist_id)
    moved = 0
    with transaction.atomic():
        for completion in completions:
            moved += _adopt_completion(proposal, completion)
    return moved


ANSWER_COPY_FIELDS = (
    "question_id",
    "answer_data",
    "requires_review",
    "reviewed_by_id",
    "reviewed_at",
    "review_notes",
)


def _adopt_completion(proposal, completion):
    # Every step using the form read the proposal's answers to it, so each
    # that ran gets them: the first step's completion takes them, the others
    # a copy.
    instances = list(
        proposal.workflow_step_instances.filter(
            call_step__checklist_id=completion.checklist_id
        )
        .exclude(status=WorkflowStepInstanceStatuses.SKIPPED)
        .order_by("order", "id")
    )
    if not instances:
        return 0
    moved = 0
    answers = checklist_models.Answer.objects.filter(completion=completion)
    for user_id in answers.values_list("user_id", flat=True).distinct():
        first_target = None
        for instance in instances:
            target = _adopting_completion(instance, user_id, completion.checklist)
            if first_target is None:
                first_target = target
                moved += answers.filter(user_id=user_id).update(completion=target)
            else:
                _copy_answers(first_target, target, user_id)
            target.update_completion_status()
    if not answers.exists():
        completion.delete()
    return moved


def _adopting_completion(instance, user_id, checklist):
    """``user_id``'s completion of ``checklist`` in their contribution to
    ``instance``, both made if missing."""
    finished = instance.status in (
        WorkflowStepInstanceStatuses.COMPLETED,
        WorkflowStepInstanceStatuses.EXPIRED,
    )
    # By id: the answers of a user deactivated since still move.
    contribution, _ = models.StepContribution.objects.get_or_create(
        proposal_step=instance,
        contributor_id=user_id,
        requested_offering=None,
        review=None,
        defaults={
            "due_at": instance.deadline,
            "status": Statuses.SUBMITTED if finished else Statuses.PENDING,
            "submitted_at": timezone.now() if finished else None,
        },
    )
    return contribution.ensure_checklist_completion(checklist)


def _copy_answers(source, target, user_id):
    """Copy ``user_id``'s answers from one completion to another verbatim:
    bulk_create, so Answer.save() does not reprocess them."""
    have = set(
        target.answers.filter(user_id=user_id).values_list("question_id", flat=True)
    )
    checklist_models.Answer.objects.bulk_create(
        checklist_models.Answer(
            completion=target,
            user_id=user_id,
            **{field: getattr(answer, field) for field in ANSWER_COPY_FIELDS},
        )
        for answer in source.answers.filter(user_id=user_id)
        if answer.question_id not in have
    )


# =============================================================================
# Submitting
# =============================================================================


def derive_step_outcome(instance):
    """The step outcome its counted contributions add up to, or None.

    Any rejected contribution makes the step infeasible; accepted and
    conditionally accepted ones make it feasible. Only those that count
    (``counted_contributions``) have a say.
    """
    outcomes = set(counted_contributions(instance).values_list("outcome", flat=True))
    if not outcomes:
        return None
    if outcomes & NEGATIVE_CONTRIBUTION_OUTCOMES:
        return WorkflowStepOutcomes.INFEASIBLE
    return WorkflowStepOutcomes.FEASIBLE


def _validate_outcome(call_step, outcome, conditions):
    allowed = call_step.contribution_outcomes
    if allowed:
        if not outcome:
            raise ContributionError(
                f"An outcome is required: one of {', '.join(allowed)}."
            )
        if outcome not in allowed:
            raise ContributionError(
                f"'{outcome}' is not an outcome of this step's contributions; "
                f"use one of {', '.join(allowed)}."
            )
        if (
            outcome == ContributionOutcomes.CONDITIONALLY_ACCEPTED
            and not (conditions or "").strip()
        ):
            raise ContributionError("A conditional acceptance needs its conditions.")
        return
    if outcome and outcome not in call_step.allowed_outcomes:
        raise ContributionError(
            f"'{outcome}' is not an outcome of this step; use one of "
            f"{', '.join(call_step.allowed_outcomes)}."
        )


def requested_component_types(proposal_id, requested_offering_id) -> set[str]:
    """The component types ``proposal`` requests amounts of from the
    requested offering: the keys of its requests' limits."""
    types = set()
    for limits in models.RequestedResource.objects.filter(
        proposal_id=proposal_id, requested_offering_id=requested_offering_id
    ).values_list("limits", flat=True):
        types.update(limits or {})
    return types


def requested_component_types_by_offering(proposal_id) -> dict[int, set[str]]:
    """``requested_component_types`` of every offering ``proposal`` requests,
    by the requested offering's id, in one query."""
    by_offering: dict[int, set[str]] = {}
    for offering_id, limits in models.RequestedResource.objects.filter(
        proposal_id=proposal_id
    ).values_list("requested_offering_id", "limits"):
        by_offering.setdefault(offering_id, set()).update(limits or {})
    return by_offering


def prefetch_recommendable_components(contributions):
    """Load in bulk the plans and components that
    ``recommendable_component_types`` reads of the slots that record
    recommended amounts; nothing when there are none."""
    prefetch_related_objects(
        [
            c
            for c in contributions
            if c.is_per_offering
            and c.proposal_step.call_step.collects_recommended_amounts
        ],
        "requested_offering__offering__components",
        "requested_offering__plan__offering__components",
        "requested_offering__plan__components__component",
    )


def _recommendable_components(
    contribution, requested: set[str] | None = None
) -> tuple[dict, list[str]]:
    """The requested offering's requestable components, by type, and the
    sorted types of those the proposal requests an amount of: the ones a
    recommended amount may be given of.

    ``requested``, the types the proposal requests of the offering, saves
    looking them up when the caller already has them."""
    requested_offering = contribution.requested_offering
    components = requested_offering.requestable_components()
    if requested is None:
        requested = requested_component_types(
            contribution.proposal_step.proposal_id, requested_offering.pk
        )
    return components, sorted(set(components) & requested)


def recommendable_component_types(
    contribution, requested: set[str] | None = None
) -> list[str]:
    """The component types the hosting entity of ``contribution``'s
    offering may recommend an amount of: those its offering bills by the
    limit under the call's plan and the proposal requests an amount of
    (what ``clean_recommended_limits`` accepts), sorted."""
    return _recommendable_components(contribution, requested)[1]


def still_requested(recommended_limits, requested_types) -> dict:
    """The recommended amounts of the components still requested: a change
    of the request after the assessment may have dropped one. What was
    recorded stays as it was; this is what is shown or carried on."""
    return {
        component_type: amount
        for component_type, amount in (recommended_limits or {}).items()
        if component_type in requested_types
    }


def clean_recommended_limits(contribution, limits) -> dict:
    """``limits`` as ``contribution`` may record them as its recommended
    amounts, or a ``ContributionError``.

    Only a per-offering slot of a step collecting recommended amounts
    records any. Each key is a component the proposal requests of the
    slot's offering -- one the offering bills by its limit under the call's
    plan, with an amount in the proposal's request -- and each amount a
    non-negative number in the units of the request's limits, no finer than
    the component accepts. Empty when none are given.
    """
    if not limits:
        return {}
    call_step = contribution.proposal_step.call_step
    if not (call_step.collects_recommended_amounts and contribution.is_per_offering):
        raise ContributionError("This step records no recommended amounts.")
    if not isinstance(limits, dict):
        raise ContributionError("Recommended amounts are given per component.")
    requested_offering = contribution.requested_offering
    components, allowed = _recommendable_components(contribution)
    cleaned = {}
    for component_type, amount in limits.items():
        if component_type not in allowed:
            raise ContributionError(
                f"'{component_type}' is not a component the proposal requests "
                f"of {requested_offering.offering.name}; recommend an amount of "
                f"{', '.join(allowed) if allowed else 'none'}."
            )
        if isinstance(amount, bool) or not isinstance(amount, int | float | Decimal):
            raise ContributionError(
                f"The recommended amount of {component_type} must be a number."
            )
        if not math.isfinite(amount):
            raise ContributionError(
                f"The recommended amount of {component_type} must be a finite number."
            )
        if amount < 0:
            raise ContributionError(
                f"The recommended amount of {component_type} cannot be negative."
            )
        # No finer than the component's limits may be, as an order holds
        # them (the catalog's limit precision rule).
        places = components[component_type].component.limit_decimal_places or 0
        try:
            finer = Decimal(str(amount)) != round(Decimal(str(amount)), places)
        except InvalidOperation:
            # More digits than the decimal context holds: no real amount.
            raise ContributionError(
                f"The recommended amount of {component_type} is out of range."
            )
        if finer:
            raise ContributionError(
                f"The recommended amount of {component_type} "
                + (
                    "must be a whole number."
                    if places == 0
                    else f"cannot have more than {places} decimal places."
                )
            )
        cleaned[component_type] = (
            int(amount) if amount == int(amount) else float(amount)
        )
    return cleaned


def recommendations(access, proposal_ids) -> dict:
    """The submitted recommended amounts of the proposals' evaluation that
    ``access``'s user reads (``Access.reads_recommended_limits``):
    proposal id -> requested offering id -> the contribution recommending
    them. Where several steps recommend amounts of one offering, the latest
    step's stand. One query for all the proposals."""
    rows = (
        models.StepContribution.objects.filter(
            standing_q(),
            proposal_step__proposal_id__in=proposal_ids,
            proposal_step__call_step__collects_recommended_amounts=True,
            proposal_step__call_step__phase=WorkflowPhases.EVALUATION,
            requested_offering__isnull=False,
            status=Statuses.SUBMITTED,
        )
        .exclude(recommended_limits={})
        .select_related(
            "proposal_step__call_step",
            "proposal_step__proposal__round__call",
            "requested_offering",
        )
        .order_by("proposal_step__order", "proposal_step_id", "created", "id")
    )
    result = {pk: {} for pk in proposal_ids}
    for contribution in rows:
        if access.reads_recommended_limits(contribution):
            result[contribution.proposal_step.proposal_id][
                contribution.requested_offering_id
            ] = contribution
    return result


def _announce_submitted(contribution):
    # notification_rules reads the permissions module, which reads this one.
    from waldur_mastermind.proposal import notification_rules

    notification_rules.dispatch_contribution_submitted(contribution)


def _announce_declined(contribution):
    from waldur_mastermind.proposal import notification_rules

    notification_rules.dispatch_contribution_declined(contribution)


def submit(
    contribution, user, outcome="", conditions="", comment="", recommended_limits=None
):
    """Submit a contribution with its outcome; the caller holds its row lock.

    A per-offering slot becomes the submitter's. On a step collecting
    recommended amounts, it records them with its outcome
    (``clean_recommended_limits``); they are fixed with it, until the
    contribution is reopened. The step's form must be
    answered first when it is required, and a step that takes at most
    ``max_contributions`` refuses one more. A review's contribution is never
    submitted here: its status follows the review (``attach_review``).
    """
    instance = contribution.proposal_step
    call_step = instance.call_step
    if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
        raise ContributionError(
            f"The contribution is {contribution.status} and cannot be submitted."
        )
    if contribution.review_id is not None:
        raise ContributionError(
            "This contribution is a review's: it is submitted from the review itself."
        )
    _validate_outcome(call_step, outcome, conditions)
    recommended_limits = clean_recommended_limits(contribution, recommended_limits)
    if call_step.checklist_id and call_step.checklist_required:
        count = len(
            form_progress(
                contribution, call_step.checklist
            ).unanswered_required_question_ids
        )
        if count:
            raise ContributionError(
                f"{count} required "
                f"{'question is' if count == 1 else 'questions are'} unanswered."
            )
    if call_step.max_contributions is not None:
        submitted = counted_contributions(instance).exclude(pk=contribution.pk).count()
        if submitted >= call_step.max_contributions:
            raise ContributionError(
                f"The step takes at most {call_step.max_contributions} "
                "contributions, and has them."
            )
    contribution.status = Statuses.SUBMITTED
    contribution.outcome = outcome or ""
    contribution.conditions = conditions or ""
    contribution.recommended_limits = recommended_limits
    contribution.comment = comment or ""
    contribution.submitted_at = timezone.now()
    if contribution.contributor_id is None:
        contribution.contributor = user
    if contribution.delegate_id is not None and contribution.delegate_id != user.pk:
        # Someone else wrote it -- a call manager in the delegate's place, or
        # its holders once the delegate was no longer eligible: the record
        # says who it was handed to only when they wrote it.
        _clear_delegation(contribution)
    contribution.save(
        update_fields=[
            "status",
            "outcome",
            "conditions",
            "recommended_limits",
            "comment",
            "submitted_at",
            "contributor",
            *DELEGATION_FIELDS,
            "modified",
        ]
    )
    if contribution.is_per_offering and (
        instance.status == WorkflowStepInstanceStatuses.ACTIVE
    ):
        # The pick was made without this one.
        clear_pick(contribution)
    # A reopened contribution handed in again closes its reopening.
    change_requests.close_open_of_contributions(
        [contribution], ChangeRequestResolutions.SUBMITTED, user
    )
    _announce_submitted(contribution)
    return contribution


# =============================================================================
# Several assessments of one offering
# =============================================================================


def clear_pick(contribution):
    """Undo the pick among the assessments of ``contribution``'s offering at
    its step. The caller holds the step's row lock."""
    models.StepContribution.objects.filter(
        proposal_step_id=contribution.proposal_step_id,
        requested_offering_id=contribution.requested_offering_id,
        is_picked=True,
    ).update(is_picked=False, picked_by=None, picked_at=None)
    contribution.is_picked = False
    contribution.picked_by = None
    contribution.picked_at = None


def may_pick(user, contribution, access=None) -> bool:
    """Whether ``user`` may pick ``contribution`` as the assessment that
    stands: a submitted one of an active step, whose offering has others."""
    access = access or Access(user)
    instance = contribution.proposal_step
    if (
        not contribution.is_per_offering
        or contribution.is_picked
        or contribution.status != Statuses.SUBMITTED
        or instance.status != WorkflowStepInstanceStatuses.ACTIVE
    ):
        return False
    submitted = [
        row
        for row in access.assessments(instance)
        if row["requested_offering_id"] == contribution.requested_offering_id
        and row["status"] == Statuses.SUBMITTED
    ]
    return len(submitted) > 1 and access.picks_for(contribution)


def pick(contribution, user):
    """Let ``contribution`` stand for its offering: its outcome, conditions
    and recommended amounts are the offering's. The caller holds the row
    locks of its proposal and step, and has asked ``may_pick``."""
    clear_pick(contribution)
    contribution.is_picked = True
    contribution.picked_by = user
    contribution.picked_at = timezone.now()
    contribution.save(update_fields=["is_picked", "picked_by", "picked_at", "modified"])
    return contribution


def may_add_assessment(user, slot, access=None) -> bool:
    """Whether ``user`` may add an assessment of their own beside ``slot``,
    an offering's own one: a member of the offering's team who has written
    none yet, on an active step that takes them, until its deadline. Not of
    an offering whose own slot was taken out of the work: it would bring the
    offering back in."""
    access = access or Access(user)
    instance = slot.proposal_step
    if (
        not slot.is_per_offering
        or slot.is_additional
        or slot.status in CLOSED_CONTRIBUTION_STATUSES
        or not instance.call_step.allows_additional_assessments
        or instance.status != WorkflowStepInstanceStatuses.ACTIVE
        or (instance.deadline and instance.deadline <= timezone.now())
        or access.on_applicant_team(instance.proposal)
        or not access.on_team(slot.requested_offering)
        or access.has_conflict(instance.proposal)
    ):
        return False
    return not any(
        row["requested_offering_id"] == slot.requested_offering_id
        and row["contributor_id"] == user.pk
        # One taken out of the work -- by them, or when the step was over
        # before it was active again -- may be written after all.
        and row["status"] not in CLOSED_CONTRIBUTION_STATUSES
        for row in access.assessments(instance)
    )


def add_assessment(slot, user):
    """Open an assessment of ``user``'s own beside ``slot``, or the one of
    theirs taken out of the work earlier. The caller holds the step's row
    lock and has asked ``may_add_assessment``."""
    assessment, created = models.StepContribution.objects.get_or_create(
        proposal_step=slot.proposal_step,
        requested_offering=slot.requested_offering,
        contributor=user,
        is_additional=True,
        defaults={"due_at": slot.proposal_step.deadline},
    )
    if not created:
        # Its answers are kept; the verdict it was withdrawn with is not.
        assessment.status = Statuses.PENDING
        assessment.outcome = ""
        assessment.conditions = ""
        assessment.recommended_limits = {}
        assessment.submitted_at = None
        assessment.due_at = slot.proposal_step.deadline
        assessment.extended_at = None
        assessment.lapsed_at = None
        assessment.sent_notifications = []
        assessment.save(
            update_fields=[
                "status",
                "outcome",
                "conditions",
                "recommended_limits",
                "submitted_at",
                "due_at",
                "extended_at",
                "lapsed_at",
                "sent_notifications",
                "modified",
            ]
        )
    return assessment


def _stood_in(contribution) -> bool:
    """Whether the additional assessment ``contribution`` was in for its
    offering: submitted, or reopened to be revised."""
    return contribution.status == Statuses.SUBMITTED or (
        contribution.status in OPEN_CONTRIBUTION_STATUSES
        and open_reopening(contribution) is not None
    )


def _author_is_out(contribution) -> bool:
    """Whether the author of the additional assessment ``contribution`` can no
    longer write it: they left the offering's team, say, or have a conflict
    of interest."""
    author = contribution.contributor
    return (
        author is None
        or not author.is_active
        or not Access(author).owns_slot(contribution)
    )


def _time_to_ask_again(instance, taken_out):
    """``(due_at, extended_at)`` of an own slot of ``instance`` opened again:
    due with the step, or, once the step only waits past its deadline, given
    time of its own -- it would lapse at once, and the step be over with the
    offering unassessed. The latest of the dates given to those ``taken_out``
    and of the step's duration, as long as it ran at first without one."""
    now = timezone.now()
    if instance.deadline is None or instance.deadline > now:
        return instance.deadline, None
    round_step = round_reports.round_step_of(
        instance.proposal.round, instance.call_step
    )
    duration, _ = round_schedule.duration_of(instance.call_step, round_step)
    if duration:
        due_at = round_schedule.calendar_of(instance).due_after(now, duration)
    else:
        ran = instance.deadline - (instance.started_at or instance.deadline)
        due_at = now + max(ran, timedelta(days=1))
    return max([due_at, *(c.due_at for c in taken_out if c.due_at)]), now


def _ask_own_again(taken_out):
    """Open again the own slots of the offerings left without any assessment
    now that the additional ones ``taken_out`` no longer stand in for them:
    an active step would complete with nobody having assessed them. The
    caller holds the steps' row locks."""
    by_offering = defaultdict(list)
    for taken in taken_out:
        by_offering[taken.proposal_step_id, taken.requested_offering_id].append(taken)
    for (step_id, offering_id), theirs in by_offering.items():
        assessments = models.StepContribution.objects.filter(
            proposal_step=step_id,
            proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE,
            requested_offering=offering_id,
        )
        if assessments.filter(
            Q(status=Statuses.SUBMITTED)
            | Q(status__in=OPEN_CONTRIBUTION_STATUSES) & awaited_q()
        ).exists():
            continue
        own = (
            assessments.filter(
                is_additional=False, status__in=CLOSED_CONTRIBUTION_STATUSES
            )
            .select_related(
                "proposal_step__call_step", "proposal_step__proposal__round"
            )
            .first()
        )
        if own is None:
            continue
        own.status = Statuses.PENDING
        own.due_at, own.extended_at = _time_to_ask_again(own.proposal_step, theirs)
        own.lapsed_at = None
        own.sent_notifications = []
        own.save(
            update_fields=[
                "status",
                "due_at",
                "extended_at",
                "lapsed_at",
                "sent_notifications",
                "modified",
            ]
        )


def _step_was_decided_on(contribution) -> bool:
    """Whether ``contribution``, revised after its step, is the one of its
    offering's several assessments the step was decided on: the one picked,
    or the one that stood without a pick."""
    if contribution.is_picked:
        return True
    if not contribution.is_per_offering or not is_being_revised(contribution):
        return False
    others = models.StepContribution.objects.filter(
        proposal_step=contribution.proposal_step_id,
        requested_offering=contribution.requested_offering_id,
    ).exclude(pk=contribution.pk)
    if others.filter(is_picked=True).exists():
        return False
    if contribution.is_additional:
        return (
            not others.filter(is_additional=False)
            .exclude(status__in=CLOSED_CONTRIBUTION_STATUSES)
            .exists()
        )
    # Another being revised at the same time counts: it was submitted too.
    return others.exclude(status__in=CLOSED_CONTRIBUTION_STATUSES).exists()


def decline(contribution, user, comment=""):
    """Take a contribution out of the step's work.

    Its contributor declines a per-person slot, or takes back an additional
    assessment of theirs; the call's managers withdraw any open
    contribution. A per-offering slot is the offering's, so its
    team cannot decline it. A review's contribution follows its review:
    only the call's managers withdraw it, which ``attach_review`` leaves
    alone.
    """
    if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
        raise ContributionError(
            f"The contribution is {contribution.status} and cannot be declined."
        )
    oversees = oversees_step(user, contribution.proposal_step.proposal)
    if contribution.review_id is not None and not oversees:
        raise ContributionError(
            "This contribution is a review's. Reject the review itself instead."
        )
    if contribution.delegate_id is not None and contribution.delegate_id == user.pk:
        # The person it was handed to hands it back to its holders.
        _clear_delegation(contribution)
        contribution.status = Statuses.PENDING
        contribution.save(update_fields=["status", *DELEGATION_FIELDS, "modified"])
        return contribution
    if _step_was_decided_on(contribution):
        # Taken out, it would leave its offering without the assessment the
        # step was decided on, or with another in its place.
        raise ContributionError(
            "This assessment is the one that stands for its offering: submit "
            "it again, or it stands as it was submitted."
        )
    # The call's managers may take the offering out of the work with it. Its
    # author takes back their own assessment, not the offering, and one its
    # author cannot write any more is no judgement of the offering.
    asks_own_again = (
        contribution.is_additional
        and _stood_in(contribution)
        and (contribution.contributor_id == user.pk or _author_is_out(contribution))
    )
    if oversees:
        contribution.status = Statuses.WITHDRAWN
    elif contribution.contributor_id == user.id and (
        contribution.is_additional or not contribution.is_per_offering
    ):
        contribution.status = Statuses.DECLINED
    else:
        raise ContributionError(
            "Only the call's managers can withdraw a per-offering contribution."
        )
    if comment:
        contribution.comment = comment
    contribution.save(update_fields=["status", "comment", "modified"])
    change_requests.close_open_of_contributions(
        [contribution], ChangeRequestResolutions.WITHDRAWN, user
    )
    if asks_own_again:
        _ask_own_again([contribution])
    if contribution.status == Statuses.DECLINED and not contribution.is_additional:
        # A withdrawal is the call managers' own doing, and nobody waits for
        # an additional assessment: nobody is told.
        _announce_declined(contribution)
    return contribution


# =============================================================================
# Delegating a slot
# =============================================================================

DELEGATION_FIELDS = (
    "delegate",
    "delegated_by",
    "delegated_at",
    "coi_declaration_text",
)


def delegation_target(call_step):
    """``(target, parameter)`` of who the step's slots can be handed to; a
    value that names nobody known hands them to nobody."""
    try:
        return parse_delegation_target(call_step.delegable_to)
    except ValueError:
        return DelegationTargets.NONE, None


def is_eligible_delegate(user, contribution) -> bool:
    """Whether ``user`` may take ``contribution`` over, as the step's
    ``delegable_to`` says: on a per-offering step, anyone with a role on the
    slot's own offering -- never on another one the proposal requests; on a
    step of per-person slots, a holder of the evaluator role it names on the
    proposal other than the slot's own holder. Never someone on the applicant
    team or with a conflict of interest with the proposal on record.

    Asked again on every use, so whoever loses their standing loses the slot
    with it, and the slot returns to its holders.
    """
    if user is None or user.is_anonymous or not user.is_active:
        return False
    if contribution.review_id is not None or contribution.is_additional:
        return False
    instance = contribution.proposal_step
    call_step = instance.call_step
    proposal = instance.proposal
    target, _ = delegation_target(call_step)
    if target == DelegationTargets.NONE:
        return False
    if target == DelegationTargets.OFFERING_TEAM and not contribution.is_per_offering:
        return False
    if target == DelegationTargets.PROPOSAL_ROLE and (
        contribution.is_per_offering or contribution.contributor_id == user.pk
    ):
        return False
    if proposal_roles.is_on_applicant_team(user, proposal):
        return False
    if proposal_roles.recorded_conflicts(user, proposal).exists():
        return False
    if target == DelegationTargets.OFFERING_TEAM:
        return (
            offering_role_holder_ids(contribution.requested_offering.offering_id)
            .filter(user_id=user.pk)
            .exists()
        )
    return (
        proposal_role_holders(proposal, call_step.delegable_to)
        .filter(pk=user.pk)
        .exists()
    )


def effective_delegate_id(contribution):
    """The id of the person ``contribution`` is handed to while they may
    take it over, else None: the slot is then its holders' again."""
    if contribution.delegate_id is None:
        return None
    if not is_eligible_delegate(contribution.delegate, contribution):
        return None
    return contribution.delegate_id


def accepted_delegations(user, instance):
    """The open slots of the step ``instance`` handed to ``user`` that they
    accepted and may still take over."""
    slots = list(instance.contributions.filter(delegate=user, status=Statuses.ACCEPTED))
    for slot in slots:
        slot.proposal_step = instance
    return [slot for slot in slots if effective_delegate_id(slot) == user.pk]


def may_delegate(user, contribution, access=None) -> bool:
    """Whether ``user`` may hand ``contribution`` to someone, or take it back.

    An open slot of an active step that can be handed on: by staff and the
    call's managers, and by its holders -- the offering's team, the person
    whose slot it is. Not by the person it is handed to: one hop only.
    """
    access = access or Access(user)
    instance = contribution.proposal_step
    if delegation_target(instance.call_step)[0] == DelegationTargets.NONE:
        return False
    if contribution.review_id is not None or contribution.is_additional:
        return False
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE:
        return False
    if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
        return False
    if access.oversees(instance.proposal):
        return True
    if access.is_delegate(contribution):
        return False
    return access.owns_slot(contribution)


def may_accept(user, contribution, access=None) -> bool:
    """Whether ``user`` is the one ``contribution`` is handed to and has yet
    to accept it, on an active step."""
    access = access or Access(user)
    return (
        contribution.status == Statuses.PENDING
        and contribution.proposal_step.status == WorkflowStepInstanceStatuses.ACTIVE
        and access.is_delegate(contribution)
    )


def delegation_candidates(contribution):
    """The people ``contribution`` can be handed to (``is_eligible_delegate``),
    by name: whoever may hand it on picks one of them. Its current delegate
    stays in the list."""
    instance = contribution.proposal_step
    call_step = instance.call_step
    proposal = instance.proposal
    target, _ = delegation_target(call_step)
    if contribution.review_id is not None or contribution.is_additional:
        return User.objects.none()
    if target == DelegationTargets.OFFERING_TEAM and contribution.is_per_offering:
        users = User.objects.filter(
            id__in=offering_role_holder_ids(contribution.requested_offering.offering_id)
        )
    elif target == DelegationTargets.PROPOSAL_ROLE and not contribution.is_per_offering:
        users = proposal_role_holders(proposal, call_step.delegable_to)
        if contribution.contributor_id:
            users = users.exclude(pk=contribution.contributor_id)
    else:
        return User.objects.none()
    return (
        users.filter(is_active=True)
        .exclude(id__in=conflicted_contributor_ids(proposal))
        .order_by("first_name", "last_name", "username")
    )


def _clear_delegation(contribution):
    contribution.delegate = None
    contribution.delegated_by = None
    contribution.delegated_at = None
    contribution.coi_declaration_text = ""


def delegate(contribution, user, delegate_user):
    """Hand ``contribution`` to ``delegate_user``, or take it back when
    None; the caller holds its row lock. Returns the person it was handed to
    before, if any.

    The slot waits for the delegate to accept it (pending). What was
    written in it stays.
    """
    if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
        raise ContributionError(
            f"The contribution is {contribution.status} and cannot be handed on."
        )
    previous = contribution.delegate if contribution.delegate_id else None
    if delegate_user is None:
        if previous is None:
            raise ContributionError("The contribution is not handed to anyone.")
        _clear_delegation(contribution)
    else:
        if delegate_user.pk == contribution.delegate_id:
            raise ContributionError("The contribution is already handed to them.")
        if not is_eligible_delegate(delegate_user, contribution):
            raise ContributionError("This user cannot take the contribution over.")
        contribution.delegate = delegate_user
        contribution.delegated_by = user
        contribution.delegated_at = timezone.now()
        # The new delegate has declared nothing yet.
        contribution.coi_declaration_text = ""
    contribution.status = Statuses.PENDING
    contribution.save(update_fields=["status", *DELEGATION_FIELDS, "modified"])
    return previous


def accept_delegation(contribution, user, confirms_no_conflict=False):
    """The person ``contribution`` is handed to takes it over; the caller
    holds its row lock. A step asking its evaluators to confirm having no
    conflict of interest asks them too."""
    if not may_accept(user, contribution):
        raise ContributionError(
            "The contribution is not handed to you, or you already accepted it."
        )
    if contribution.proposal_step.call_step.requires_coi_confirmation and not (
        confirms_no_conflict
    ):
        raise ContributionError(
            "Confirm that you have no conflict of interest with the proposal "
            "to take the contribution over."
        )
    contribution.status = Statuses.ACCEPTED
    # The declaration confirmed, as worded now.
    contribution.coi_declaration_text = coi_declarations.for_contribution(contribution)
    contribution.save(update_fields=["status", "coi_declaration_text", "modified"])
    coi_declarations.record_contribution_confirmation(contribution, user)
    return contribution


def submit_completer_form(instance, user):
    """Submit the form ``user`` filled on a step without contributors as they
    complete it: completing such a step is submitting its form, the step's
    output -- a response to reviews, say."""
    if user is None or instance.call_step.collects_contributions:
        return
    now = timezone.now()
    instance.contributions.filter(
        contributor=user,
        requested_offering__isnull=True,
        review__isnull=True,
        status__in=OPEN_CONTRIBUTION_STATUSES,
    ).update(status=Statuses.SUBMITTED, submitted_at=now, modified=now)


def withdraw_open(instance):
    """Withdraw the step's open contributions, once the step is decided."""
    open_ = instance.contributions.filter(status__in=OPEN_CONTRIBUTION_STATUSES)
    change_requests.close_open_of_contributions(
        open_, ChangeRequestResolutions.CANCELLED
    )
    open_.update(status=Statuses.WITHDRAWN, modified=timezone.now())


def withdraw_earlier_reports(instance):
    """Withdraw the submitted contributions of earlier holders of the role
    that writes the report others approve, as the step completes with the one
    of whoever holds it now. They were never approved, and would count again
    once the step is no longer active (``counted_contributions``)."""
    call_step = instance.call_step
    if (
        call_step.approved_by_step_id is None
        or call_step.contributor_source_kind != ContributorSources.PROPOSAL_ROLE
        or not counted_contributions(instance).exists()
    ):
        return
    instance.contributions.filter(
        status=Statuses.SUBMITTED, is_additional=False
    ).exclude(
        contributor__in=step_role_contributors(instance.proposal, call_step)
    ).update(status=Statuses.WITHDRAWN, modified=timezone.now())


def due_from_now(instance):
    """When work on ``instance`` given out now is due: the step's duration
    counted from now. None on a step without one."""
    round_step = round_reports.round_step_of(
        instance.proposal.round, instance.call_step
    )
    duration, _source = round_schedule.duration_of(instance.call_step, round_step)
    if not duration:
        return None
    return round_schedule.calendar_of(instance).due_after(timezone.now(), duration)


def _review_due(instance):
    """When a review taken on now is due: with its step, or on a completed
    one -- an expert added while the report is being approved -- after the
    step's duration, as the step's own date is past or about to be."""
    if (
        instance.status == WorkflowStepInstanceStatuses.COMPLETED
        and instance.deadline is not None
    ):
        due = due_from_now(instance)
        if due is not None:
            return max(due, instance.deadline)
    return instance.deadline


def withdraw_open_of(user, proposal):
    """Withdraw ``user``'s open contributions to the proposal's evaluation,
    once they may no longer evaluate it. A per-offering slot is its
    offering team's, not theirs, and stays open for the rest of the team."""
    open_ = models.StepContribution.objects.filter(
        proposal_step__proposal=proposal,
        contributor=user,
        requested_offering__isnull=True,
        status__in=OPEN_CONTRIBUTION_STATUSES,
    ).exclude(proposal_step__call_step__kind=StepKinds.APPLICANT_ACTION)
    change_requests.close_open_of_contributions(
        open_, ChangeRequestResolutions.WITHDRAWN
    )
    open_.update(status=Statuses.WITHDRAWN, modified=timezone.now())


def withdraw_additional_of(user_ids, proposal, keep=None) -> bool:
    """Withdraw the additional assessments of the users ``user_ids`` on the
    proposal's active steps, the submitted ones too, once they may no longer
    evaluate it: each is a person's, not the team's, and none is left to be
    picked or to stand. An offering left without any is its team's to assess
    again. Whether there was any. What a step that is over was decided on
    stays, and so does ``keep``. The caller holds the row locks of the proposal and its active
    steps."""
    theirs = list(
        models.StepContribution.objects.filter(
            proposal_step__proposal=proposal,
            proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE,
            contributor__in=user_ids,
            is_additional=True,
            status__in=(*OPEN_CONTRIBUTION_STATUSES, Statuses.SUBMITTED),
        ).exclude(pk=keep.pk if keep else None)
    )
    if not theirs:
        return False
    stood_in = [c for c in theirs if _stood_in(c)]
    change_requests.close_open_of_contributions(
        theirs, ChangeRequestResolutions.WITHDRAWN
    )
    models.StepContribution.objects.filter(pk__in=[c.pk for c in theirs]).update(
        status=Statuses.WITHDRAWN,
        is_picked=False,
        picked_by=None,
        picked_at=None,
        modified=timezone.now(),
    )
    _ask_own_again(stood_in)
    return True


def withdraw_open_of_reviews(reviews):
    """Withdraw the open contributions of ``reviews``, closed as their
    proposal was decided. A review's contribution may sit on a step other
    than the one the decision ended -- a later review step its reviewer took
    a batch for -- which the workflow does not withdraw."""
    open_ = models.StepContribution.objects.filter(
        review__in=reviews, status__in=OPEN_CONTRIBUTION_STATUSES
    )
    change_requests.close_open_of_contributions(
        open_, ChangeRequestResolutions.CANCELLED
    )
    open_.update(status=Statuses.WITHDRAWN, modified=timezone.now())


def expire_open(instance):
    """Mark the step's open contributions expired, with the step."""
    open_ = instance.contributions.filter(status__in=OPEN_CONTRIBUTION_STATUSES)
    change_requests.close_open_of_contributions(open_, ChangeRequestResolutions.LAPSED)
    open_.update(status=Statuses.EXPIRED, modified=timezone.now())


# =============================================================================
# Reviews
# =============================================================================

REVIEW_STATUSES = {
    models.Review.States.IN_REVIEW: Statuses.ACCEPTED,
    models.Review.States.SUBMITTED: Statuses.SUBMITTED,
    models.Review.States.REJECTED: Statuses.DECLINED,
}


def review_step_instance(proposal, call_step=None):
    """The proposal's step a review contributes to, or None.

    ``call_step`` when the review came from an assignment batch for it.
    Otherwise the proposal's step whose contributors are the assigned
    reviewers: the active one, else the next one to start, else the first.
    """
    instances = (
        proposal.workflow_step_instances.select_related("call_step")
        .exclude(status=WorkflowStepInstanceStatuses.SKIPPED)
        .order_by("order", "id")
    )
    if call_step is not None:
        instance = instances.filter(call_step=call_step).first()
        if instance is not None:
            return instance
    reviewing = instances.filter(
        call_step__contributor_source=ContributorSources.ASSIGNED_REVIEWERS
    )
    return (
        reviewing.filter(status=WorkflowStepInstanceStatuses.ACTIVE).first()
        or reviewing.filter(status=WorkflowStepInstanceStatuses.PENDING).first()
        or reviewing.first()
    )


def _review_contribution_values(review):
    status = REVIEW_STATUSES.get(review.state, Statuses.ACCEPTED)
    return {
        "status": status,
        "submitted_at": (
            (review.submitted_at or review.modified)
            if status == Statuses.SUBMITTED
            else None
        ),
    }


def attach_review(review, assignment_item=None):
    """Give a review its contribution, or bring its contribution up to date.

    A review taken on from an assignment contributes to the step its batch
    was made for; any other to the proposal's review step. A proposal not
    submitted yet has no steps, and its reviews no contributions.
    """
    contribution = models.StepContribution.objects.filter(review=review).first()
    batch_step = assignment_item.batch.call_step if assignment_item else None
    if contribution is None:
        instance = review_step_instance(review.proposal, batch_step)
        if instance is None:
            return None
        contribution = models.StepContribution.objects.create(
            proposal_step=instance,
            contributor_id=review.reviewer_id,
            review=review,
            assignment_item=assignment_item,
            due_at=_review_due(instance),
            **_review_contribution_values(review),
        )
        _announce_submitted(contribution)
        return contribution
    was_submitted = contribution.status == Statuses.SUBMITTED
    update_fields = []
    if assignment_item is not None and contribution.assignment_item_id is None:
        contribution.assignment_item = assignment_item
        update_fields.append("assignment_item")
        if batch_step is not None:
            instance = review_step_instance(review.proposal, batch_step)
            if instance is not None and instance.pk != contribution.proposal_step_id:
                contribution.proposal_step = instance
                contribution.due_at = _review_due(instance)
                update_fields += ["proposal_step", "due_at"]
    if contribution.status not in (Statuses.WITHDRAWN, Statuses.EXPIRED):
        for field, value in _review_contribution_values(review).items():
            if getattr(contribution, field) != value and not (
                field == "submitted_at" and value and contribution.submitted_at
            ):
                setattr(contribution, field, value)
                update_fields.append(field)
    if update_fields:
        contribution.save(update_fields=[*update_fields, "modified"])
        if not was_submitted:
            _announce_submitted(contribution)
        if contribution.status == Statuses.SUBMITTED:
            # A reopened review handed in again closes its reopening.
            change_requests.close_open_of_contributions(
                [contribution], ChangeRequestResolutions.SUBMITTED, review.reviewer
            )
        elif contribution.status in CLOSED_CONTRIBUTION_STATUSES:
            change_requests.close_open_of_contributions(
                [contribution], ChangeRequestResolutions.WITHDRAWN
            )
    return contribution


# =============================================================================
# Per-offering outcomes for the allocation decision
# =============================================================================


def offering_assessments(user, proposal, access=None):
    """The per-offering outcomes and conditions ``user`` may read, by step.

    Whoever manages the call reads them all, for the allocation decision;
    everyone else what they may read of the contributions (``Access``). An
    offering assessed more than once has a row per assessment.
    """
    access = access or Access(user)
    decides = proposal_permissions._user_manages_the_call(user, proposal)
    rows = (
        models.StepContribution.objects.filter(
            proposal_step__proposal=proposal, requested_offering__isnull=False
        )
        .select_related(
            "proposal_step__call_step",
            "proposal_step__proposal__round__call",
            "requested_offering__offering",
            "contributor",
        )
        .order_by(
            "proposal_step__order",
            "proposal_step_id",
            "is_additional",
            "created",
            "id",
        )
    )
    readable = [
        contribution
        for contribution in rows
        if contribution.proposal_step.call_step.derives_outcome
        and (decides or access.can_read(contribution))
    ]
    for contribution in readable:
        # Read by OfferingAssessmentSerializer.
        contribution.shows_recommended_limits = (
            decides or access.reads_recommended_limits(contribution)
        )
        contribution.shows_contributor = not access.conceals_contributor(contribution)
        contribution.is_standing = access.stands(contribution)
    return readable


def award_conditions(proposal):
    """The conditions the proposal's award stands under, as
    ``[(requested offering, conditions)]``: per offering awarded, those of
    the last stage of the evaluation that assessed it. A later stage that
    accepted the offering outright settled the conditions of an earlier one;
    steps beside each other settle nothing for one another. Of several
    assessments of an offering only the one that stands is read
    (``standing_q``). Left out are the conditions of a step the call keeps
    from the applicant: they were written for the call's team."""
    awarded = set(
        proposal.awarded_resources.filter(
            requested_offering__state=RequestedOfferingStates.ACCEPTED
        ).values_list("requested_offering_id", flat=True)
    )
    last = {}
    for assessment in (
        models.StepContribution.objects.filter(
            standing_q(),
            proposal_step__proposal=proposal,
            proposal_step__run__isnull=True,
            requested_offering__in=awarded,
            status=Statuses.SUBMITTED,
        )
        .select_related(
            "requested_offering__offering__customer", "proposal_step__call_step"
        )
        .order_by("proposal_step__order", "proposal_step_id", "created", "id")
    ):
        if not assessment.proposal_step.call_step.derives_outcome:
            # Its contributions accept and refuse nothing.
            continue
        stage = assessment.proposal_step.stage_key
        previous, assessments = last.get(assessment.requested_offering_id, (None, []))
        if previous != stage:
            assessments = []
        last[assessment.requested_offering_id] = (stage, [*assessments, assessment])
    found = []
    for _stage, assessments in last.values():
        conditions = [
            assessment.conditions.strip()
            for assessment in assessments
            if assessment.outcome == ContributionOutcomes.CONDITIONALLY_ACCEPTED
            and assessment.conditions.strip()
            and assessment.proposal_step.call_step.applicant_visible
        ]
        if conditions:
            found.append((assessments[0].requested_offering, "\n\n".join(conditions)))
    return found


# -- why a step waits ----------------------------------------------------------

_CALL_ROLE_LABELS = {
    ResponsibleRoles.REVIEWER: "reviewer",
    ResponsibleRoles.PANEL_MEMBER: "panel member",
}


def _teamless_open_offerings(instance):
    """Names of the offerings whose open per-offering slot nobody can fill:
    no one is on the offering's team."""
    slots = instance.contributions.filter(
        requested_offering__isnull=False,
        is_additional=False,
        status__in=OPEN_CONTRIBUTION_STATUSES,
    ).select_related("requested_offering__offering")
    offering_ct = ContentType.objects.get_for_model(catalog_models.Offering)
    staffed = set(
        permissions_models.UserRole.objects.filter(
            is_active=True,
            user__is_active=True,
            role__name=RoleEnum.OFFERING_MANAGER,
            content_type=offering_ct,
            object_id__in=[s.requested_offering.offering_id for s in slots],
        ).values_list("object_id", flat=True)
    )
    return [
        slot.requested_offering.offering.name
        for slot in slots
        if slot.requested_offering.offering_id not in staffed
    ]


def _listed(items) -> str:
    """``items`` as an English list: "a", "a and b", "a, b and c"."""
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _only_a_manager_can_complete(instance, reason, way=None, reads_score=False) -> str:
    """Why only a call manager can complete the step -- ``reason`` its
    completer cannot -- with the way forward: ``way``, or the manager
    completing it once its settings allow (``completion_conditions``, the
    score among them only for a reader of it: ``reads_score``).

    While required questions of its form are unanswered
    (``blocking_required_questions``), only ``way`` is offered: declining
    passes that gate too, but homeport disables completing the step
    whatever the outcome. That is the one thing read from where the step
    stands, and every reader of the step sees it in its checklist status.
    Otherwise, on a step that can be declined, the manager may decline it
    at any time, as declining passes every other gate.
    """
    call_step = instance.call_step
    if blocking_required_questions(instance, call_step).exists():
        until = "its required questions are answered"
        if way is None:
            return (
                f"{reason}, so only a call manager can complete this step, and "
                f"only once {until}."
            )
        return (
            f"{reason}: {way}. A call manager can complete this step only once {until}."
        )
    conditions = completion_conditions(call_step, reads_score)
    if conditions and can_be_declined(call_step):
        # Declining passes every gate past the form.
        otherwise = f"complete it with another outcome once {_listed(conditions)}"
        if way is None:
            return (
                f"{reason}, so only a call manager can act on this step: "
                f"decline it at any time, or {otherwise}."
            )
        return (
            f"{reason}: {way}. A call manager can also decline this step at "
            f"any time, or {otherwise}."
        )
    if not conditions:
        when = ""
    elif way is None:
        when = f", and only once {_listed(conditions)}"
    else:
        when = f" once {_listed(conditions)}"
    if way is None:
        return f"{reason}, so nobody but a call manager can complete this step{when}."
    return (
        f"{reason}, so nobody but a call manager can complete this step: {way}, "
        f"or complete this step as a call manager{when}."
    )


def _completer_missing(instance, reads_score=False) -> str | None:
    """Why nobody holding the step's completer role can complete it, or None,
    for a reader of the step's score or not (``reads_score``)."""

    def only_a_manager(reason, way=None):
        return _only_a_manager_can_complete(
            instance, reason, way, reads_score=reads_score
        )

    call_step = instance.call_step
    proposal = instance.proposal
    completer = call_step.completer
    call = proposal.round.call
    signature = "record their contract's signature"
    if completer in _CALL_ROLE_LABELS:
        role_name = proposal_permissions.RESPONSIBLE_ROLE_TO_CALL_ROLE[completer]
        holders = call_team.role_holders(call, role_name, proposal.round)
        label = _CALL_ROLE_LABELS[completer]
        if holders.exists():
            if (
                call_team.is_team_role(role_name)
                and call.requires_expert_contract
                and not holders.filter(
                    pk__in=expert_contracts.signed_user_ids(call, proposal.round)
                ).exists()
            ):
                return only_a_manager(
                    f"No {label} has a signed expert contract for the proposal's round",
                    signature,
                )
            return None
        return only_a_manager(
            f"Nobody holds the {label} role for the proposal's round",
            f"add a {label} in the Team tab",
        )
    if completer == ResponsibleRoles.PANEL_CHAIR:
        if proposal_permissions.panel_chair_ids(call, proposal):
            return None
        if call.requires_expert_contract and (
            call_team.role_holders(call, RoleEnum.CALL_PANEL_MEMBER, proposal.round)
            .filter(pk__in=call_team.chair_ids(call, proposal.round))
            .exclude(pk__in=expert_contracts.signed_user_ids(call, proposal.round))
            .exists()
        ):
            return only_a_manager(
                "The panel chair or vice-chair has no signed expert contract "
                "for the proposal's round",
                signature,
            )
        return only_a_manager(
            "The call has no panel chair or vice-chair able to act on this proposal",
            "set the panel chair in the call's Team tab",
        )
    if completer == ResponsibleRoles.OFFERING_MANAGER:
        if proposal_permissions.offering_manager_user_ids_for_proposal(
            proposal, call_step
        ).exists():
            return None
        return only_a_manager("No offering the proposal requests has a team")
    if completer == ResponsibleRoles.PROPOSAL_ROLE:
        role = call_step.completer_proposal_role
        if (
            role is None
            or proposal_roles.proposal_role_holders(proposal, role).exists()
        ):
            return None
        if (
            proposal_roles.with_expert_contract_state(
                proposal_roles.active_assignments(proposal, role)
            )
            .filter(awaits_expert_contract_annotated=True)
            .exists()
        ):
            return only_a_manager(
                f"The holders of the role '{role.name}' have no signed expert "
                "contract for the proposal's round",
                signature,
            )
        return only_a_manager(
            f"Nobody holds the role '{role.name}' on this proposal",
            "assign a holder",
        )
    return None


def why_step_waits(instance, reads_score=False, reads_as_manager=False) -> str | None:
    """Why the active step ``instance`` cannot move on without someone being
    added or acting in another's place, or None when its own people can.

    Each reason names the way forward, for the call manager who reads it on
    the proposal. A step simply waiting for its contributors' work is not
    stalled and gives no reason. The step's score threshold is named only
    to a reader of its score (``reads_score``,
    ``permissions.user_can_view_step_scores``), and how many of its reviews
    are in, or a round step's reports, only to the call's managers
    (``reads_as_manager``, ``permissions.user_reads_as_call_manager``): a
    reviewer or report author would learn their peers' progress. The
    evaluators taking part in the step read the rest, which tells nothing
    of their peers' work.
    """
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE:
        return None
    call_step = instance.call_step
    proposal = instance.proposal
    if call_step.round_scoped:
        return round_reports.why_round_step_waits(instance, reads_as_manager)
    for reason in (
        proposal_roles.missing_holders(proposal, call_step, reads_as_manager),
        proposal_roles.missing_lead(proposal, call_step),
    ):
        if reason:
            return reason
    if call_step.per_requested_offering:
        teamless = _teamless_open_offerings(instance)
        if teamless:
            return (
                f"Nobody is on the team of {', '.join(teamless)} to assess it: "
                "a call manager can submit the assessment in its place."
            )
        if reads_as_manager:
            awaiting = offerings_awaiting_pick(instance)
            if awaiting:
                names = models.RequestedOffering.objects.filter(
                    pk__in=awaiting
                ).order_by("offering__name", "id")
                listed = _listed(list(names.values_list("offering__name", flat=True)))
                return (
                    f"Several assessments of {listed} are submitted: pick the "
                    "one that stands."
                )
    source = call_step.contributor_source_kind
    if (
        source == ContributorSources.PROPOSAL_ROLE
        and not call_step.contributors_lead_only
        and not instance.contributions.filter(contributor__isnull=False).exists()
    ):
        role = proposal_roles.resolve_role(
            proposal.round.call, call_step.contributor_source
        )
        if (
            role is not None
            and not step_role_contributors(proposal, call_step).exists()
        ):
            holders = list(
                proposal_roles.with_expert_contract_state(
                    proposal_roles.with_standing_conflict(
                        proposal_roles.active_assignments(proposal, role)
                    )
                )
            )
            if holders and all(h.has_standing_conflict for h in holders):
                return (
                    f"Every holder of the role '{role.name}' has a recorded "
                    "conflict of interest with this proposal: replace them, or "
                    "dismiss or waive the conflicts."
                )
            if holders and any(
                h.awaits_expert_contract_annotated
                for h in holders
                if not h.has_standing_conflict
            ):
                return (
                    f"No holder of the role '{role.name}' can contribute yet: "
                    "the call requires a signed expert contract, and theirs "
                    "is not recorded as signed for this round."
                )
            if holders:
                return (
                    f"No holder of the role '{role.name}' can contribute yet: "
                    "they have not yet confirmed having no conflict of interest."
                )
            return (
                f"Nobody holds the role '{role.name}' on this proposal to "
                "contribute: assign a holder."
            )
    if (
        reads_as_manager
        and source == ContributorSources.ASSIGNED_REVIEWERS
        and call_step.min_contributions
        and not instance.contributions.filter(
            status__in=OPEN_CONTRIBUTION_STATUSES
        ).exists()
    ):
        submitted = models.Review.objects.filter(
            contribution__proposal_step=instance,
            contribution__status=Statuses.SUBMITTED,
            state=models.Review.States.SUBMITTED,
        ).count()
        if submitted < call_step.min_contributions:
            return (
                f"{submitted} of {call_step.min_contributions} required reviews "
                "are in and no reviewer is working on the proposal: assign more "
                "reviewers to it with Create review."
            )
    return _completer_missing(instance, reads_score)


def reviewers_short_ahead(instance) -> str | None:
    """The shortfall of reviewers a later step of the proposal will meet,
    for the call manager completing the reviewer assignment: the first later
    step taking reviews from assigned reviewers needs more than the
    reviewers assigned to the proposal so far. None when it does not."""
    if (
        instance.status != WorkflowStepInstanceStatuses.ACTIVE
        or instance.call_step.kind != StepKinds.ASSIGNMENT
    ):
        return None
    later = (
        instance.proposal.workflow_step_instances.filter(
            status=WorkflowStepInstanceStatuses.PENDING,
            order__gt=instance.order,
            call_step__contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
            call_step__min_contributions__gt=0,
        )
        .select_related("call_step")
        .order_by("order", "id")
        .first()
    )
    if later is None:
        return None
    needed = later.call_step.min_contributions
    assigned = (
        models.Review.objects.filter(proposal=instance.proposal)
        .exclude(state=models.Review.States.REJECTED)
        .values("reviewer_id")
        .distinct()
        .count()
    )
    if assigned >= needed:
        return None
    return (
        f"{later.call_step.name} needs {needed} "
        f"{'review' if needed == 1 else 'reviews'}; {assigned} "
        f"{'reviewer is' if assigned == 1 else 'reviewers are'} assigned."
    )
