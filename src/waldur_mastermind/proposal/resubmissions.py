"""Resubmissions: a proposal that resubmits one whose evaluation ended.

The applicant names the earlier proposal while drafting (``Proposal
.resubmission_of``), among those of the same call or of a call it names as a
predecessor (``Call.predecessor_calls``). The call's managers confirm the link
or clear it; until they confirm it, nothing reads the earlier evaluation.

A step that ``starts_from_resubmission`` then starts from the report the same
step gave the earlier proposal: its form is pre-filled with that report's
answers, and whoever works on the step reads the report beside it, with the
feedback of the earlier decision. Nothing is copied: the earlier report stays
as it is, and an answer is the new proposal's once its expert saves it.

Experts never learn which proposal the earlier one is. They read its report
without who wrote it, and neither its name nor its identifier.

A call offers the link only when one of its steps starts from it.
"""

import dataclasses

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext as _

from waldur_core.checklist import enums as checklist_enums
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import get_scope_ids
from waldur_mastermind.proposal import (
    activity,
    contributions,
    models,
    proposal_roles,
)
from waldur_mastermind.proposal.enums import (
    PROPOSAL_STATES_UNDER_EVALUATION,
    ProposalStates,
    StepContributionStatuses,
    StepKinds,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
)

ENDED_STATUSES = (
    WorkflowStepInstanceStatuses.COMPLETED,
    WorkflowStepInstanceStatuses.EXPIRED,
)


class ResubmissionError(ValueError):
    """The link cannot be set, confirmed or cleared."""


# -- which proposals can be resubmitted ----------------------------------------


def eligible_q() -> Q:
    """What makes a proposal one that can be resubmitted, whoever asks: its
    evaluation ended without an award and its applicant was told so.

    The one place this is decided. A decision held for its round's
    publication never qualifies: offering the proposal would tell the
    applicant it was turned down. A draft closed with its round and a
    proposal withdrawn before its decision were never evaluated.
    """
    return Q(state=ProposalStates.REJECTED, decision_held=False)


def _accepted_q(call) -> Q:
    """The proposals ``call`` takes resubmissions of: its own and those of the
    calls it names as predecessors now."""
    return Q(round__call=call) | Q(round__call__in=call.predecessor_calls.all())


def accepts_resubmissions(call) -> bool:
    """Whether the call's applicants may name an earlier proposal: one of its
    evaluation steps starts from it."""
    return call.workflow_steps.filter(
        is_enabled=True, starts_from_resubmission=True
    ).exists()


def _managed_q(user) -> Q:
    """The proposals ``user`` may edit as one of their team: by a role on the
    proposal itself -- a site-wide permission makes nobody a member -- or as
    the author still on the team (``permissions.can_update_proposal``)."""
    held = get_scope_ids(
        user, ContentType.objects.get_for_model(models.Proposal)
    ).filter(role__permissions__permission=PermissionEnum.UPDATE_PROPOSAL)
    return Q(pk__in=held) | Q(
        created_by=user, pk__in=proposal_roles.applicant_team_proposal_ids(user)
    )


def candidates(proposal, user):
    """The earlier proposals ``user`` may name as the one ``proposal``
    resubmits: those they manage themselves, whose evaluation ended. Staff
    editing it for the applicant choose among its author's."""
    call = proposal.round.call
    if not accepts_resubmissions(call):
        return models.Proposal.objects.none()
    applicant = user
    if not proposal_roles.is_on_applicant_team(user, proposal):
        applicant = proposal.created_by
    if applicant is None:
        return models.Proposal.objects.none()
    return (
        models.Proposal.objects.filter(
            eligible_q(),
            _accepted_q(call),
            _managed_q(applicant),
        )
        .exclude(pk=proposal.pk)
        .select_related("round__call")
        .order_by("-submitted_at", "-id")
    )


# -- the link ------------------------------------------------------------------


