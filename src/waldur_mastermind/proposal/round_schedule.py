"""A round's step schedule: when each step of the call is due in one round.

One computation that every reader of a round's dates goes through: a
proposal's step deadline when the step starts (``workflow_service``), the
round's deadlines moved together (``round_steps``), the round report
reminders, the round schedule endpoint and the workflow description's
timeline.

A step's due date in a round comes, first that applies, from:

1. the round's fixed due date for it (``RoundStep.due_at``);
2. the round's own duration for it (``RoundStep.duration_in_days``);
3. the call's duration for it (``CallWorkflowStep.duration_in_days``).

Durations are counted on the call's working calendar (``working_calendar``).

The plan of a round starts at its anchor -- when evaluation started, else
its cut-off, else (open-ended) its start -- and walks the evaluation stages
in order: the steps of a stage run together, a stage ends with its longest
step, and the next stage starts on the next working day. A step with a run
condition is planned as if taken.

A step that has not started takes the calendar as it is when it starts. A
running step keeps the deadline it was given: when the calendar, or anything
else the deadline was counted from, has changed since, the schedule reports
the deadline it would have now (``pending_changes``), and the call's managers
apply it (``round_steps.apply_schedule``).
"""

import dataclasses
import datetime
from collections import defaultdict

from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import (
    DeadlineRules,
    ScheduleSources,
    ScheduleWarnings,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.working_calendar import WorkingCalendar

# The days off reported beside a schedule cover at most this many days.
MAX_SPAN_DAYS = 731


@dataclasses.dataclass(frozen=True)
class Deadline:
    at: datetime.datetime | None
    rule: str
    counted_from: datetime.datetime | None = None
    moved: bool = False


def duration_of(call_step, round_step) -> tuple[int | None, str]:
    """The step's duration in the round and where it comes from."""
    if round_step is not None and round_step.duration_in_days:
        return round_step.duration_in_days, ScheduleSources.ROUND_DURATION
    return call_step.duration_in_days, ScheduleSources.CALL


def due(calendar, call_step, round_step, start) -> Deadline:
    """When ``call_step`` is due in the round of ``round_step`` (None: the
    round has no record of it) when its clock starts at ``start``."""
    if round_step is not None and round_step.due_at is not None:
        at, moved = calendar.fixed(round_step.due_at)
        return Deadline(at, DeadlineRules.FIXED, moved=moved)
    duration, _source = duration_of(call_step, round_step)
    if not duration or start is None:
        return Deadline(None, DeadlineRules.MANUAL)
    return Deadline(calendar.due_after(start, duration), DeadlineRules.DURATION, start)


def clock_start(instance, round_step):
    """When the duration of the step ``instance`` counts from: when it
    started, for a round step when it was opened for the round; a clock
    restarted since counts from then."""
    # Kept by a restart under a round's fixed date too (rule MANUAL), so
    # that clearing the date counts the duration from the restart.
    if instance.deadline_counted_from is not None:
        return instance.deadline_counted_from
    if instance.call_step.round_scoped:
        return round_step.opened_at if round_step is not None else None
    return instance.started_at


def calendar_of(instance) -> WorkingCalendar:
    return WorkingCalendar.for_call(instance.call_step.call)


def instance_deadline(instance, round_step, calendar=None) -> Deadline:
    """The deadline the step ``instance`` gets in its round now."""
    calendar = calendar or calendar_of(instance)
    return due(
        calendar, instance.call_step, round_step, clock_start(instance, round_step)
    )


def assign(instance, deadline: Deadline) -> list[str]:
    """Give ``instance`` ``deadline``; the fields changed, to save."""
    instance.deadline = deadline.at
    instance.deadline_rule = deadline.rule
    instance.deadline_counted_from = deadline.counted_from
    return ["deadline", "deadline_rule", "deadline_counted_from"]


def restart(instance, round_step, now, calendar=None) -> list[str]:
    """Give the step its full duration again from ``now``. A round's fixed
    due date does not hold the restarted clock: the deadline is then the
    step's own, which the schedule leaves alone."""
    calendar = calendar or calendar_of(instance)
    duration, _source = duration_of(instance.call_step, round_step)
    if not duration:
        return []
    rule = (
        DeadlineRules.MANUAL
        if round_step is not None and round_step.due_at is not None
        else DeadlineRules.DURATION
    )
    return assign(
        instance, Deadline(calendar.due_after(now, duration), rule, counted_from=now)
    )


def pending_deadline(instance, round_step, calendar) -> Deadline | None:
    """The deadline a running step would get now, when it differs from the
    one it has; None for a deadline not set by the schedule."""
    if instance.deadline_rule == DeadlineRules.MANUAL:
        return None
    expected = instance_deadline(instance, round_step, calendar)
    if expected.at == instance.deadline:
        return None
    return expected


def round_step_due(round_step, calendar=None) -> Deadline:
    """When a round step (``CallWorkflowStep.round_scoped``) is due in its
    round: from when it was opened, None before that unless fixed."""
    call_step = round_step.call_step
    calendar = calendar or WorkingCalendar.for_call(call_step.call)
    return due(calendar, call_step, round_step, round_step.opened_at)


def anchor_of(call_round) -> tuple[datetime.datetime, str]:
    if call_round.evaluation_started_at is not None:
        return call_round.evaluation_started_at, "evaluation_started"
    if call_round.cutoff_time is not None:
        return call_round.cutoff_time, "cutoff"
    return call_round.start_time, "start"


def decision_date_of(call_round) -> tuple[datetime.datetime | None, str | None]:
    """When the round's decision is planned, as the workflow description
    reads it: the allocation date, else the cut-off plus the call's target."""
    if call_round.allocation_date is not None:
        return call_round.allocation_date, "allocation_date"
    target = call_round.call.target_decision_days
    if target is not None and call_round.cutoff_time is not None:
        return (
            call_round.cutoff_time + datetime.timedelta(days=target),
            "target_decision_days",
        )
    return None, None


def evaluation_steps(call):
    """The call's enabled evaluation steps with their stage, in order."""
    steps = list(call.workflow_steps.order_by("order", "id"))
    stages = models.CallWorkflowStep.stages(steps)
    return [
        (step, stages[step.pk])
        for step in steps
        if step.is_enabled and step.phase == WorkflowPhases.EVALUATION
    ]


def _running(call_round, calendar, round_steps):
    """Per call step: how many proposals of the round are at it, and the
    deadlines the schedule would move, grouped."""
    active, pending = defaultdict(int), defaultdict(lambda: defaultdict(int))
    instances = models.ProposalWorkflowStepInstance.objects.filter(
        proposal__round=call_round,
        status=WorkflowStepInstanceStatuses.ACTIVE,
        call_step__phase=WorkflowPhases.EVALUATION,
    ).select_related("call_step")
    for instance in instances:
        active[instance.call_step_id] += 1
        expected = pending_deadline(
            instance, round_steps.get(instance.call_step_id), calendar
        )
        if expected is not None:
            pending[instance.call_step_id][(instance.deadline, expected.at)] += 1
    return active, pending


def schedule(call_round, calendar=None, steps=None, details=True) -> dict:
    """The planned schedule of the round: see the module docstring.

    ``calendar`` and ``steps`` (``evaluation_steps`` of the call) can be
    passed by a caller planning several rounds of one call. Without
    ``details`` the proposals at each step and the days off are left out,
    for a caller that reads only the dates."""
    call = call_round.call
    calendar = calendar or WorkingCalendar.for_call(call)
    round_steps = {rs.call_step_id: rs for rs in call_round.steps.all()}
    anchor, anchor_source = anchor_of(call_round)
    decision, decision_source = decision_date_of(call_round)
    if details:
        active, pending = _running(call_round, calendar, round_steps)
    else:
        active, pending = {}, {}

    by_stage: dict[int, list] = {}
    for step, stage in steps if steps is not None else evaluation_steps(call):
        by_stage.setdefault(stage, []).append(step)

    planned, stages, critical = [], [], []
    clock, end = anchor, anchor
    for position, stage in enumerate(sorted(by_stage)):
        start = anchor if position == 0 else calendar.next_start(clock)
        dues = []
        for step in by_stage[stage]:
            round_step = round_steps.get(step.pk)
            deadline = due(calendar, step, round_step, clock)
            duration, duration_source = duration_of(step, round_step)
            source = (
                ScheduleSources.FIXED
                if deadline.rule == DeadlineRules.FIXED
                else duration_source
            )
            warnings = []
            if deadline.moved:
                warnings.append(ScheduleWarnings.NON_WORKING_DAY)
            if deadline.at is None:
                warnings.append(ScheduleWarnings.NO_DURATION)
            elif deadline.at < start:
                warnings.append(ScheduleWarnings.BEFORE_START)
            if (
                deadline.at is not None
                and decision is not None
                and deadline.at > decision
            ):
                warnings.append(ScheduleWarnings.PAST_DECISION_DATE)
            planned.append(
                {
                    "call_step": step,
                    "stage": stage,
                    "start": start,
                    "due_at": deadline.at,
                    "source": source if deadline.at is not None else None,
                    "duration_in_days": duration,
                    "call_duration_in_days": step.duration_in_days,
                    "round_duration_in_days": round_step.duration_in_days
                    if round_step
                    else None,
                    "fixed_due_at": round_step.due_at if round_step else None,
                    "round_step": round_step,
                    "warnings": warnings,
                    "conditional": bool(step.run_condition),
                    "proposals_at_step": active.get(step.pk, 0),
                    "pending_changes": [
                        {
                            "current_due_at": current,
                            "planned_due_at": expected,
                            "count": n,
                        }
                        for (current, expected), n in sorted(
                            pending.get(step.pk, {}).items(),
                            key=lambda item: (
                                item[0][0] or anchor,
                                item[0][1] or anchor,
                            ),
                        )
                    ],
                    "critical": False,
                }
            )
            if deadline.at is not None:
                dues.append((deadline.at, len(planned) - 1))
        stage_end = max(dues)[0] if dues else clock
        if dues:
            longest = max(dues)[1]
            planned[longest]["critical"] = True
            critical.append(planned[longest]["call_step"].key)
        stages.append(
            {
                "stage": stage,
                "steps": [s.key for s in by_stage[stage]],
                "start": start,
                "end": stage_end,
            }
        )
        # A stage whose dates all fell before its start ends no earlier.
        clock = max(stage_end, clock)
        end = max(end, clock)

    last = max(d for d in (end, decision) if d is not None)
    first_day = calendar.local_date(anchor)
    last_day = min(
        calendar.local_date(last),
        first_day + datetime.timedelta(days=MAX_SPAN_DAYS),
    )
    return {
        "round": call_round,
        "anchor": anchor,
        "anchor_source": anchor_source,
        "decision_date": decision,
        "decision_date_source": decision_source,
        "end": end,
        "calendar": calendar,
        "steps": planned,
        "stages": stages,
        "critical_path": critical,
        "days_off": calendar.days_off(first_day, last_day)
        if details and calendar.enabled
        else [],
        "pending_changes_count": sum(
            group["count"] for step in planned for group in step["pending_changes"]
        ),
    }
