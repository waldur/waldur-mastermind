"""What the earlier steps of a proposal answered, for the forms after them.

A question of a workflow step's form may be shown on the answer to a question
of the application form or of an earlier step's form (a condition,
``QuestionDependency``), or start from the answer an input step gave (a
pre-fill, ``Question.prefill_from``). On a step that starts from a
resubmission, a question without such an answer starts from the report on the
proposal resubmitted (``resubmissions``). ``EarlierAnswers`` is the one place such
an answer is looked up on a proposal, and ``source_error`` the one place that
says which question may be such a source in a call's workflow.

Only submitted answers that count are read. A step assessed once per requested
offering has one answer per offering: another per-offering step reads the same
offering's, and any other step's condition is met when any offering's answer
meets it. A step several people contribute to has no one answer, so it is no
source.

A step's answers are read only once the reading step has started, as its other
inputs are: before that, neither a pre-fill nor a condition tells what an
earlier step answered. An applicant step reads nothing that is still kept from
the applicant, such as a step shown at results publication.
"""

from typing import NamedTuple

from django.db.models import F, Q
from django.utils.translation import gettext as _

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import hidden_answers
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist import utils as checklist_utils
from waldur_mastermind.proposal import (
    contributions,
    models,
    resubmissions,
    review_scale,
)
from waldur_mastermind.proposal.enums import (
    ContributorSources,
    StepKinds,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
)


def gives_one_answer(call_step) -> bool:
    """Whether ``call_step`` leaves one form that counts, or one per requested
    offering: completed on its completer's form, or contributed to by a lead
    or a single person."""
    return bool(
        call_step.per_requested_offering
        or not call_step.collects_contributions
        or call_step.contributors_lead_only
        or call_step.max_contributions == 1
    )


# =============================================================================
# On a proposal
# =============================================================================


