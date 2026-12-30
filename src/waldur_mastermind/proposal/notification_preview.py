"""The mail a call would send, rendered for those who configure it.

A preview is built on the synthetic proposal of a dry run of the call
(``dry_run.with_sample_proposal``): a copy of the call -- its steps, rules
and own wording of its mail -- a synthetic applicant and stand-ins for every
holder of a call role, all inside a transaction rolled back once the mail is
rendered, with the dry run's tripwires armed. Nothing is sent or kept, and
no real person's name reaches the mail.

The mail's context is the one its builder in ``tasks.py`` makes for the
audience asked about -- the applicant's carries no outcome, as theirs never
does -- rendered with the call's own wording, the portal's, or the shipped
template, as the mail would be sent; or with a draft of the call's wording
while it is being edited.

A step's deadline in the mail is its due date in the schedule of the round
previewed -- the one the request names, else the call's latest -- on the
call's working calendar (``round_schedule``), as the call would set it. A
step the round's plan does not reach is due its duration from now; one with
no duration and no fixed date gets an example date.

Mails sent without a rule may share a mail type -- the step mail tells of
changes submitted and of a review no longer needed alike. They are previewed
by the event of the workflow description (``ALWAYS_SENT``) sending them.
"""

from datetime import timedelta

from django.utils import timezone

from waldur_core.core import email_diagnostics
from waldur_core.core import utils as core_utils
from waldur_mastermind.proposal import (
    dry_run,
    models,
    notification_overrides,
    notification_rules,
    round_schedule,
    tasks,
)
from waldur_mastermind.proposal.enums import (
    REVIEW_CLOSED,
    ROLE_NAMING_RECIPIENTS,
    ApprovalEvents,
    ChangeRequestParts,
    ContributorSources,
    DeadlineRules,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ProposalStates,
    ResponsibleRoles,
    ScheduleSources,
)


class PreviewError(ValueError):
    """A preview the call cannot give: ``errors`` by field."""

    def __init__(self, errors):
        super().__init__(errors)
        self.errors = errors


EXAMPLE_REASON = "Example reason given with the outcome."
EXAMPLE_MESSAGE = "Example message of the request."
# A step with no duration and no fixed date has no deadline; its mail shows
# an example one.
EXAMPLE_DEADLINE_DAYS = 14
EXAMPLE_SOURCE = "example"

# What the step mail tells of on each event sent without a rule, by the
# variant of the mail.
EVENT_TRIGGERS = {
    ("change_request", "applicant"): NotificationRuleTriggers.CHANGES_REQUESTED,
    ("change_request", "call_team"): notification_rules.CHANGES_LAPSED,
    ("changes_submitted", "call_team"): NotificationRuleTriggers.CHANGES_SUBMITTED,
    ("contribution_approval", "call_team"): ApprovalEvents.REQUESTED,
    ("reviews_closed", "call_team"): REVIEW_CLOSED,
}
# Those only the evaluators of the proposal are told of.
EVALUATOR_TRIGGERS = frozenset({ApprovalEvents.REQUESTED, REVIEW_CLOSED})


def types_of_event(event) -> list:
    """The mail types sent on an always-sent ``event``."""
    if event in notification_overrides.PREVIEW_ONLY:
        return [notification_overrides.PREVIEW_ONLY[event]]
    return [
        notification_overrides.get_type(mail_type, variant)
        for mail_type, variant in notification_overrides.ALWAYS_SENT_MAIL_TYPES.get(
            event, []
        )
    ]


def _type_of_event(event, mail_type, variant):
    """The mail type named among those of ``event``; its first when none is."""
    definitions = types_of_event(event)
    if not definitions:
        raise PreviewError({"event": ["Not a mail sent without a rule."]})
    if not mail_type:
        return definitions[0]
    for definition in definitions:
        if (definition.mail_type, definition.variant) == (mail_type, variant or ""):
            return definition
    raise PreviewError({"mail_type": ["Not a mail sent on this event."]})


