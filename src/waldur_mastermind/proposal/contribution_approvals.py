"""A contribution approved by other evaluators before its step completes.

A step may name one of its input steps as ``approved_by_step``. Whoever
contributed there, other than the author, then reads the step's contribution
once it is submitted and approves it, or returns it to be revised: in AI for
Science, the experts who evaluated the proposal approve the consensus report
their lead wrote.

- Each approver has a row of their own (``ContributionApproval``), with a due
  date and reminders, made when the contribution is submitted (``sync``).
- Returned, the contribution is reopened with its answers kept, exactly as
  when the call's managers reopen it (``workflow_service.return_contribution``).
  The rows stay with the version they were about; submitting again asks
  everyone anew, any number of times.
- The step completes only once everyone approved the contribution as it
  stands (``shortfall``, a gate of ``workflow_service``). Nobody approves by
  default: a date passing changes nothing, whatever the step's ``on_deadline``. The call's managers may complete
  the step without the approvals, giving a reason.

"Awaiting approval" is no status of the contribution: it is submitted, and
its approvals are not all in.

Who approves is read afresh each time (``approvers``): someone whose review
was withdrawn, or with a conflict of interest since, no longer does, and one
added late does from then on. They approve only once their own work on the
input step is in, as they judge the report by it.
"""

from uuid import UUID

from django.utils import timezone

from waldur_mastermind.proposal import (
    activity,
    contributions,
    models,
    notification_rules,
    round_reports,
    round_schedule,
)
from waldur_mastermind.proposal.enums import (
    CLOSED_CONTRIBUTION_STATUSES,
    ApprovalEvents,
    ContributionApprovalStatuses,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
)

Statuses = ContributionApprovalStatuses


class ApprovalError(ValueError):
    """Why the contribution is not approved, returned or given more time."""


def approving_instance(instance):
    """The proposal's step whose contributors approve ``instance``'s
    contribution, or None when none does: not asked for, or the proposal
    skipped that step, so nobody has work to judge it by."""
    step_id = instance.call_step.approved_by_step_id
    if step_id is None:
        return None
    return (
        contributions.input_instances(instance)
        .filter(call_step_id=step_id)
        .exclude(status=WorkflowStepInstanceStatuses.SKIPPED)
        .select_related("call_step", "proposal__round__call")
        .first()
    )


def current_report(instance):
    """The submitted contribution the step's approvals are about, or None."""
    return (
        contributions.counted_contributions(instance)
        .order_by("-submitted_at", "-id")
        .first()
    )


def approver_slots(approving, report) -> dict:
    """``{user_id: contribution}`` of who approves ``report``: whoever still
    contributes to the step ``approving``, but its author, each with their
    own contribution there."""
    if approving is None:
        return {}
    authors = {report.contributor_id, report.delegate_id}
    conflicted = contributions.conflicted_contributor_ids(approving.proposal)
    slots = {
        slot.contributor_id: slot
        for slot in approving.contributions.filter(
            contributor__isnull=False,
            contributor__is_active=True,
            is_additional=False,
        )
        .exclude(status__in=CLOSED_CONTRIBUTION_STATUSES)
        .select_related("contributor")
        .order_by("id")
        if slot.contributor_id not in authors | conflicted
    }
    if approving.call_step.contributor_source_kind in contributions.ROLE_SOURCES:
        slots = {
            user_id: slot
            for user_id, slot in slots.items()
            if contributions.may_contribute(slot.contributor, approving)
        }
    return slots


def _current_rows(report):
    return models.ContributionApproval.objects.filter(
        contribution=report, version__isnull=True
    )


def shortfall(instance):
    """``(approved, needed)`` while the step's submitted contribution lacks
    approvals, which stops completing it; None otherwise, and while there is
    no contribution to approve. ``needed`` is 0 when nobody is left to
    approve it: the step then waits for someone who does."""
    approving = approving_instance(instance)
    if approving is None:
        return None
    report = current_report(instance)
    if report is None:
        return None
    needed = set(approver_slots(approving, report))
    approved = needed & set(
        _current_rows(report)
        .filter(status=Statuses.APPROVED)
        .values_list("approver_id", flat=True)
    )
    if needed and approved == needed:
        return None
    return len(approved), len(needed)


def shortfall_text(approved, needed) -> str:
    if not needed:
        return (
            "nobody is left to approve the contribution: add an evaluator, or "
            "complete the step with a reason"
        )
    return f"{approved} of {needed} required approvals are in"


def why_step_waits(instance) -> str | None:
    """Why the step's submitted contribution cannot be approved, for the
    call's managers: everyone who would has left the evaluation."""
    missing = shortfall(instance)
    if missing is None or missing[1]:
        return None
    return (
        f"Nobody is left on step '{instance.call_step.approved_by_step.name}' to "
        "approve the contribution: assign another evaluator, or complete the "
        "step with a reason."
    )


