"""A reviewer's conflict-of-interest declaration on answering an assignment.

On a call that asks its reviewers to confirm having no conflict of interest
(``coi_declarations.required_of_reviewers``), an assignment opens the proposal
only once they have: accepting it takes the confirmation, which the review
created keeps. Until then they read what the call's invitation disclosure
level allows, and what they need to decide (``conflict_check``).

A conflict they report instead is recorded for the call's managers and blocks
the assignment. Dismissing or waiving it gives the assignment back, to be
answered -- and confirmed -- by its original deadline; so does a manager's
override of the block.
"""

from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import PermissionDenied, ValidationError

from waldur_mastermind.proposal import (
    coi_declarations,
    expert_contracts,
    models,
    proposal_roles,
)
from waldur_mastermind.proposal.enums import (
    PROPOSAL_STATES_UNDER_EVALUATION,
    SENT_TO_REVIEWER_BATCH_STATUSES,
    AssignmentBatchStatuses,
    AssignmentItemStatuses,
    COIDetectionMethods,
    COIStatuses,
)


def lock(item):
    """``item`` read again under its lock, for the caller's transaction.

    Its reviewer's pool entry is locked first, as revoking their role does
    (``reviewer_membership.lock_entry_on_role_revoke``); then the proposal, as
    withdrawing or deciding it locks it and then its items. Its batch comes
    last (``AssignmentItem.check_batch_completion``, ``give_back``). Taken in
    another order, two of these would wait for each other.
    """
    entry = models.CallReviewerPool.objects.select_for_update().get(
        pk=item.batch.reviewer_pool_entry_id
    )
    proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
        pk=item.proposal_id
    )
    item = models.AssignmentItem.objects.select_for_update().get(pk=item.pk)
    item.batch.reviewer_pool_entry = entry
    item.proposal = proposal
    return item


def unsettled_conflicts(item):
    """The conflicts of interest standing between the reviewer and the
    proposal of ``item``, but those on record when a call manager lifted its
    block (``force_unblock``). One they recused the reviewer over since then
    stands."""
    conflicts = proposal_roles.recorded_conflicts(
        item.batch.reviewer_pool_entry.reviewer.user, item.proposal
    )
    if item.overridden_at is not None:
        conflicts = conflicts.filter(
            Q(detected_at__gt=item.overridden_at)
            | Q(reviewed_at__gt=item.overridden_at)
        )
    return conflicts


def check_own(item, user):
    """Only the reviewer declares for themselves, whatever ``user`` may
    otherwise do with ``item``."""
    if user != item.batch.reviewer_pool_entry.reviewer.user:
        raise PermissionDenied(
            _("Only the reviewer can declare whether they have a conflict of interest.")
        )


def confirmation_for_review(item, user, coi_confirmed) -> dict:
    """What the review created by accepting ``item`` keeps of the reviewer's
    confirmation; empty on a call asking for none. Refused without the
    confirmation, and while a conflict of interest is on record."""
    call = item.batch.call
    if not coi_declarations.required_of_reviewers(call):
        return {}
    check_own(item, user)
    if unsettled_conflicts(item).exists():
        raise ValidationError(
            _(
                "A conflict of interest is recorded for you and this proposal; "
                "ask the call manager to resolve it."
            )
        )
    if not coi_confirmed:
        raise ValidationError(
            {
                "coi_confirmed": _(
                    "You must confirm absence of conflict of interest before "
                    "accepting this assignment."
                )
            }
        )
    return {
        "coi_confirmed": True,
        "coi_confirmed_at": timezone.now(),
        "coi_declaration_text": coi_declarations.for_reviewer(
            call, item.batch.call_step
        ),
    }


def conflict_check(item, summary, exposed):
    """What the reviewer reads to decide on a conflict of interest before
    accepting ``item``: as an evaluator role's holder does, but with the
    proposal's ``summary`` as far as the call discloses it. ``exposed`` are the
    applicant attributes the call shows (``proposal_roles.conflict_check_fields``),
    read once for a list of items. None once the assignment is answered, while
    a conflict is on record, or to a reviewer no longer in the pool."""
    if (
        item.effective_status != AssignmentItemStatuses.PENDING
        or not item.batch.reviewer_pool_entry.is_accepted
        or unsettled_conflicts(item).exists()
    ):
        return None
    return {
        **proposal_roles.conflict_check_of_proposal(item.proposal, exposed),
        "project_summary": summary,
    }