def resolve(call, params):
    """``(mail_type_def, step, trigger, recipient)`` the request names: a
    notification rule's cell -- a step, a trigger and a recipient -- a mail
    sent without a rule, by its event, or a mail type and its variant."""
    step_key = params.get("step")
    if step_key:
        call_step = models.CallWorkflowStep.objects.filter(
            call=call, key=step_key
        ).first()
        if call_step is None:
            raise PreviewError({"step": ["The call has no such step."]})
        trigger = params.get("trigger") or NotificationRuleTriggers.STEP_STARTED
        recipient = params.get("recipient") or NotificationRuleRecipients.CALL_MANAGERS
        is_applicant = notification_rules.is_applicant_recipient(recipient, call_step)
        if is_applicant and notification_rules.is_internal_step(call_step):
            raise PreviewError(
                {"recipient": ["The applicant is never mailed about an internal step."]}
            )
        definition = notification_overrides.get_type(
            "workflow_step_event",
            notification_overrides.step_event_variant(is_applicant),
        )
        return definition, call_step, trigger, recipient
    mail_type = params.get("mail_type")
    event = params.get("event")
    if event:
        definition = _type_of_event(event, mail_type, params.get("variant"))
        return definition, None, None, None
    definition = notification_overrides.get_type(mail_type, params.get("variant"))
    if definition is None:
        raise PreviewError({"mail_type": ["Not a mail a call sends."]})
    return definition, None, None, None


def example_deadline(run, call_step):
    """``(deadline, source)`` of ``call_step`` (of the run's copy of the
    call) in the mail: its due date in the plan of the round previewed;
    for a step that plan does not reach, its duration -- the round's, else
    the call's -- or the round's fixed date, from now; else an example."""
    if run.source_round is not None:
        plan = round_schedule.schedule(
            run.source_round, calendar=run.calendar, details=False
        )
        for planned in plan["steps"]:
            if planned["call_step"].key == call_step.key and planned["due_at"]:
                return planned["due_at"], planned["source"]
    round_step = models.RoundStep.objects.filter(
        round=run.round, call_step=call_step
    ).first()
    now = timezone.now()
    deadline = round_schedule.due(run.calendar, call_step, round_step, now)
    if deadline.at is None:
        return now + timedelta(days=EXAMPLE_DEADLINE_DAYS), EXAMPLE_SOURCE
    if deadline.rule == DeadlineRules.FIXED:
        return deadline.at, ScheduleSources.FIXED
    return deadline.at, round_schedule.duration_of(call_step, round_step)[1]


def _step_instance(run, step_key):
    """``(instance, deadline source)``: the synthetic proposal's instance of
    the step, due as the round previewed plans it; one made for the preview
    where the proposal does not reach it on submission (a step after the
    award)."""
    instance = (
        run.proposal.workflow_step_instances.select_related("call_step")
        .filter(step=step_key)
        .order_by("-id")
        .first()
    )
    if instance is None:
        instance = models.ProposalWorkflowStepInstance(
            proposal=run.proposal,
            call_step=run.call.workflow_steps.get(key=step_key),
            step=step_key,
        )
    instance.deadline, source = example_deadline(run, instance.call_step)
    return instance, source


def _example_outcome(call_step, trigger):
    if trigger == NotificationRuleTriggers.STEP_REJECTED:
        return "rejected"
    if trigger != NotificationRuleTriggers.STEP_COMPLETED:
        return None
    outcomes = call_step.allowed_outcomes
    return outcomes[0] if outcomes else "done"


