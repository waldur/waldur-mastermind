"""The workflow mail sent for a round's proposals, one row per recipient.

Each mail ``tasks.deliver_all`` sends is kept per recipient by
``broadcast_mail`` (``NotificationDelivery``: address, subject, sent or
failed or switched off). What the workflow sent it for -- the proposal, the
template, the trigger, the audience and the step -- is kept beside it here,
in ``WorkflowMailDelivery``, so the call team can list a round's mail by
proposal and trigger, and export it.

Mail sent before these were kept is not listed: its proposal's timeline
still shows it (``workflow_observability.proposal_timeline``).
"""

import logging

from django.db import transaction

from waldur_mastermind.proposal import models, proposal_roles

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


def round_mails(call_round, user):
    """Every recipient's copy of the workflow mail sent for ``call_round``'s
    proposals, newest first.

    Not the mail of a proposal whose applicant team ``user`` is on: the call
    team's view, as the proposal's timeline is."""
    queryset = (
        models.WorkflowMailDelivery.objects.filter(proposal__round=call_round)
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
        ]