def report_conflict(item, user, coi_type, description, severity=None):
    """The reviewer reports a conflict of interest instead of accepting
    ``item``. Returns the conflict recorded, in their own words: another one
    already standing between them is settled on its own, and settling it does
    not settle what they reported.

    It is with the proposal, so every assignment of it they have yet to answer
    is blocked (``block``), as settling it gives all of them back. ``item`` is
    locked by the caller (``lock``), its proposal with it: recording a conflict
    settles the slots of its person. ``description`` is not kept on the item,
    which a call manager applying with the proposal reads; the conflict they
    do not.
    """
    if item.status != AssignmentItemStatuses.PENDING:
        raise ValidationError(
            _("Can only report a conflict of interest on pending assignments.")
        )
    # A reviewer who also manages the call sees drafts and canceled batches:
    # answering one would mark it responded, and giving it back send it.
    if item.batch.status not in SENT_TO_REVIEWER_BATCH_STATUSES:
        raise ValidationError(
            _("Can only report a conflict of interest on assignments sent to you.")
        )
    check_own(item, user)
    # Reported again after a manager lifted the block: the same one, not another.
    conflict = proposal_roles.recorded_conflicts(user, item.proposal).filter(
        status=COIStatuses.PENDING,
        detection_method=COIDetectionMethods.SELF_DISCLOSED,
        coi_type=coi_type,
        evidence_description=description,
    ).first() or proposal_roles.record_reported_conflict(
        user, item.proposal, coi_type, description, severity
    )
    standing = list(proposal_roles.recorded_conflicts(user, item.proposal))
    # Every item before any batch, which blocking them locks.
    others = list(
        models.AssignmentItem.objects.select_for_update(of=("self",))
        .filter(
            proposal=item.proposal,
            batch__reviewer_pool_entry__reviewer__user=user,
            status=AssignmentItemStatuses.PENDING,
        )
        .exclude(pk=item.pk)
        .exclude(batch__status=AssignmentBatchStatuses.CANCELLED)
        .order_by("pk")
    )
    for blocked in (item, *others):
        block(blocked, standing)
    return conflict


def block(item, conflicts):
    """``item``, locked by the caller, waits for the call's managers to settle
    ``conflicts``. An earlier override of its block no longer holds: the
    reviewer stands by the conflict. A draft batch is still to be sent, so
    nothing in it was answered."""
    sent = item.batch.status != AssignmentBatchStatuses.DRAFT
    item.status = AssignmentItemStatuses.COI_BLOCKED
    item.has_coi = True
    item.responded_at = timezone.now() if sent else None
    item.overridden_at = None
    item.overridden_by = None
    item.override_reason = ""
    item.save(
        update_fields=[
            "status",
            "has_coi",
            "responded_at",
            "overridden_at",
            "overridden_by",
            "override_reason",
        ]
    )
    item.coi_records.add(*conflicts)
    if sent:
        item.check_batch_completion()


def lapse_reason(item):
    """Why ``item`` could not be answered were its block lifted; None when it
    could."""
    entry = item.batch.reviewer_pool_entry
    if item.proposal.state not in PROPOSAL_STATES_UNDER_EVALUATION:
        return _("The proposal is no longer under evaluation.")
    if item.is_step_skipped:
        return _("The proposal skips the step this review was asked for.")
    if not entry.is_accepted:
        return _("The reviewer is no longer in this call's reviewer pool.")
    if proposal_roles.is_on_applicant_team(entry.reviewer.user, item.proposal):
        return _("The reviewer is on the proposal's applicant team.")
    return expert_contracts.refusal(
        entry.reviewer.user, item.batch.call, item.proposal.round
    )


def settle(item):
    """The conflicts blocking ``item``, locked by the caller, no longer stand:
    it is given back to its reviewer, or lapses when it can no longer be
    answered, as pending ones did when that came about."""
    reason = lapse_reason(item)
    if reason is None:
        give_back(item)
        return
    item.status = AssignmentItemStatuses.EXPIRED
    item.has_coi = False
    item.decline_reason = str(reason)
    item.save(update_fields=["status", "has_coi", "decline_reason"])


def give_back(item, **changes):
    """The blocked ``item`` waits for its reviewer's answer again, with
    ``changes`` to its other fields.

    The caller holds the lock of ``item``. Its batch is sent again when it was
    done with, or the reviewer would not see it; the deadline stays. The batch
    is locked before the item is saved, as answering its last item locks it
    (``AssignmentItem.check_batch_completion``), so it never ends as responded
    with an item pending.
    """
    batch = models.AssignmentBatch.objects.select_for_update().get(pk=item.batch_id)
    fields = {
        "status": AssignmentItemStatuses.PENDING,
        "has_coi": False,
        "responded_at": None,
        "decline_reason": "",
        **changes,
    }
    for field, value in fields.items():
        setattr(item, field, value)
    item.save(update_fields=list(fields))
    if batch.status == AssignmentBatchStatuses.RESPONDED:
        batch.status = AssignmentBatchStatuses.SENT
        batch.responded_at = None
        batch.save(update_fields=["status", "responded_at"])
