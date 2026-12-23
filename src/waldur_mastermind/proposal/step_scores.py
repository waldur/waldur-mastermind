"""What a step's work scores a proposal, out of what, and whether that is
below the step's passing line.

A passing line is two optional figures on an assessment step: the lowest
score the step may give, and the lowest score each of its criteria may have.
A criterion is one of the step's criteria where it takes reviews, else a
rating question of its form; a review of a step without criteria has its
summary score as its only one. Several reviews or forms are averaged, as the
step's score itself is (``contributions.step_score``).

A proposal below the line is marked, naming what failed. The mark is for the
call team: it blocks no step and rejects nothing. It sums up the evaluators'
grading, so it is read by whoever reads a step's score
(``permissions.user_can_view_step_scores``), and never by the applicant.

Steps are evaluated only on a call that sums its criteria, and where they
have a passing line: other calls read as they did before either existed.
"""

from collections import defaultdict

from django.db.models import Q

from waldur_mastermind.proposal import contributions, models, review_scale
from waldur_mastermind.proposal.enums import (
    ReviewScoreAggregations,
    StepKinds,
    WorkflowStepInstanceStatuses,
)

# A step that lapsed, was skipped or withdrawn scored nothing.
SCORED_STATUSES = (
    WorkflowStepInstanceStatuses.ACTIVE,
    WorkflowStepInstanceStatuses.COMPLETED,
)


def _evaluated_q(prefix="") -> Q:
    """The steps evaluated, as a filter reaching them through ``prefix``."""
    return Q(
        **{f"{prefix}kind": StepKinds.ASSESSMENT, f"{prefix}round_scoped": False}
    ) & (
        Q(**{f"{prefix}call__review_score_aggregation": ReviewScoreAggregations.SUM})
        | Q(**{f"{prefix}passing_score_total__isnull": False})
        | Q(**{f"{prefix}passing_score_per_criterion__isnull": False})
    )


def is_evaluated(instance) -> bool:
    call_step = instance.call_step
    return (
        call_step is not None
        and call_step.kind == StepKinds.ASSESSMENT
        and not call_step.round_scoped
        and instance.status in SCORED_STATUSES
        and (
            call_step.has_passing_line or instance.proposal.round.call.review_scale.sums
        )
    )


def call_has_evaluated_steps(call) -> bool:
    return call.workflow_steps.filter(_evaluated_q()).exists()


def call_has_passing_line(call) -> bool:
    return (
        call.workflow_steps.filter(kind=StepKinds.ASSESSMENT, round_scoped=False)
        .filter(
            Q(passing_score_total__isnull=False)
            | Q(passing_score_per_criterion__isnull=False)
        )
        .exists()
    )


def _number(value):
    return None if value is None else review_scale.number(round(float(value), 2))


def _failures(call_step, score, criteria) -> list[dict]:
    """What is below the step's passing line, the total first."""
    # Rounded where a mean of floats would miss the line by a hair.
    checks = [(None, score, call_step.passing_score_total)] + [
        (name, value, call_step.passing_score_per_criterion) for name, value in criteria
    ]
    return [
        {"criterion": name, "score": _number(value), "required": _number(required)}
        for name, value, required in checks
        if required is not None and round(float(value), 6) < float(required)
    ]


def evaluate(instance) -> dict | None:
    """The score ``instance``'s counted work gave its proposal, its highest
    possible value and what of it is below the passing line; None while
    nothing is scored, and on a step that is not evaluated."""
    if not is_evaluated(instance):
        return None
    call_step = instance.call_step
    score = contributions.step_score(instance)
    if score is None:
        return None
    failures = _failures(call_step, score, contributions.criterion_averages(instance))
    return {
        "step_uuid": call_step.uuid.hex,
        "step_name": call_step.name or instance.step,
        "score": _number(score),
        "max_score": _number(contributions.step_max_score(instance)),
        "passing_score_total": _number(call_step.passing_score_total),
        "passing_score_per_criterion": _number(call_step.passing_score_per_criterion),
        "below_passing_line": bool(failures) if call_step.has_passing_line else None,
        "failures": failures,
    }


def of_proposals(proposal_ids) -> dict[int, list[dict]]:
    """``evaluate`` of every evaluated step of each proposal, in workflow
    order, by proposal id. The caller checks who reads them."""
    found = defaultdict(list)
    for instance in (
        models.ProposalWorkflowStepInstance.objects.filter(
            _evaluated_q("call_step__"),
            proposal_id__in=list(proposal_ids),
            status__in=SCORED_STATUSES,
        )
        .select_related("call_step__checklist", "proposal__round__call")
        .prefetch_related("call_step__criteria")
        .order_by("order", "id")
    ):
        evaluation = evaluate(instance)
        if evaluation is not None:
            found[instance.proposal_id].append(evaluation)
    return dict(found)


def scores_text(evaluations) -> str:
    """The step scores for a spreadsheet cell: ``Expert review: 12.5 / 15``."""
    return "; ".join(
        f"{e['step_name']}: {e['score']}"
        + (f" / {e['max_score']}" if e["max_score"] is not None else "")
        for e in evaluations
    )


def failures_text(evaluations) -> str:
    """What is below a passing line, for a spreadsheet cell; blank when
    nothing is: ``Expert review: Impact 2.5, at least 3 needed``."""
    return "; ".join(
        f"{e['step_name']}: {failure['criterion'] or 'Total'} {failure['score']}, "
        f"at least {failure['required']} needed"
        for e in evaluations
        for failure in e["failures"]
    )