def _due(instance):
    """When an approver asked now is to answer: after the step's duration,
    counted from now, or with the step if that is later."""
    round_step = round_reports.round_step_of(
        instance.proposal.round, instance.call_step
    )
    duration, _source = round_schedule.duration_of(instance.call_step, round_step)
    if not duration:
        return instance.deadline
    due = round_schedule.calendar_of(instance).due_after(timezone.now(), duration)
    return due if instance.deadline is None else max(due, instance.deadline)


def sync(instance):
    """Bring the approvals asked for on ``instance`` in line with its
    submitted contribution and with who approves it now: whoever is missing
    is asked, whoever no longer approves is not waited for.

    The caller holds the proposal's and the step's row locks inside a
    transaction.
    """
    if instance.call_step.approved_by_step_id is None:
        return
    active = instance.status == WorkflowStepInstanceStatuses.ACTIVE
    report = current_report(instance) if active else None
    now = timezone.now()
    # An earlier author's report, or a step no longer waiting for approvals.
    models.ContributionApproval.objects.filter(
        contribution__proposal_step=instance,
        version__isnull=True,
        status=Statuses.PENDING,
    ).exclude(contribution=report).update(status=Statuses.SUPERSEDED, modified=now)
    if report is None:
        return
    report.proposal_step = instance
    needed = approver_slots(approving_instance(instance), report)
    rows = {row.approver_id: row for row in _current_rows(report)}
    for user_id, row in rows.items():
        if row.status == Statuses.PENDING and user_id not in needed:
            row.status = Statuses.SUPERSEDED
            row.save(update_fields=["status", "modified"])
    asked = []
    for user_id, slot in needed.items():
        row = rows.get(user_id)
        changed = True
        if row is None:
            row = models.ContributionApproval(contribution=report, approver_id=user_id)
        elif row.status == Statuses.SUPERSEDED:
            row.status = Statuses.PENDING
            row.due_at = None
            row.sent_notifications = []
        else:
            changed = False
        # Asked, and given a date, once their own work is in: the report is
        # approved by it (``refusal``). Until then they are waited for.
        if (
            row.status == Statuses.PENDING
            and slot.status == StepContributionStatuses.SUBMITTED
            and ApprovalEvents.REQUESTED not in row.sent_notifications
        ):
            row.due_at = row.due_at or _due(instance)
            row.sent_notifications = [
                *row.sent_notifications,
                ApprovalEvents.REQUESTED.value,
            ]
            asked.append(user_id)
            changed = True
        if changed:
            row.save()
    if asked:
        notification_rules.dispatch_approval(report, ApprovalEvents.REQUESTED, asked)


def close_round(contribution, version):
    """Keep the approvals of ``contribution`` with the submitted ``version``
    they were about, as it goes back to be revised; those not given are no
    longer asked for."""
    rows = _current_rows(contribution)
    now = timezone.now()
    rows.filter(status=Statuses.PENDING).update(status=Statuses.SUPERSEDED)
    rows.update(version=version, modified=now)


def refusal(user, contribution) -> str | None:
    """Why ``user`` cannot approve or return ``contribution`` now, or None.
    Its step comes attached."""
    instance = contribution.proposal_step
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE:
        return "The step is no longer active: its contribution is not approved now."
    approving = approving_instance(instance)
    if approving is None:
        return "The step's contribution needs no approval."
    report = current_report(instance)
    if report is None or report.pk != contribution.pk:
        return "The contribution is not submitted for approval."
    slot = approver_slots(approving, report).get(user.pk)
    if slot is None:
        return "You are not asked to approve this contribution."
    if slot.status != StepContributionStatuses.SUBMITTED:
        return (
            f"Submit your own work on the step '{approving.call_step.name}' "
            "first: the contribution is approved by it."
        )
    row = _current_rows(report).filter(approver=user).first()
    if row is not None and row.status == Statuses.APPROVED:
        return "You have already approved this contribution."
    return None


def _own_row(user, contribution):
    """The row ``user`` answers with, locked; raises when they may not."""
    # Someone added since it was submitted may not have been asked yet.
    sync(contribution.proposal_step)
    reason = refusal(user, contribution)
    if reason:
        raise ApprovalError(reason)
    return _current_rows(contribution).select_for_update().get(approver=user)


def approve(contribution, user):
    """Record ``user``'s approval of ``contribution``. The caller holds the
    proposal's, the step's and the contribution's row locks, and completes
    the step if this was the last one
    (``workflow_service.complete_from_contributions``)."""
    row = _own_row(user, contribution)
    row.status = Statuses.APPROVED
    row.decided_at = timezone.now()
    row.save(update_fields=["status", "decided_at", "modified"])
    activity.log_contribution_approved(contribution, user)
    if shortfall(contribution.proposal_step) is None and contribution.contributor_id:
        notification_rules.dispatch_approval(
            contribution, ApprovalEvents.APPROVED, [contribution.contributor_id]
        )
    return row


