"""One contribution given more time than its step.

A call manager gives one evaluator more time on selected proposals: the
contribution's own due date (``StepContribution.due_at``) is set later than
its step's deadline, on one contribution (``extend``) or on several selected
ones at once (``extend_many``). Nothing else moves: the person's
contributions to other proposals, and the other evaluators' contributions to
the same step, keep their dates.

An extension moves the step's expiry to the latest date its contributions
were given. At the step's deadline (``tasks.mark_expired_workflow_steps``):

- a contribution due later stays open, and the step waits
  (``step_waits_past_deadline``) rather than expire, for as long as one of
  its contributions was given a date still ahead -- open, or submitted and
  waiting for the step's completer;
- every other open contribution of the step lapses at its own date
  (``lapse_past_due``), as it would have lapsed with the step, and comes
  back should the step's deadline move ahead again (``reopen_lapsed``);
- a contribution given more time and still open at its own date lapses
  then;
- the step is completed as ever meanwhile -- by its completer, or by the
  last contribution in on a step whose outcome its contributions decide
  (``workflow_service.complete_from_contributions``), gates and transition
  mode as ever -- or expires once the last of those dates has passed.

Reminders of a contribution's own date go to those who hold it, by the
step's deadline-approaching rules, instead of the step's own reminder
(``tasks.send_workflow_step_deadline_reminders``); a review given more time
is due, reminded and cancelled at its own date (``Review.step_deadline``).

Who may: staff, and the call's managers and organisers driving its workflow
who are not on the proposal's applicant team
(``permissions.user_oversees_contributions``). Each extension is logged on
the proposal's feed, for the call team, naming who extended which
contribution from and to which date.

Locks: the proposal, the step, then the contribution -- the order of the
step actions, submitting a contribution, and the expiry sweep -- so an
extension and a submission or an expiry of the same contribution cannot
interleave.
"""

import dataclasses
import logging
from datetime import datetime

from django.db import transaction
from django.db.models import (
    DateTimeField,
    Exists,
    F,
    Max,
    OuterRef,
    Q,
    Subquery,
    TextChoices,
)
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from waldur_core.core.models import User
from waldur_mastermind.proposal import (
    activity,
    archive,
    change_requests,
    contributions,
    models,
    proposal_roles,
    workflow_service,
)
from waldur_mastermind.proposal import permissions as proposal_permissions
from waldur_mastermind.proposal.enums import (
    OPEN_CONTRIBUTION_STATUSES,
    ChangeRequestResolutions,
    NotificationRuleTriggers,
    OnDeadline,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
)

logger = logging.getLogger(__name__)

Statuses = StepContributionStatuses

# The most contributions one bulk request takes: each is extended in its own
# transaction, within the request.
MAX_CONTRIBUTIONS = 200

NOT_FOUND = _("Not found in this call.")
MAY_NOT_ACT = _("You cannot give this contribution more time.")
MOVED = _("The contribution moved to another step meanwhile; try again.")
UNEXPECTED = _("The contribution could not be extended; the error has been logged.")


class ExtensionError(ValueError):
    """Why a contribution is not given the date asked for."""


class BulkResults(TextChoices):
    EXTENDED = "extended", "Extended"
    REFUSED = "refused", "Refused"


# =============================================================================
# A contribution's own date
# =============================================================================


def is_extended(contribution) -> bool:
    """Whether ``contribution`` was given a date of its own, later than its
    step's deadline. Only a date the call's managers gave it counts
    (``extended_at``): a slot's date left behind by a step whose deadline
    moved without it is the step's."""
    deadline = contribution.proposal_step.deadline
    return (
        contribution.extended_at is not None
        and deadline is not None
        and contribution.due_at is not None
        and contribution.due_at > deadline
    )


def own_due(contribution) -> datetime | None:
    """When ``contribution`` is due: its own date when it was given more
    time or reopened it after its step, else its step's deadline."""
    if is_extended(contribution) or contributions.is_being_revised(contribution):
        return contribution.due_at
    return contribution.proposal_step.deadline


# Contributions given a date of their own later than their step's deadline
# (``is_extended``), for querysets.
extended_q = contributions.extended_q


