"""The workflow mail sent for a round's proposals, one row per recipient.

Each mail ``tasks.deliver_all`` sends is kept per recipient by
``broadcast_mail`` (``NotificationDelivery``: address, subject, sent or
failed or switched off). What the workflow sent it for -- the proposal, the
template, the trigger, the audience and the step -- is kept beside it here,
in ``WorkflowMailDelivery``, so the call team can list a round's mail by
proposal and trigger, and export it.

Mail sent before these were kept is not listed: its proposal's timeline
still shows it (``workflow_observability.proposal_timeline``).

From the same records the call team learns which of the round's proposals
are due a result notice and have none sent (``missing_result_notices``).
"""

import logging
from collections import defaultdict

from django.contrib.contenttypes.models import ContentType
from django.db import models as django_models
from django.db import transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from waldur_core.core.models import Notification
from waldur_core.logging import models as logging_models
from waldur_core.logging.enums import EventType
from waldur_mastermind.proposal import models, proposal_roles
from waldur_mastermind.proposal.enums import (
    AWARD_RESPONSE_KEY,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    ProposalStates,
    RoundLifecycleStates,
    WorkflowStepInstanceStatuses,
)

logger = logging.getLogger(__name__)


def keep(log: dict, deliveries) -> None:
    """Tie the per-recipient records a workflow mail wrote to what it was
    sent for: ``log`` as the mail's notification-sent event logs it.

    Never costs the mail: a failed write is logged, in a savepoint so a
    caller's transaction survives it."""
    rows = [
        models.WorkflowMailDelivery(
            proposal=log["proposal"],
            delivery=delivery,
            template=log["template"],
            trigger=log.get("trigger") or "",
            audience=log.get("audience") or "",
            step_instance=log.get("step_instance"),
        )
        for delivery in deliveries
        if delivery.pk is not None
    ]
    if not rows:
        return
    try:
        with transaction.atomic():
            models.WorkflowMailDelivery.objects.bulk_create(rows)
    except Exception:
        logger.exception(
            "Could not keep the workflow mail %s of proposal %s per recipient.",
            log["template"],
            log["proposal"].uuid,
        )


def _read_at():
    """When the copy was read in the portal: by its recipient, or, for a copy
    sent to a bare address, first by a user it is shown to because it went to
    their address (``logging.matching``)."""
    matched = (
        logging_models.MatchedNotificationSeen.objects.filter(
            delivery_id=OuterRef("delivery_id")
        )
        .order_by("seen_at")
        .values("seen_at")[:1]
    )
    return Coalesce(
        "delivery__seen_at",
        Subquery(matched, output_field=django_models.DateTimeField()),
    )


def round_mails(call_round, user):
    """Every recipient's copy of the workflow mail sent for ``call_round``'s
    proposals, newest first, each with when it was read in the portal
    (``seen_at``).

    Not the mail of a proposal whose applicant team ``user`` is on: the call
    team's view, as the proposal's timeline is."""
    queryset = (
        models.WorkflowMailDelivery.objects.filter(proposal__round=call_round)
        .annotate(seen_at=_read_at())
        .select_related(
            "proposal",
            "delivery__user",
            "delivery__email_log",
            "step_instance__call_step",
        )
        .order_by("-delivery__created", "-id")
    )
    if not (user.is_staff or user.is_support):
        queryset = queryset.exclude(
            proposal_id__in=proposal_roles.applicant_team_proposal_ids(user)
        )
    return queryset


def step_name(row) -> str | None:
    instance = row.step_instance
    if instance is None:
        return None
    return instance.call_step.name or instance.step


EXPORT_HEADERS = [
    "Sent at",
    "Proposal",
    "Proposal slug",
    "Template",
    "Notification",
    "Trigger",
    "Audience",
    "Step",
    "Recipient email",
    "Recipient name",
    "Subject",
    "Status",
    "Read at",
]


def export_rows(queryset):
    yield EXPORT_HEADERS
    for row in queryset.iterator(chunk_size=500):
        delivery = row.delivery
        user = delivery.user
        yield [
            delivery.created.isoformat(),
            row.proposal.name,
            row.proposal.slug,
            row.template,
            delivery.notification_key,
            row.trigger,
            row.audience,
            step_name(row) or "",
            delivery.email,
            user.full_name if user else "",
            delivery.subject,
            delivery.status,
            row.seen_at.isoformat() if row.seen_at else "",
        ]