def clean_question_comments(contribution, comments) -> dict:
    """``comments`` by question, as stored: only questions of the step's
    form, blank ones left out."""
    checklist = contribution.proposal_step.call_step.checklist
    known = (
        {uuid.hex for uuid in checklist.questions.values_list("uuid", flat=True)}
        if checklist is not None
        else set()
    )
    cleaned = {}
    for key, text in (comments or {}).items():
        text = text.strip()
        if not text:
            continue
        try:
            key = UUID(str(key)).hex
        except ValueError:
            raise ApprovalError(f"'{key}' is not a question of the step's form.")
        if key not in known:
            raise ApprovalError(f"'{key}' is not a question of the step's form.")
        cleaned[key] = text
    return cleaned


def record_return(contribution, user, comment, question_comments=None):
    """Record that ``user`` returns ``contribution``; reopening it is
    ``workflow_service.return_contribution``'s."""
    row = _own_row(user, contribution)
    row.question_comments = clean_question_comments(contribution, question_comments)
    row.status = Statuses.RETURNED
    row.comment = comment
    row.decided_at = timezone.now()
    row.save(
        update_fields=[
            "status",
            "comment",
            "question_comments",
            "decided_at",
            "modified",
        ]
    )
    activity.log_contribution_returned(contribution, user)
    return row


def extend(approval, user, due_at):
    """Ask ``approval``'s approver to answer by ``due_at`` instead; reminders
    are sent against the new date. The caller holds the row locks of the step
    actions and the approval's, its contribution and step attached."""
    instance = approval.contribution.proposal_step
    if (
        approval.version_id is not None
        or approval.status != Statuses.PENDING
        or instance.status != WorkflowStepInstanceStatuses.ACTIVE
    ):
        raise ApprovalError("The approval is no longer waited for.")
    if due_at <= timezone.now():
        raise ApprovalError("The new due date must be in the future.")
    previous = approval.due_at
    approval.due_at = due_at
    # The reminders start over; that they were asked stays.
    approval.sent_notifications = [
        key for key in approval.sent_notifications if key == ApprovalEvents.REQUESTED
    ]
    approval.save(update_fields=["due_at", "sent_notifications", "modified"])
    activity.log_approval_extended(approval, user, previous)
    return approval


# =============================================================================
# Reading approvals
# =============================================================================


def conceals_people(contribution) -> bool:
    """Whether the author and the approvers of ``contribution`` are kept from
    knowing one another: the approvers' own work is reviewed blind."""
    approving_step = contribution.proposal_step.call_step.approved_by_step
    return approving_step is not None and approving_step.blind_review


def approver_labels(contribution, labels) -> dict:
    """``{user_id: label}``: what the approvers go by where concealed -- the
    label their own work on the input step carries, so that the author reads
    "Reviewer 2" on both. ``labels`` is ``contributions.anonymous_labels`` of
    the proposal."""
    instance = contribution.proposal_step
    approving = approving_instance(instance)
    if approving is None:
        return {}
    return {
        slot.contributor_id: contributions.anonymous_label(slot, labels)
        for slot in approving.contributions.filter(contributor__isnull=False)
    }


def returned_by_approver(change_request) -> bool:
    """Whether ``change_request`` reopened a contribution an approver
    returned, rather than the call's managers."""
    if change_request.contribution_id is None or change_request.requested_by_id is None:
        return False
    if change_request.contribution.proposal_step.call_step.approved_by_step_id is None:
        return False
    return models.ContributionApproval.objects.filter(
        contribution_id=change_request.contribution_id,
        version__change_request=change_request,
        approver_id=change_request.requested_by_id,
        status=Statuses.RETURNED,
    ).exists()


def conceals_returner(access, change_request) -> bool:
    """Whether who asked for the revision is kept from the reader: the author
    of a report approved by blind reviewers reads what to change, not who
    asked."""
    contribution = change_request.contribution
    if contribution is None or change_request.requested_by_id == access.user.pk:
        return False
    if access.reads_all(change_request.step_instance):
        return False
    return conceals_people(contribution) and returned_by_approver(change_request)


def waited_for(now):
    """The approvals still waited for with a date ahead, for reminders."""
    return (
        models.ContributionApproval.objects.filter(
            status=Statuses.PENDING,
            version__isnull=True,
            due_at__gt=now,
            approver__isnull=False,
            contribution__proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        .select_related(
            "contribution__proposal_step__call_step",
            "contribution__proposal_step__proposal__round__call__manager__customer",
        )
        .order_by("id")
    )


def pending_of(user):
    """The approvals ``user`` is asked for and may give now."""
    rows = (
        models.ContributionApproval.objects.filter(
            approver=user,
            status=Statuses.PENDING,
            version__isnull=True,
            contribution__status=StepContributionStatuses.SUBMITTED,
            contribution__proposal_step__status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        .select_related(
            "contribution__proposal_step__call_step__approved_by_step",
            "contribution__proposal_step__proposal__round__call",
        )
        .order_by("id")
    )
    return [row for row in rows if refusal(user, row.contribution) is None]