def holder_ids(contribution) -> set[int]:
    """Who holds ``contribution``, and is reminded of its date: its
    contributor, or the team of the offering a per-offering slot assesses,
    and the person it is handed to while they may take it over."""
    if contribution.requested_offering_id and not contribution.is_additional:
        # Nobody on the applicant team fills an evaluation of the proposal,
        # their offering's included (``owns_slot``).
        ids = {
            row["user_id"]
            for row in contributions.offering_role_holder_ids(
                contribution.requested_offering.offering_id
            )
        } - proposal_roles.applicant_team_user_ids(contribution.proposal_step.proposal)
    elif contribution.contributor_id:
        ids = {contribution.contributor_id}
    else:
        ids = set()
    delegate_id = contributions.effective_delegate_id(contribution)
    if delegate_id is not None:
        ids.add(delegate_id)
    return ids


def open_holder_ids(instance) -> set[int]:
    """Who holds an open contribution of the step ``instance``. While one of
    its contributions was given more time, each is reminded of its own date,
    and left out of the step's reminders to its contributors, which tell the
    step's later date (``tasks.send_workflow_step_deadline_reminders``)."""
    ids = set()
    for contribution in instance.contributions.filter(
        status__in=OPEN_CONTRIBUTION_STATUSES
    ).select_related("delegate", "requested_offering"):
        contribution.proposal_step = instance
        ids |= holder_ids(contribution)
    return ids


# =============================================================================
# The step's own date, as its contributions move it
# =============================================================================


def extends_step(contribution) -> bool:
    """``contributions.extends_step_q`` for one contribution, its step
    attached."""
    return (
        contribution.status in contributions.EXTENDING_STATUSES
        and is_extended(contribution)
        and (not contribution.is_additional or contribution.change_requests.exists())
    )


def effective_deadline(instance, slots=None) -> datetime | None:
    """When the step ``instance`` is due: its deadline, or the latest date
    one of its contributions was given past it while open or submitted
    (``contributions.extends_step_q``) -- the step waits until then
    (``step_waits_past_deadline``), and its completer is reminded of that
    date, not of its own. ``slots`` are its contributions, when already
    loaded: no query then."""
    deadline = instance.deadline
    if deadline is None:
        return None
    if slots is None:
        latest = contributions.latest_extended_due(instance)
    else:
        latest = None
        for slot in slots:
            slot.proposal_step = instance
            if extends_step(slot) and (latest is None or slot.due_at > latest):
                latest = slot.due_at
    return deadline if latest is None else max(deadline, latest)


def effective_deadline_expression():
    """``effective_deadline`` of each step of a queryset of them."""
    latest = (
        models.StepContribution.objects.filter(proposal_step=OuterRef("pk"))
        .filter(contributions.extends_step_q())
        .order_by()
        .values("proposal_step")
        .annotate(latest=Max("due_at"))
        .values("latest")
    )
    return Greatest(
        F("deadline"),
        Coalesce(Subquery(latest), F("deadline")),
        output_field=DateTimeField(),
    )


# =============================================================================
# Giving a contribution more time
# =============================================================================


def extension_refusal(proposal, contribution, due_at, now=None) -> str | None:
    """Why ``contribution`` of ``proposal`` cannot be due at ``due_at``, or
    None. Its step comes attached (``contribution.proposal_step``)."""
    now = now or timezone.now()
    instance = contribution.proposal_step
    call_step = instance.call_step
    step_name = call_step.name or instance.step
    if archive.freezes_step(proposal, instance):
        return str(models.CALL_ARCHIVED_MESSAGE)
    if contribution.status not in OPEN_CONTRIBUTION_STATUSES:
        return (
            f"The contribution is {contribution.status}: only an open one is "
            "given more time."
        )
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE:
        return (
            f"The step '{step_name}' is {instance.status}: its contributions "
            "are no longer due."
        )
    if call_step.kind == StepKinds.APPLICANT_ACTION:
        return (
            "An applicant's step is given more time by moving the step's "
            "deadline, not one contribution's."
        )
    if contribution.is_additional and not contributions.open_reopening(contribution):
        return (
            "An additional assessment does not hold its step: it cannot be "
            "given time past the step's deadline."
        )
    if instance.deadline is None:
        return f"The step '{step_name}' has no deadline to give more time past."
    if due_at <= now:
        return "The new due date must be in the future."
    if due_at <= instance.deadline:
        return (
            "The new due date must be later than the step's deadline, "
            f"{instance.deadline.isoformat()}."
        )
    if contribution.due_at == due_at:
        return "The contribution is already due then."
    return None