# -- result notices ---------------------------------------------------------

RESULTS_TEMPLATE = "proposal_state_changed"
RESULTS_NOTIFICATION = f"proposal.{RESULTS_TEMPLATE}"
STEP_TEMPLATE = "workflow_step_event"
# The final states the results mail announces.
RESULT_TRIGGERS = (ProposalStates.ACCEPTED, ProposalStates.REJECTED)
# The audiences a result notice is addressed to: the applicant, or the
# completer of the award response, who is the applicant.
APPLICANT_AUDIENCES = (
    NotificationRuleRecipients.APPLICANT,
    NotificationRuleRecipients.RESPONSIBLE_ROLE,
)


class ResultNotices(django_models.TextChoices):
    """The mail that tells the applicant the decision."""

    # The results mail: the proposal was accepted or rejected.
    DECISION = "decision", "Decision"
    # The award response step started: the applicant is asked to accept or
    # decline the award.
    AWARD_RESPONSE = "award_response", "Award response"


class MissingNoticeReasons(django_models.TextChoices):
    """Why no result notice was sent, where it is known."""

    FAILED = "failed", "The mail server could not be reached or refused it"
    DISABLED = "disabled", "The notification is switched off on this site"
    OPTED_OUT = "opted_out", "The recipient switched the notification off"
    NO_RULE = "no_rule", "No notification or rule sends it"
    NO_RECIPIENT = "no_recipient", "The applicant has no email address"
    DECISION_HELD = (
        "decision_held",
        "The decision could not be released when the results were published",
    )


def _result_mail(prefix=""):
    """The copies of a result notice to the applicant; with ``prefix`` the
    notification-sent events logging one, whose context names the step by
    its key."""
    step_key = f"{prefix}step_key" if prefix else "step_instance__call_step__key"
    results_mail = Q(
        **{
            f"{prefix}template": RESULTS_TEMPLATE,
            f"{prefix}trigger__in": RESULT_TRIGGERS,
        }
    )
    award_mail = Q(
        **{
            f"{prefix}template": STEP_TEMPLATE,
            f"{prefix}trigger": NotificationRuleTriggers.STEP_STARTED,
            step_key: AWARD_RESPONSE_KEY,
        }
    )
    return (results_mail | award_mail) & Q(
        **{f"{prefix}audience__in": APPLICANT_AUDIENCES}
    )


def _due_result_notice(call_round):
    """The round's proposals the applicant must have been told the decision
    of: released (``Proposal.results_released``), or still held after the
    round published its results, which means releasing it failed."""
    released = Exists(
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal=OuterRef("pk"),
            is_allocation_decision=True,
            run__isnull=True,
            status__in=(
                WorkflowStepInstanceStatuses.COMPLETED,
                WorkflowStepInstanceStatuses.EXPIRED,
            ),
        )
    )
    due = Q(decision_held=False) & (
        Q(state__in=RESULT_TRIGGERS)
        | Q(
            state__in=(ProposalStates.IN_REVIEW, ProposalStates.CANCELED),
            decision_released=True,
        )
    )
    if call_round.lifecycle_state in RoundLifecycleStates.PUBLISHED:
        due |= Q(decision_held=True)
    return (
        models.Proposal.objects.filter(round=call_round)
        .alias(decision_released=released)
        .filter(due)
        .select_related("created_by")
        .order_by("name", "id")
    )


def _told_before_kept(proposal_ids):
    """Of ``proposal_ids``, those whose result notice went out before each
    copy was kept: their notification-sent event says so."""
    if not proposal_ids:
        return set()
    return set(
        logging_models.Feed.objects.filter(
            content_type=ContentType.objects.get_for_model(models.Proposal),
            object_id__in=proposal_ids,
            event__event_type=EventType.PROPOSAL_WORKFLOW_NOTIFICATION_SENT,
        )
        .filter(_result_mail("event__context__"))
        .values_list("object_id", flat=True)
    )