def _step_event_mail(run, call_step, trigger, recipient, days_before):
    """``(mail, deadline source)``."""
    instance, source = _step_instance(run, call_step.key)
    copy_step = instance.call_step
    is_applicant = notification_rules.is_applicant_recipient(recipient, copy_step)
    outcome = _example_outcome(copy_step, trigger)
    if trigger == NotificationRuleTriggers.DEADLINE_APPROACHING and days_before is None:
        days_before = 3
    evaluators = (
        recipient in ROLE_NAMING_RECIPIENTS
        or trigger in EVALUATOR_TRIGGERS
        or (
            recipient == NotificationRuleRecipients.RESPONSIBLE_ROLE
            and copy_step.completer == ResponsibleRoles.PROPOSAL_ROLE
        )
    )
    context = tasks._step_event_context(
        instance,
        trigger,
        is_applicant,
        days_before=days_before
        if trigger == NotificationRuleTriggers.DEADLINE_APPROACHING
        else None,
        evaluators=evaluators,
        outcome=outcome,
        outcome_reason=EXAMPLE_REASON if outcome else "",
        offering_teams=recipient == NotificationRuleRecipients.OFFERING_TEAMS,
    )
    if trigger in (
        NotificationRuleTriggers.CHANGES_REQUESTED,
        NotificationRuleTriggers.CONTRIBUTION_REOPENED,
    ):
        context["message"] = EXAMPLE_MESSAGE
    unlocked = [tasks.part_label(ChangeRequestParts.field("description"), run.call)]
    if trigger == NotificationRuleTriggers.CHANGES_REQUESTED:
        context["unlocked_parts"] = unlocked
        context["due_at"] = timezone.now() + timedelta(days=14)
    if trigger == ApprovalEvents.REQUESTED:
        context["due_at"] = timezone.now() + timedelta(days=EXAMPLE_DEADLINE_DAYS)
    if trigger == NotificationRuleTriggers.CHANGES_SUBMITTED and not is_applicant:
        context["submitted_requests"] = [
            {"step_name": context["step_name"], "unlocked_parts": unlocked}
        ]
    if trigger == NotificationRuleTriggers.CONTRIBUTION_SUBMITTED and not is_applicant:
        context["counts"] = {"submitted": 1, "expected": 2}
    mail = tasks.Mail(
        "workflow_step_event",
        context,
        [],
        audience="applicant" if is_applicant else recipient,
        call=run.call,
        call_step=copy_step,
    )
    return mail, source


def _step_told_of(run, event):
    """The step an example step mail is about: the first one ``event`` can
    happen on, else the first."""

    def can_happen_on(step):
        if event == "contribution_approval":
            return step.approved_by_step_id is not None
        if event == "reviews_closed":
            return step.contributor_source_kind == ContributorSources.ASSIGNED_REVIEWERS
        return True

    steps = [
        instance.call_step
        for instance in run.proposal.workflow_step_instances.select_related(
            "call_step"
        ).order_by("order", "id")
    ]
    if not steps:
        raise PreviewError({"step": ["The call has no step to word a mail of."]})
    # The call may have none: both events are about somebody's contribution.
    return next(
        filter(can_happen_on, steps),
        next((step for step in steps if step.collects_contributions), steps[0]),
    )


def mail_of_type(run, definition, event=None):
    """``(mail, deadline source)`` of a mail type, as sent on ``event`` when
    given."""
    if definition.mail_type == "workflow_step_event":
        call_step = _step_told_of(run, event)
        trigger = NotificationRuleTriggers.STEP_STARTED
        recipient = (
            NotificationRuleRecipients.APPLICANT
            if definition.variant == "applicant"
            else NotificationRuleRecipients.CALL_MANAGERS
        )
        if definition.variant == "applicant":
            # An internal step is never told to the applicant: the
            # changes requested of them are.
            trigger = NotificationRuleTriggers.CHANGES_REQUESTED
        event_trigger = EVENT_TRIGGERS.get((event, definition.variant))
        mail, source = _step_event_mail(
            run, call_step, event_trigger or trigger, recipient, None
        )
        # The mail type, not one step's mail: in the call's wording.
        mail.call_step = None
        # None of these events names the step's deadline.
        return mail, None if event_trigger else source
    if definition.mail_type == "proposal_state_changed":
        return tasks.proposal_state_update_mails(
            run.proposal, ProposalStates.IN_REVIEW, ProposalStates.ACCEPTED
        )[0], None
    if definition.mail_type == "new_proposal_submitted":
        return tasks.new_submission_mails(run.proposal)[0], None
    # The other mails are about a review, a role, a report: their example
    # context, named after the synthetic proposal and the call.
    context = notification_overrides.example_context(definition)
    proposal = run.proposal
    known = {
        "proposal_name": proposal.name,
        "call_name": run.call.name,
        "round_name": proposal.round.name,
        "proposal_url": core_utils.format_homeport_link(
            "proposals/{proposal_uuid}/", proposal_uuid=proposal.uuid.hex
        ),
    }
    context.update({k: v for k, v in known.items() if k in context})
    if event == "round_report_due":
        days_left = tasks.ROUND_REPORT_REMINDER_DAYS[0]
        context["days_left"] = days_left
        context["due_at"] = timezone.now() + timedelta(days=days_left)
    if event == "offering_team_digest":
        due_at = timezone.now() + timedelta(days=EXAMPLE_DEADLINE_DAYS)
        context["slots"] = [
            {**slot, **{k: v for k, v in known.items() if k in slot}, "due_at": due_at}
            for slot in context["slots"]
        ]
    return tasks.Mail(
        definition.mail_type, context, [], audience=definition.audience, call=run.call
    ), None