def extend(proposal, contribution, user, due_at):
    """Make ``contribution`` of ``proposal`` due at ``due_at``, later than its
    step's deadline, and log it. Its reminders are sent again against the
    new date. Returns the date it was due before.

    The caller holds the proposal's, the step's and the contribution's row
    locks, in that order, inside a transaction; the step comes attached.
    Raises ``ExtensionError`` with the reason when it may not be.
    """
    refusal = extension_refusal(proposal, contribution, due_at)
    if refusal:
        raise ExtensionError(refusal)
    instance = contribution.proposal_step
    previous = own_due(contribution)
    step_was_due = effective_deadline(instance)
    contribution.due_at = due_at
    contribution.extended_at = timezone.now()
    contribution.sent_notifications = []
    contribution.save(
        update_fields=["due_at", "extended_at", "sent_notifications", "modified"]
    )
    step_due = effective_deadline(instance)
    if step_due != step_was_due:
        _move_step_reminders(instance, contribution, step_was_due, step_due)
    activity.log_contribution_deadline_extended(contribution, user, previous)
    return previous


def _move_step_reminders(instance, contribution, step_was_due, step_due):
    """The step is due at another date now, later or -- a contribution's
    date brought back -- earlier: its reminders are sent again against it.
    The first time it is due later than its own deadline, the reminders it
    sent of that deadline are its other open contributions' from now on, as
    each is reminded of its own date while it is held
    (``tasks._send_contribution_deadline_reminders``)."""
    sent = [
        key
        for key in instance.sent_notifications
        if key.startswith(NotificationRuleTriggers.DEADLINE_APPROACHING)
    ]
    # A step held overdue (#1710) due later again is overdue, and told of it,
    # only once that date passes, as when its own deadline moves
    # (``round_steps._rearm``).
    overdue = [
        key
        for key in instance.sent_notifications
        if key == workflow_service.OVERDUE_LEDGER_KEY and step_due > timezone.now()
    ]
    if not sent and not overdue:
        return
    if step_was_due == instance.deadline:
        instance.contributions.filter(status__in=OPEN_CONTRIBUTION_STATUSES).exclude(
            pk=contribution.pk
        ).exclude(extended_q()).update(sent_notifications=sent)
    instance.sent_notifications = [
        key for key in instance.sent_notifications if key not in [*sent, *overdue]
    ]
    instance.save(update_fields=["sent_notifications"])


def lock(contribution_id):
    """``(proposal, step, contribution)`` locked in the order of the step
    actions, the step attached to the contribution and the proposal to the
    step. Raises ``ExtensionError`` when the contribution moved to another
    step between reading and locking it, and ``StepContribution.DoesNotExist``
    when it is gone."""
    row = (
        models.StepContribution.objects.filter(pk=contribution_id)
        .values("proposal_step_id", "proposal_step__proposal_id")
        .get()
    )
    proposal = (
        models.Proposal.objects.select_for_update(of=("self",))
        .select_related("round__call")
        .get(pk=row["proposal_step__proposal_id"])
    )
    instance = (
        models.ProposalWorkflowStepInstance.objects.select_for_update(of=("self",))
        .select_related("call_step")
        .get(pk=row["proposal_step_id"])
    )
    contribution = (
        models.StepContribution.objects.select_for_update(of=("self",))
        .select_related("contributor", "requested_offering__offering")
        .get(pk=contribution_id)
    )
    if contribution.proposal_step_id != instance.pk:
        raise ExtensionError(str(MOVED))
    instance.proposal = proposal
    contribution.proposal_step = instance
    return proposal, instance, contribution