class EarlierAnswers:
    """The answers given before the proposal's step ``instance``, for a form
    of that step; on a per-offering step, for ``requested_offering_id``'s.

    Nothing is read until it is asked for, and each earlier form once."""

    def __init__(self, instance, requested_offering_id=None):
        self.instance = instance
        self.requested_offering_id = requested_offering_id
        self._answers = {}
        self._questions = {}
        self._resubmitted = None

    def condition_met(self, dependency) -> bool:
        """Whether an answer given earlier meets ``dependency``, a condition
        on a question of another form."""
        source = dependency.depends_on_question
        return any(
            source.pk in answers
            and checklist_utils.apply_operator(
                answers[source.pk].answer_data,
                dependency.required_answer_value,
                dependency.operator,
            )
            for answers in self._answers_of_form(source.checklist_id)
        )

    def prefill(self, question, access) -> dict | None:
        """The answer ``question`` starts from, with the name of the step that
        gave it; None when there is no single one that ``access``'s user reads
        as an input of the step, or it does not fit the question."""
        if not self._started():
            return None
        return self._prefill_from_input(
            question, access
        ) or self._prefill_from_resubmitted(question, access)

    def _prefill_from_resubmitted(self, question, access) -> dict | None:
        """The answer to ``question`` in the report the same step gave the
        proposal this one resubmits (``resubmissions.earlier_report``)."""
        if not self.instance.call_step.starts_from_resubmission:
            return None
        if self._resubmitted is None:
            self._resubmitted = self._read_resubmitted(access.user)
        sources, answers, step_name, earlier_call = self._resubmitted
        if not sources:
            return None
        source = resubmissions.matching_question(question, sources, self._own_form())
        if source is None or source.pk not in answers:
            return None
        if hidden_answers.prefill_error(question, source):
            return None
        if question.question_type in checklist_enums.PREFILL_NUMBER_TYPES and (
            self._range(question, self.instance.call_step.call)
            != self._range(source, earlier_call)
        ):
            # A 4 out of 5 is not a 4 out of 10.
            return None
        value = _fitting_answer(question, source, answers[source.pk].answer_data)
        if value is None:
            return None
        return {
            "answer_data": value,
            "step_name": _("%(step)s of the earlier proposal") % {"step": step_name},
        }

    @staticmethod
    def _range(question, call):
        scaled = review_scale.scaled_question(question, call)
        return [getattr(scaled, field) for field in review_scale.QUESTION_FIELDS]

    def _own_form(self):
        """The questions of the step's own form."""
        checklist = self.instance.call_step.checklist
        if checklist is None:
            return []
        if checklist.pk not in self._questions:
            self._questions[checklist.pk] = list(checklist.get_visibility_questions())
        return self._questions[checklist.pk]

    def _read_resubmitted(self, user):
        """The questions and shown answers of the earlier report, its step's
        name and its call."""
        report = resubmissions.earlier_report(self.instance, user)
        if report is None:
            return [], {}, "", None
        call_step = report.instance.call_step
        if call_step.checklist is None:
            return [], {}, "", None
        return (
            list(call_step.checklist.get_visibility_questions()),
            self._shown_answers(report.contribution, call_step.checklist),
            call_step.name or call_step.key,
            report.instance.proposal.round.call,
        )

    def _prefill_from_input(self, question, access) -> dict | None:
        source = question.prefill_from
        if source is None:
            return None
        applicant_side = self.instance.call_step.kind == StepKinds.APPLICANT_ACTION
        if applicant_side and source.answers_hidden_from_applicant():
            return None
        side = (
            contributions.APPLICANT_SIDE
            if applicant_side
            else contributions.EVALUATOR_SIDE
        )
        source_instance = self._latest(
            contributions.input_instances(self.instance), source.checklist_id
        )
        if source_instance is None:
            return None
        if source_instance.call_step.per_requested_offering and (
            self.requested_offering_id is None
        ):
            return None
        given = [
            contribution
            for contribution in self._counted(source_instance)
            if contributions.is_input_output(contribution, side, access)
        ]
        if len(given) != 1:
            return None
        answer = self._shown_answers(given[0], source_instance.call_step.checklist).get(
            source.pk
        )
        if answer is None:
            return None
        value = _fitting_answer(question, source, answer.answer_data)
        if value is None:
            return None
        return {
            "answer_data": value,
            "step_name": source_instance.call_step.name,
        }

    def _started(self) -> bool:
        # Only a running step is withdrawn, so it had started.
        return self.instance.status in (
            *contributions.STARTED_STEP_STATUSES,
            WorkflowStepInstanceStatuses.WITHDRAWN,
        )

    def _kept_from_applicant(self, source) -> bool:
        """Whether the applicant, whose step reads it, may not know yet what
        the step ``source`` answered (``contributions.is_input_output``)."""
        return self.instance.call_step.kind == StepKinds.APPLICANT_ACTION and (
            contributions.awaits_results(source)
            or (
                source.call_step.per_requested_offering
                and source.proposal.decision_held
            )
        )

    def _answers_of_form(self, checklist_id) -> list[dict]:
        """The shown answers (question id to answer) of each form that counts
        among those filled in on ``checklist_id`` earlier."""
        if checklist_id not in self._answers:
            self._answers[checklist_id] = self._read(checklist_id)
        return self._answers[checklist_id]

    def _read(self, checklist_id):
        proposal = self.instance.proposal
        call = proposal.round.call
        if checklist_id == call.compliance_checklist_id:
            completion = proposal.get_checklist_completion_for(
                call.compliance_checklist
            )
            return [self._shown(completion)] if completion is not None else []
        if not self._started():
            return []
        source = self._latest(self._earlier_instances(), checklist_id)
        if source is None or self._kept_from_applicant(source):
            return []
        if (
            source.call_step.per_requested_offering
            and self.instance.call_step.per_requested_offering
            and self.requested_offering_id is None
        ):
            # No offering of its own yet, and another's is not told.
            return []
        return [
            self._shown_answers(contribution, source.call_step.checklist)
            for contribution in self._counted(source)
        ]

    def _earlier_instances(self):
        """The proposal's steps of the stages before this one's: of the
        evaluation, and of its own post-award run."""
        instance = self.instance
        sources = models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id=instance.proposal_id
        )
        if instance.run_id:
            sources = sources.filter(Q(run__isnull=True) | Q(run_id=instance.run_id))
        else:
            sources = sources.filter(run__isnull=True)
        return (
            sources.exclude(status=WorkflowStepInstanceStatuses.SKIPPED)
            .filter(
                Q(order__lt=instance.order)
                | Q(order=instance.order, id__lt=instance.pk)
            )
            .select_related("call_step__checklist", "proposal__round__call")
            .order_by("order", "id")
        )

    def _latest(self, instances, checklist_id):
        """The last of ``instances`` filling in the form with one answer: the
        individual reports before a consolidated one may share its form."""
        latest = None
        for source in instances.filter(call_step__checklist_id=checklist_id):
            if source.run_id == self.instance.run_id and (
                source.stage_key == self.instance.stage_key
            ):
                continue
            if source.call_step.round_scoped:
                continue
            if gives_one_answer(source.call_step):
                latest = source
        return latest

    def _counted(self, source):
        counted = contributions.counted_contributions(source).select_related(
            "proposal_step__call_step",
            "proposal_step__proposal__round__call",
            "requested_offering",
        )
        if (
            source.call_step.per_requested_offering
            and self.requested_offering_id is not None
        ):
            counted = counted.filter(requested_offering_id=self.requested_offering_id)
        counted = list(counted.order_by("submitted_at", "id"))
        if not source.call_step.per_requested_offering:
            # One counts: the last submitted, should a form have been
            # submitted again by someone else.
            counted = counted[-1:]
        return counted

    def _shown_answers(self, contribution, checklist):
        completion = contribution.get_checklist_completion(checklist)
        return self._shown(completion) if completion is not None else {}

    def _shown(self, completion) -> dict:
        """The answers of ``completion`` to the questions it shows: a question
        hidden since it was answered decides nothing."""
        form_id = completion.checklist_id
        if form_id not in self._questions:
            self._questions[form_id] = list(
                completion.checklist.get_visibility_questions()
            )
        answers = completion.get_latest_answers()
        shown = completion.get_progress(
            answers, self._questions[form_id]
        ).visible_question_ids
        return {pk: answer for pk, answer in answers.items() if pk in shown}