def preview(call, params, draft=None):
    """The mail ``params`` names, as it would be sent on ``call``; with
    ``draft`` -- ``subject``, ``body_text``, ``body_html`` -- in that
    wording instead."""
    definition, call_step, trigger, recipient = resolve(call, params)
    if draft is not None:
        # A draft of the stored wording is checked where it differs from it.
        stored = notification_overrides.stored_override(
            call, definition, call_step if params.get("for_step") else None
        )
        try:
            notification_overrides.validate(
                definition,
                draft.get("subject"),
                draft.get("body_text"),
                draft.get("body_html"),
                stored=stored,
            )
        except notification_overrides.OverrideError as error:
            raise PreviewError(error.errors)

    def build(run):
        if call_step is not None:
            mail, deadline_source = _step_event_mail(
                run, call_step, trigger, recipient, params.get("days_before")
            )
        else:
            mail, deadline_source = mail_of_type(run, definition, params.get("event"))
        with dry_run._templates_cached():
            if draft is not None:
                subject, text, html = notification_overrides.sandbox_render(
                    definition,
                    draft.get("subject"),
                    draft.get("body_text"),
                    draft.get("body_html"),
                    mail.context,
                )
                source = (
                    notification_overrides.SOURCE_STEP
                    if params.get("for_step")
                    else notification_overrides.SOURCE_CALL
                )
            else:
                subject, text, html, source = notification_overrides.render(mail)
            enabled = notification_overrides.is_sent(mail)
        return {
            "key": definition.key,
            "mail_type": definition.mail_type,
            "variant": definition.variant,
            "label": definition.label,
            "audience": definition.audience,
            "notification": f"{mail.app}.{mail.event_type}",
            "enabled": enabled,
            "source": source,
            "step": call_step.key if call_step is not None else None,
            "trigger": trigger,
            "recipient": recipient,
            "deadline": mail.context.get("deadline") if deadline_source else None,
            "deadline_source": deadline_source,
            "subject": subject,
            "text": text,
            "html": html,
        }

    try:
        return dry_run.with_sample_proposal(
            call, build, {"actions": [], "round": params.get("round")}
        )
    except dry_run.DryRunError as error:
        raise PreviewError({"detail": [error.message]})


PREVIEW_SUBJECT_PREFIX = "[Preview] "


def send_to_requester(user, result):
    """Mail a rendered preview to ``user`` alone, its subject marked as a
    preview: the synthetic proposal it shows names no real person, and
    nobody else receives it. Raises what the mail relay raises."""
    core_utils.send_mail(
        subject=f"{PREVIEW_SUBJECT_PREFIX}{result['subject']}",
        body=result["text"],
        to=[user.email],
        html_message=result["html"],
        fail_silently=False,
        # Sent inline in the request: a relay that accepts a connection and
        # never answers must not hold it.
        connection=email_diagnostics.open_connection(),
    )