@dataclasses.dataclass
class _Row:
    contribution_uuid: str
    status: str
    detail: str
    proposal_uuid: str = ""
    proposal_name: str = ""
    step_name: str = ""
    contributor_name: str = ""
    previous_due_at: datetime | None = None
    due_at: datetime | None = None


def _told(row, proposal, contribution):
    """Fill in the details of a contribution the user may act on."""
    instance = contribution.proposal_step
    row.proposal_uuid = proposal.uuid.hex
    row.proposal_name = proposal.name
    row.step_name = instance.call_step.name or instance.step
    row.contributor_name = activity.contribution_holder(contribution)
    return row


def extend_many(call, user, contribution_uuids, due_at, staff=False):
    """Make each named contribution of ``call`` due at ``due_at``, each as
    ``extend`` does and in its own transaction, so one refused does not undo
    the others. Returns a row per contribution, in the order named: extended
    with the date it was due before, or refused with the reason. Of a
    contribution the user may not act on, or not of the call, only its id and
    the reason are told."""
    uuids = list(dict.fromkeys(uuid.hex for uuid in contribution_uuids))
    ids = {
        uuid.hex: pk
        for uuid, pk in models.StepContribution.objects.filter(
            uuid__in=uuids, proposal_step__proposal__round__call=call
        ).values_list("uuid", "pk")
    }
    rows = []
    for uuid in uuids:
        pk = ids.get(uuid)
        if pk is None:
            rows.append(_Row(uuid, BulkResults.REFUSED, str(NOT_FOUND)))
            continue
        rows.append(_extend_one(pk, uuid, user, due_at, staff))
    return [dataclasses.asdict(row) for row in rows]


def _extend_one(pk, uuid, user, due_at, staff):
    try:
        with transaction.atomic():
            proposal, _instance, contribution = lock(pk)
            if not (
                staff
                or proposal_permissions.user_oversees_contributions(user, proposal)
            ):
                return _Row(uuid, BulkResults.REFUSED, str(MAY_NOT_ACT))
            try:
                previous = extend(proposal, contribution, user, due_at)
            except ExtensionError as e:
                row = _Row(
                    uuid, BulkResults.REFUSED, str(e), due_at=own_due(contribution)
                )
                return _told(row, proposal, contribution)
    except models.StepContribution.DoesNotExist:
        return _Row(uuid, BulkResults.REFUSED, str(NOT_FOUND))
    except ExtensionError as e:
        return _Row(uuid, BulkResults.REFUSED, str(e))
    except Exception:
        # One contribution's failure does not take the others' down with it.
        logger.exception("Failed to extend step contribution %s", uuid)
        return _Row(uuid, BulkResults.REFUSED, str(UNEXPECTED))
    row = _Row(
        uuid,
        BulkResults.EXTENDED,
        "Extended.",
        previous_due_at=previous,
        due_at=contribution.due_at,
    )
    return _told(row, proposal, contribution)


# =============================================================================
# The step's deadline passed
# =============================================================================


def _open_past_due(now) -> Q:
    """Open contributions whose own date has passed, on a step past its
    deadline: all but those given more time and still within it."""
    return Q(status__in=OPEN_CONTRIBUTION_STATUSES) & (
        Q(extended_at__isnull=True)
        | Q(due_at__isnull=True)
        | Q(due_at__lte=now)
        | Q(due_at__lte=F("proposal_step__deadline"))
    )


def step_waits_past_deadline(instance, now=None) -> bool:
    """Whether the active step ``instance``, past its deadline, waits rather
    than expire: while one of its contributions was given a date of its own
    still ahead, open or already submitted (``contributions.holds_step_q``).
    An extension so moves the step's expiry to the latest such date: its
    completer has until then to complete it, whatever completes it -- the
    completer's own decision, or the last contribution in on a step whose
    outcome they decide. The caller holds the step's row lock.

    A step set to hold the proposal when overdue (``on_deadline``, #1710)
    waits the same way: it is overdue, and held as such
    (``workflow_service.expire_step``), only once that date passes too, and
    none of its contributions lapses meanwhile (``lapse_past_due``).
    """
    now = now or timezone.now()
    return instance.contributions.filter(contributions.holds_step_q(now)).exists()