def choose(proposal, earlier_uuid, user):
    """Name the proposal that the draft ``proposal`` resubmits, or none."""
    with transaction.atomic():
        proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
            pk=proposal.pk
        )
        if proposal.state != ProposalStates.DRAFT:
            raise ResubmissionError(
                _("The earlier proposal is named before the proposal is submitted.")
            )
        earlier = None
        if earlier_uuid is not None:
            earlier = candidates(proposal, user).filter(uuid=earlier_uuid).first()
            if earlier is None:
                # Said alike of a proposal that does not exist, is somebody
                # else's or whose result is not out yet.
                raise ResubmissionError(
                    _("Pick one of your team's earlier proposals offered for this.")
                )
        _set(proposal, earlier)
    return proposal


def _set(proposal, earlier, confirmed_by=None):
    proposal.resubmission_of = earlier
    proposal.resubmission_confirmed_by = confirmed_by
    proposal.resubmission_confirmed_at = timezone.now() if confirmed_by else None
    proposal.save(
        update_fields=[
            "resubmission_of",
            "resubmission_confirmed_by",
            "resubmission_confirmed_at",
        ]
    )


def review_refusal(proposal) -> str | None:
    """Why the link of ``proposal`` can no longer be confirmed or cleared, or
    None: a report that started from it, or did without it, is in."""
    if proposal.resubmission_of_id is None:
        return _("The applicant names no earlier proposal.")
    if proposal.state not in PROPOSAL_STATES_UNDER_EVALUATION:
        return _("The proposal is not being evaluated.")
    reading = proposal.workflow_step_instances.filter(
        call_step__starts_from_resubmission=True, run__isnull=True
    )
    if reading.filter(
        Q(status__in=ENDED_STATUSES)
        | Exists(
            models.StepContribution.objects.filter(
                proposal_step=OuterRef("pk"),
            ).filter(
                # A report handed back for revision was given all the same.
                Q(status=StepContributionStatuses.SUBMITTED) | Q(versions__isnull=False)
            )
        )
    ).exists():
        return _("The report that starts from the earlier one is already submitted.")
    return None


def _on_resubmission_track(proposal) -> bool:
    return any(
        track.get("for_resubmissions") and track["key"] == proposal.evaluation_track
        for tracks in proposal.workflow_step_instances.exclude(
            evaluation_tracks=[]
        ).values_list("evaluation_tracks", flat=True)
        for track in tracks
    )


def review(proposal, confirmed, user, reason=""):
    """Confirm that ``proposal`` resubmits the one it names, or clear the
    link. Whether ``user`` may is the caller's to check."""
    with transaction.atomic():
        proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
            pk=proposal.pk
        )
        refusal = review_refusal(proposal)
        if refusal:
            raise ResubmissionError(refusal)
        earlier = proposal.resubmission_of
        if confirmed and proposal.resubmission_confirmed_at is not None:
            return proposal
        if confirmed and not _still_accepted(proposal).exists():
            raise ResubmissionError(
                _("The earlier proposal can no longer be resubmitted to this call.")
            )
        if not confirmed and _on_resubmission_track(proposal):
            # It skipped the evaluation the earlier report stands in for.
            raise ResubmissionError(
                _(
                    "The proposal takes the evaluation track for resubmissions. "
                    "Move it to another track before clearing the link."
                )
            )
        _set(proposal, earlier if confirmed else None, user if confirmed else None)
        activity.log_resubmission_reviewed(proposal, earlier, confirmed, user, reason)
    return proposal


def _still_accepted(proposal):
    """The earlier proposal ``proposal`` names, while it can be resubmitted
    to its call."""
    return models.Proposal.objects.filter(
        eligible_q(),
        _accepted_q(proposal.round.call),
        pk=proposal.resubmission_of_id,
    )


def confirmed_earlier(proposal):
    """The earlier proposal whose evaluation ``proposal`` is evaluated
    against; None unless the call's managers confirmed it. Asked again when
    read: its decision may have been reopened since, or its call taken off
    the predecessors."""
    if not proposal.is_confirmed_resubmission:
        return None
    return _still_accepted(proposal).select_related("round__call").first()