def _fitting_answer(question, source, value):
    """``value``, an answer to ``source``, as an answer to ``question``; None
    when it is not a valid one. An option is matched by its label."""
    if question.question_type in checklist_utils.SELECT_QUESTION_TYPES:
        labels = {
            option.uuid.hex: option.label for option in source.question_options.all()
        }
        options = {
            option.label: option.uuid.hex for option in question.question_options.all()
        }
        selected = [
            options.get(labels.get(checklist_utils.uuid_hex_or_none(item)))
            for item in (value if isinstance(value, list) else [value])
        ]
        if not selected or None in selected:
            return None
        value = selected
    if checklist_utils.is_empty_answer(value) or not question.is_valid_answer(value):
        return None
    if question.answer_limit_error(value):
        return None
    if question.question_type in (
        checklist_enums.PREFILL_NUMBER_TYPES
    ) and question.number_range_error(value):
        return None
    return value


def outside_conditions(contribution):
    """What decides the conditions of ``contribution``'s form on the questions
    of other forms (``checklist.utils.OUTSIDE_CONDITIONS``)."""
    return EarlierAnswers(
        contribution.proposal_step, contribution.requested_offering_id
    ).condition_met


# =============================================================================
# In a call's workflow
# =============================================================================


def source_error(call, steps, step, source, for_prefill=False) -> str | None:
    """Why a question of the form of ``step`` cannot read the answer to
    ``source``, a question of another form, or None when it can. ``steps``
    are the enabled steps of ``call``."""
    names = {"question": source.description, "step": step.name}
    if source.parent_id is not None:
        return (
            _(
                "'%(question)s' is a question of a repeating group: it is answered "
                "row by row, so it has no one answer to read."
            )
            % names
        )
    if step.round_scoped:
        return (
            _(
                "Step '%(step)s' runs once per round, not per proposal, so its form "
                "reads no proposal's answers."
            )
            % names
        )
    if source.checklist_id == call.compliance_checklist_id:
        if for_prefill:
            return (
                _(
                    "'%(question)s' is a question of the application form; a "
                    "question is pre-filled only from an input step."
                )
                % names
            )
        return None
    sources = [s for s in steps if s.checklist_id == source.checklist_id]
    if not sources:
        return (
            _(
                "'%(question)s' is a question of a form that no enabled step of "
                "this call uses."
            )
            % names
        )
    stages = models.CallWorkflowStep.stages(steps)
    earlier = [
        s
        for s in sources
        if stages[s.pk] < stages[step.pk]
        and s.phase in (WorkflowPhases.EVALUATION, step.phase)
    ]
    if not earlier:
        return _(
            "'%(question)s' is asked at step '%(source)s', which does not come "
            "before step '%(step)s'."
        ) % {**names, "source": sources[0].name}
    if all(s.round_scoped for s in earlier):
        return _(
            "Step '%(source)s', where '%(question)s' is asked, runs once per "
            "round, not per proposal, so no proposal has an answer to it."
        ) % {**names, "source": earlier[-1].name}
    earlier = [s for s in earlier if not s.round_scoped]
    if for_prefill:
        inputs = {s.pk for s in step.input_steps.all()}
        if not any(s.pk in inputs for s in earlier):
            return _(
                "Step '%(source)s', where '%(question)s' is asked, is not among "
                "the inputs of step '%(step)s'."
            ) % {**names, "source": earlier[-1].name}
        earlier = [s for s in earlier if s.pk in inputs]
    # The reports several people wrote may share the form of the one that
    # consolidates them, which is then the source.
    single = [s for s in earlier if gives_one_answer(s)]
    if not single:
        return _(
            "Several people answer '%(question)s' at step '%(source)s', so it "
            "has no one answer to read."
        ) % {**names, "source": earlier[-1].name}
    if len(single) > 1:
        return _(
            "'%(question)s' is asked at more than one step before '%(step)s': "
            "%(sources)s. Give these steps forms of their own."
        ) % {**names, "sources": ", ".join(s.name for s in single)}
    if (
        for_prefill
        and step.kind == StepKinds.APPLICANT_ACTION
        and single[0].contributor_source_kind
        in (ContributorSources.NONE, ContributorSources.ASSIGNED_REVIEWERS)
    ):
        return _(
            "The applicant does not read the form of step '%(source)s', so step "
            "'%(step)s' cannot start from '%(question)s'."
        ) % {**names, "source": single[0].name}
    if (
        for_prefill
        and single[0].per_requested_offering
        and not step.per_requested_offering
    ):
        return _(
            "Step '%(source)s' answers '%(question)s' once per requested "
            "offering, so step '%(step)s' has no one answer to start from."
        ) % {**names, "source": single[0].name}
    return None