def waits_without_lapse_q(now) -> Q:
    """Steps past their deadline that wait (``step_waits_past_deadline``)
    with nothing of theirs to lapse yet: the expiry sweep need not lock
    them. A pre-filter, read without a lock; the sweep asks again under it.
    A step that holds when overdue lapses nothing (``lapse_past_due``)."""
    contributions_of = models.StepContribution.objects.filter(
        proposal_step=OuterRef("pk")
    )
    return Exists(contributions_of.filter(contributions.holds_step_q(now))) & (
        Q(call_step__on_deadline=OnDeadline.HOLD)
        | Q(call_step__approved_by_step__isnull=False)
        | ~Exists(contributions_of.filter(_open_past_due(now)))
    )


def lapse_past_due(instance, now=None) -> int:
    """Expire the open contributions of the step ``instance``, past its
    deadline, whose own date has passed, as the step's expiry would have:
    their reopenings lapse too. The step waits for the others. Each is
    marked (``lapsed_at``) to reopen should the step's deadline move ahead
    again (``reopen_lapsed``). The caller holds the proposal's and the
    step's row locks. Returns how many lapsed.

    A step that holds the proposal when overdue keeps its contributions open
    past their dates (``workflow_service.waits_when_overdue``): none lapses.
    """
    now = now or timezone.now()
    if workflow_service.waits_when_overdue(instance):
        return 0
    due = instance.contributions.filter(_open_past_due(now))
    change_requests.close_open_of_contributions(due, ChangeRequestResolutions.LAPSED)
    return due.update(status=Statuses.EXPIRED, lapsed_at=now, modified=now)


def settle_waiting_step(proposal, instance, now=None):
    """The step ``instance`` waits past its deadline for a contribution
    given more time (``step_waits_past_deadline``): its other open
    contributions lapse at their dates (``lapse_past_due``), and should that
    leave none open, a step its contributions complete is completed as the
    last one in would have completed it
    (``workflow_service.complete_once_contributions_close``) -- the step's
    expiry moved to the later date, its work is in before it. The caller
    holds the proposal's and the step's row locks inside a transaction.
    Returns ``(completed, next_instance)``."""
    if not lapse_past_due(instance, now):
        return False, None
    return workflow_service.complete_once_contributions_close(proposal, instance)


def reopen_lapsed(instance, now=None) -> int:
    """Reopen the slots of the active step ``instance`` that lapsed at their
    date while it waited (``lapse_past_due``), now that its deadline is ahead
    again (``round_steps._rearm``): the step would not have lapsed them
    under its new deadline. Each comes back only while its holder may still
    fill it, as the standing checks decide for a person's slot
    (``contributions.sync_role_slots``, ``sync_lead_slots`` on a lead-only
    step); a per-offering slot comes back to its offering's team. A review's
    slot stays closed: its review was cancelled at that date. The caller
    holds the step's row lock. Returns how many reopened."""
    now = now or timezone.now()
    if instance.status != WorkflowStepInstanceStatuses.ACTIVE or (
        instance.deadline is not None and instance.deadline <= now
    ):
        return 0
    lapsed = instance.contributions.filter(
        status=Statuses.EXPIRED, lapsed_at__isnull=False, review__isnull=True
    )
    rows = list(lapsed.values_list("pk", "contributor_id", "requested_offering_id"))
    if not rows:
        return 0
    reopened = lapsed.update(status=Statuses.PENDING, lapsed_at=None, modified=now)
    proposal = instance.proposal
    pks = [pk for pk, _, _ in rows]
    people = {user_id for _, user_id, offering in rows if user_id and not offering}
    for user in User.objects.filter(pk__in=people).order_by("pk"):
        contributions.sync_role_slots(user, proposal, slots_q=Q(pk__in=pks))
    call_step = instance.call_step
    if call_step.contributors_lead_only:
        role = proposal_roles.resolve_role(
            proposal.round.call, call_step.contributor_source
        )
        if role is not None:
            contributions.sync_lead_slots(proposal, role)
    return reopened