def _without_award_rule(proposal_ids):
    """Of ``proposal_ids``, those whose award response step has no enabled
    rule telling the applicant it started, or that have no such step."""
    if not proposal_ids:
        return set()
    steps = dict(
        models.ProposalWorkflowStepInstance.objects.filter(
            proposal_id__in=proposal_ids,
            call_step__key=AWARD_RESPONSE_KEY,
            run__isnull=True,
        ).values_list("proposal_id", "call_step_id")
    )
    told = {
        rule.workflow_step_id
        for rule in models.CallWorkflowStepNotificationRule.objects.filter(
            workflow_step_id__in=set(steps.values()),
            trigger=NotificationRuleTriggers.STEP_STARTED,
            is_enabled=True,
        ).select_related("workflow_step")
        if models.is_applicant_recipient(rule.recipient, rule.workflow_step)
    }
    return {pk for pk in proposal_ids if steps.get(pk) not in told}


def missing_result_notices(call_round, user):
    """The proposals of ``call_round`` due a result notice that no copy of
    was sent to the applicant, by name, each as a dict: the proposal, the
    notice it is due (``ResultNotices``), why none was sent where that is
    known (``MissingNoticeReasons``, else None) and when its last copy was
    recorded, if any was.

    A copy that failed, or was not sent because the notification is
    switched off for the site or the recipient, gives its status as the
    reason; when nothing was recorded, the reason is that no notification or
    rule sends the mail, or that the applicant has no address. Mail sent
    before each copy was kept counts as sent where its proposal's
    notification-sent event was logged.

    Not the proposals whose applicant team ``user`` is on, as ``round_mails``.
    """
    proposals = _due_result_notice(call_round)
    if not (user.is_staff or user.is_support):
        proposals = proposals.exclude(
            pk__in=proposal_roles.applicant_team_proposal_ids(user)
        )
    proposals = list(proposals)
    if not proposals:
        return []

    copies = defaultdict(list)
    for proposal_id, status, created in (
        models.WorkflowMailDelivery.objects.filter(
            proposal_id__in=[proposal.pk for proposal in proposals]
        )
        .filter(_result_mail())
        .order_by("delivery__created", "id")
        .values_list("proposal_id", "delivery__status", "delivery__created")
    ):
        copies[proposal_id].append((status, created))

    sent = logging_models.NotificationDelivery.Status.SENT
    missing = [
        proposal
        for proposal in proposals
        if not any(status == sent for status, _ in copies[proposal.pk])
    ]
    unrecorded = [
        proposal.pk
        for proposal in missing
        if not copies[proposal.pk] and not proposal.decision_held
    ]
    told = _told_before_kept(unrecorded)
    awards = [
        proposal.pk
        for proposal in missing
        if proposal.pk in unrecorded
        and proposal.pk not in told
        and proposal.state not in RESULT_TRIGGERS
    ]
    without_award_rule = _without_award_rule(awards)
    results_registered = (
        Notification.objects.filter(key=RESULTS_NOTIFICATION).exists()
        if len(awards) < len(unrecorded)
        else True
    )

    rows = []
    for proposal in missing:
        if proposal.pk in told:
            continue
        attempts = copies[proposal.pk]
        # A held decision's outcome is not told here: it is announced as
        # the decision, whichever mail that turns out to be.
        notice = (
            ResultNotices.DECISION
            if proposal.state in RESULT_TRIGGERS or proposal.decision_held
            else ResultNotices.AWARD_RESPONSE
        )
        if proposal.decision_held:
            reason = MissingNoticeReasons.DECISION_HELD
        elif attempts:
            reason = MissingNoticeReasons(attempts[-1][0])
        elif notice == ResultNotices.AWARD_RESPONSE:
            reason = (
                MissingNoticeReasons.NO_RULE
                if proposal.pk in without_award_rule
                else None
            )
        elif not results_registered:
            reason = MissingNoticeReasons.NO_RULE
        elif not (proposal.created_by and proposal.created_by.email):
            reason = MissingNoticeReasons.NO_RECIPIENT
        else:
            reason = None
        rows.append(
            {
                "proposal_uuid": proposal.uuid,
                "proposal_name": proposal.name,
                "proposal_slug": proposal.slug,
                "proposal_state": proposal.state,
                "notice": notice,
                "reason": reason,
                "last_attempt_at": attempts[-1][1] if attempts else None,
            }
        )
    return rows