def enabled_steps(call) -> list:
    return list(
        call.workflow_steps.filter(is_enabled=True)
        .prefetch_related("input_steps")
        .order_by("order", "id")
    )


def check_source(checklist, source, for_prefill=False) -> str | None:
    """``checklist.utils.OUTSIDE_SOURCE_CHECKS`` for the calls' forms: every
    call whose steps use ``checklist`` must be able to read ``source``. None
    when no call does."""
    calls = models.Call.objects.filter(
        Q(workflow_steps__checklist=checklist) | Q(compliance_checklist=checklist)
    ).distinct()
    known = False
    for call in calls:
        known = True
        if call.compliance_checklist_id == checklist.pk:
            return _(
                "The application form comes before every step, so its questions "
                "cannot read the answers of another form."
            )
        steps = enabled_steps(call)
        for step in steps:
            if step.checklist_id != checklist.pk:
                continue
            error = source_error(call, steps, step, source, for_prefill)
            if error:
                return error
    return "" if known else None


class OutsideRead(NamedTuple):
    """A question of a step's form that reads a question of another form."""

    step: models.CallWorkflowStep
    question: checklist_models.Question
    source: checklist_models.Question
    for_prefill: bool
    error: str | None


def outside_reads(call) -> list[OutsideRead]:
    """Every condition and pre-fill of the forms of ``call``'s enabled steps
    that reads another form, with why it cannot, if so."""
    steps = enabled_steps(call)
    pairs = {}
    for dependency in (
        checklist_models.QuestionDependency.objects.filter(
            question__checklist__in={s.checklist_id for s in steps if s.checklist_id}
        )
        .exclude(depends_on_question__checklist=F("question__checklist"))
        .select_related("question", "depends_on_question")
        .order_by("question__order", "question_id", "id")
    ):
        pairs.setdefault(dependency.question.checklist_id, []).append(
            (dependency.question, dependency.depends_on_question, False)
        )
    for question in (
        checklist_models.Question.objects.filter(
            checklist__in={s.checklist_id for s in steps if s.checklist_id},
            prefill_from__isnull=False,
        )
        .select_related("prefill_from")
        .order_by("order", "id")
    ):
        pairs.setdefault(question.checklist_id, []).append(
            (question, question.prefill_from, True)
        )
    return [
        OutsideRead(
            step,
            question,
            source,
            for_prefill,
            source_error(call, steps, step, source, for_prefill),
        )
        for step in steps
        for question, source, for_prefill in pairs.get(step.checklist_id, ())
    ]