# -- its report ----------------------------------------------------------------


@dataclasses.dataclass
class EarlierReport:
    """What a step reads of the evaluation of the proposal resubmitted."""

    instance: models.ProposalWorkflowStepInstance
    contribution: models.StepContribution
    decision: models.ProposalWorkflowStepInstance | None


def _may_read_evaluation(user, earlier) -> bool:
    """Not its applicants, past or present, who read its evaluation as such,
    nor anyone with a conflict of interest standing on it."""
    return not (
        earlier.created_by_id == user.pk
        or proposal_roles.is_on_applicant_team(user, earlier)
        or proposal_roles.recorded_conflicts(user, earlier).exists()
    )


def _given_report(earlier, call_step):
    """The one report the step with the key of ``call_step`` gave
    ``earlier``, or None. By key: a predecessor call has steps of its own.
    A step several people assess leaves no report but theirs, which is not
    for others to read as the proposal's."""
    source = (
        earlier.workflow_step_instances.filter(
            Q(call_step__contributors_lead_only=True)
            | Q(call_step__max_contributions=1),
            call_step__key=call_step.key,
            call_step__kind=StepKinds.ASSESSMENT,
            call_step__phase=WorkflowPhases.EVALUATION,
            call_step__per_requested_offering=False,
            call_step__round_scoped=False,
            run__isnull=True,
            status__in=ENDED_STATUSES,
        )
        .order_by("-id")
        .first()
    )
    if source is None:
        return None
    return (
        contributions.counted_contributions(source)
        .filter(review__isnull=True)
        .select_related(
            "proposal_step__call_step__checklist",
            "proposal_step__proposal__round__call",
        )
        .order_by("-submitted_at", "-id")
        .first()
    )


def has_earlier_report(proposal) -> bool:
    """Whether ``proposal`` is confirmed to resubmit one with a report that
    a step of its own starts from. Without one -- the earlier proposal was
    turned down before it -- it is evaluated as any other."""
    earlier = confirmed_earlier(proposal)
    return earlier is not None and any(
        _given_report(earlier, instance.call_step) is not None
        for instance in proposal.workflow_step_instances.filter(
            call_step__starts_from_resubmission=True, run__isnull=True
        ).select_related("call_step")
    )


def earlier_report(instance, user) -> EarlierReport | None:
    """The report the step of ``instance`` gave the proposal resubmitted.

    None when the step does not start from one, the link is not confirmed or
    the earlier evaluation did not come to it -- and for whoever may not read
    that evaluation (``_may_read_evaluation``).
    Whether ``user`` holds the step's work is the caller's to check.
    """
    call_step = instance.call_step
    if not call_step.starts_from_resubmission or instance.run_id is not None:
        return None
    earlier = confirmed_earlier(instance.proposal)
    if earlier is None or not _may_read_evaluation(user, earlier):
        return None
    contribution = _given_report(earlier, call_step)
    if contribution is None:
        return None
    decision = (
        earlier.workflow_step_instances.filter(
            is_allocation_decision=True, run__isnull=True, status__in=ENDED_STATUSES
        )
        .select_related("call_step")
        .order_by("-id")
        .first()
    )
    return EarlierReport(contribution.proposal_step, contribution, decision)


def _question_key(question):
    return " ".join((question.description or "").split()).casefold()


def matching_question(question, sources, siblings=()):
    """The one of ``sources``, an earlier form's questions, that asks what
    ``question`` does: itself on the same form, else the only one with its
    text and type, which none of ``siblings``, the questions of its own form,
    shares. None when there is none, or no telling which."""
    if question.question_type not in checklist_enums.PREFILL_QUESTION_TYPES:
        return None

    def alike(questions):
        return [
            other
            for other in questions
            if other.question_type == question.question_type
            and _question_key(other) == _question_key(question)
        ]

    for source in sources:
        if source.pk == question.pk:
            return source
    found = alike(sources)
    if len(found) != 1 or len(alike(siblings)) > 1:
        return None
    return found[0]
