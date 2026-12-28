"""One list of a call's reviewers.

A reviewer joins a call in one of two ways: by accepting an invitation to its
reviewer pool, or by being given its reviewer role (CALL.REVIEWER) on the
Team tab. Everything that picks reviewers -- suggestions, affinities,
generated assignments, bids, staffing counts -- reads the pool, while direct
review grants, step notifications and the "reviewer" responsible role read the
role. The two are kept in step here, so a reviewer is never in one and not
the other:

- an accepted pool entry gives its reviewer the role;
- a granted role puts its holder in the pool as accepted;
- a revoked role marks their pool entry declined (kept, with its history,
  not deleted: assignment batches hang off it);
- an entry that stops being accepted, by whatever path, closes the
  assignments its reviewer had not answered.

On a call whose team is per round, each round has its own pool, kept in step
the same way with the reviewer role on the round (ROUND.REVIEWER). A role is
a reviewer's by the permission it carries (``call_team``).

Each direction checks before it writes, so neither sets the other off again.
"""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, RoundRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.permissions import _get_customer
from waldur_mastermind.proposal import call_team, expert_contracts, models
from waldur_mastermind.proposal.enums import (
    AssignmentBatchStatuses,
    AssignmentItemStatuses,
    ReviewerPoolInvitationStatuses,
)

GRANTED_REASON = "Given the call's reviewer role."
REVOKED_REASON = "The call's reviewer role was revoked."
LEFT_REASON = "The reviewer left the call's reviewer pool."


def _is_call_reviewer_role(role) -> bool:
    return PermissionEnum.REVIEW_PROPOSALS in call_team.team_permissions_of(role)


def _pool_of(scope):
    """``(call, round)`` of the pool a reviewer role on ``scope`` stands for,
    or None for a scope with none."""
    if isinstance(scope, models.Round):
        return scope.call, scope
    if isinstance(scope, models.Call):
        return scope, None
    return None


def _role_scope(entry):
    """Where an entry's reviewer holds the reviewer role, and which role."""
    if entry.round_id:
        return entry.round, RoundRole.REVIEWER
    return entry.call, CallRole.REVIEWER


def _entry_user(entry):
    return entry.reviewer.user if entry.reviewer_id else entry.invited_user


def _entry_of(call, user, call_round=None):
    """``user``'s entry in ``call``'s pool, or ``call_round``'s: by their
    profile, as invitee, or else an invitation sent to their address that no
    account has taken up.

    The last matters because the pool allows one entry per address: an entry
    created beside such an invitation would break ``unique_call_invited_email``.
    """
    pool = models.CallReviewerPool.objects.filter(call=call, round=call_round).order_by(
        "pk"
    )
    return (
        pool.filter(Q(reviewer__user=user) | Q(invited_user=user)).first()
        or pool.filter(models.CallReviewerPool.addressed_to(user)).first()
    )


def _link(entry, user):
    """Bind an invitation sent to ``user``'s address to their account, as
    accepting it does: to their profile when they have one, and to them."""
    if entry.reviewer_id:
        return
    profile = models.ReviewerProfile.objects.filter(user=user).first()
    if (
        profile is not None
        and not models.CallReviewerPool.objects.filter(
            call_id=entry.call_id, round_id=entry.round_id, reviewer=profile
        )
        .exclude(pk=entry.pk)
        .exists()
    ):
        entry.reviewer = profile
    entry.invited_user = user


def grant_role_on_acceptance(sender, instance, created=False, **kwargs):
    """An accepted pool entry gives its reviewer the reviewer role on the call,
    or on the entry's round."""
    if instance.invitation_status != ReviewerPoolInvitationStatuses.ACCEPTED:
        return
    if not created and not instance.tracker.has_changed("invitation_status"):
        return
    user = _entry_user(instance)
    scope, role = _role_scope(instance)
    if user is None or scope.has_user(user, role):
        return
    # Accepted, but without a signed contract the role waits for it
    # (``grant_on_signed_contract``).
    if expert_contracts.refusal(user, instance.call, instance.round):
        return
    scope.add_user_or_skip(
        user,
        role,
        created_by=instance.overridden_by or instance.invited_by,
        reason="Accepted the call's reviewer pool invitation.",
    )


def grant_on_signed_contract(contract):
    """Give the reviewer role that waited for ``contract`` to be signed: on
    each pool ``contract`` covers -- its round's, or every one of the call's
    for a contract for the whole call -- that its expert has accepted."""
    if not contract.is_signed:
        return
    entries = models.CallReviewerPool.objects.filter(
        Q(reviewer__user=contract.user) | Q(invited_user=contract.user),
        call=contract.call,
        invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
    )
    if contract.round_id:
        entries = entries.filter(round_id=contract.round_id)
    for entry in entries.select_related("call", "round"):
        scope, role = _role_scope(entry)
        if not scope.has_user(contract.user, role):
            scope.add_user_or_skip(
                contract.user,
                role,
                created_by=contract.created_by,
                reason="Accepted the call's reviewer pool invitation; contract signed.",
            )


def join_pool_on_role_grant(sender, instance, current_user=None, **kwargs):
    """Whoever is given the reviewer role on the call, or on a round of it,
    is in that pool, accepted."""
    pool = _pool_of(instance.scope)
    if pool is None or not _is_call_reviewer_role(instance.role):
        return
    (call, call_round), user = pool, instance.user
    now = timezone.now()
    with transaction.atomic():
        entry = _entry_of(call, user, call_round)
        if entry is not None:
            if entry.invitation_status == ReviewerPoolInvitationStatuses.ACCEPTED:
                return
            _link(entry, user)
            entry.invitation_status = ReviewerPoolInvitationStatuses.ACCEPTED
            entry.response_date = now
            entry.override_reason = GRANTED_REASON
            entry.overridden_by = current_user
            entry.overridden_at = now
            entry.save()
            return
        profile = models.ReviewerProfile.objects.filter(user=user).first()
        if profile is None and not user.email:
            # A pool entry names a profile or an address; with neither there
            # is nothing to list, and the role alone still works.
            return
        models.CallReviewerPool.objects.create(
            call=call,
            round=call_round,
            reviewer=profile,
            invited_user=None if profile else user,
            invited_email="" if profile else (user.email or ""),
            invited_by=current_user,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
            response_date=now,
            override_reason=GRANTED_REASON,
            overridden_by=current_user,
            overridden_at=now,
        )


def close_pending_assignments(entry, reason, round_ids=None):
    """End the assignments ``entry``'s reviewer has not answered, for
    ``reason`` -- those on proposals of ``round_ids`` alone, when given.

    Their pending items lapse as expired, as they do when the proposal is
    withdrawn, so they no longer read the proposal or can take it on; each
    keeps ``reason`` as its decline reason, and the call team is told in the
    event log, so the manager sees why and can reassign them. A sent batch
    left with nothing to answer is done (responded), as answering its last
    item makes it; a draft one left so has nothing to send and is cancelled.
    A cancelled batch already grants nothing and is left as it is. Nothing
    reopens them while the entry is not accepted (see ``extend_deadline``).
    """
    items = models.AssignmentItem.objects.filter(
        batch__reviewer_pool_entry=entry,
        status=AssignmentItemStatuses.PENDING,
    ).exclude(batch__status=AssignmentBatchStatuses.CANCELLED)
    if round_ids is not None:
        items = items.filter(proposal__round_id__in=round_ids)
    batch_ids = set(items.values_list("batch_id", flat=True))
    if not batch_ids:
        return
    closed = items.update(status=AssignmentItemStatuses.EXPIRED, decline_reason=reason)
    done = models.AssignmentBatch.objects.filter(pk__in=batch_ids).exclude(
        items__status=AssignmentItemStatuses.PENDING
    )
    done.filter(status=AssignmentBatchStatuses.SENT).update(
        status=AssignmentBatchStatuses.RESPONDED, responded_at=timezone.now()
    )
    done.filter(status=AssignmentBatchStatuses.DRAFT).update(
        status=AssignmentBatchStatuses.CANCELLED
    )
    call = entry.call
    event_logger.emit(
        "%(count)s review assignment(s) of %(reviewer)s on %(call)s not yet "
        "answered were closed: %(reason)s"
        % {
            "count": event_logger.literal(closed),
            "reviewer": event_logger.literal(entry.invitee_name),
            "call": event_logger.literal(call.name),
            "reason": event_logger.literal(reason),
        },
        event_type=EventType.REVIEW_ASSIGNMENTS_CLOSED_ON_LEAVING_POOL,
        event_context={"call": call, "reason": reason},
        scopes=[_get_customer(call)],
    )


CONTRACT_REASON = "The reviewer's expert contract no longer covers the round."


def close_assignments_without_contract(contract, deleted=False, created=False):
    """``contract``, signed, unsigned or deleted: the assignments its
    reviewer has not answered in the rounds no signed contract of theirs
    covers any longer end, as when they leave the pool. Reviews they
    accepted read on through their own reviews. A contract recorded, or
    deleted, unsigned took nothing away."""
    if created:
        return
    if deleted:
        if not contract.is_signed:
            return
    elif contract.is_signed or contract.tracker.previous("signed_on") is None:
        return
    if contract.round_id is not None:
        covered = {contract.round_id}
    else:
        covered = set(
            models.Round.objects.filter(call_id=contract.call_id).values_list(
                "pk", flat=True
            )
        )
    others = models.ExpertContract.objects.filter(
        call_id=contract.call_id, user_id=contract.user_id, signed_on__isnull=False
    ).exclude(pk=contract.pk)
    if others.filter(round__isnull=True).exists():
        return
    lost = covered - set(others.values_list("round_id", flat=True))
    if not lost:
        return
    for entry in models.CallReviewerPool.objects.filter(
        call_id=contract.call_id, reviewer__user_id=contract.user_id
    ).select_related("call"):
        close_pending_assignments(entry, CONTRACT_REASON, round_ids=lost)


def lock_entry_on_role_revoke(sender, instance, scope_deleted=False, **kwargs):
    """Lock the pool entry of whoever loses the reviewer role before the other
    receivers end what the role gave them, which locks proposals: the order in
    which answering an assignment takes the two
    (``assignment_declarations.lock``). Connected first.

    Outside a transaction no lock outlives its receiver, so there is none to
    order."""
    if scope_deleted or not transaction.get_connection().in_atomic_block:
        return
    pool = _pool_of(instance.scope)
    if pool is None or not _is_call_reviewer_role(instance.role):
        return
    entry = _entry_of(pool[0], instance.user, pool[1])
    if entry is not None:
        models.CallReviewerPool.objects.select_for_update().filter(pk=entry.pk).first()


def leave_pool_on_role_revoke(sender, instance, scope_deleted=False, **kwargs):
    """Whoever loses the reviewer role on the call, or on a round of it, is
    no longer an accepted member of that pool: their entry is marked
    declined, not deleted, and the assignments they have not answered
    close. A pool deleted with its call or round is left alone."""
    if scope_deleted:
        return
    pool = _pool_of(instance.scope)
    if pool is None or not _is_call_reviewer_role(instance.role):
        return
    call, call_round = pool
    entry = _entry_of(call, instance.user, call_round)
    if entry is None:
        return
    with transaction.atomic():
        # Locked, as sending a batch and extending its deadline lock it: none
        # of them acts on a stale status of the entry.
        entry = models.CallReviewerPool.objects.select_for_update().get(pk=entry.pk)
        if entry.invitation_status != ReviewerPoolInvitationStatuses.ACCEPTED:
            return
        entry.invitation_status = ReviewerPoolInvitationStatuses.DECLINED
        entry.decline_reason = REVOKED_REASON
        entry.response_date = timezone.now()
        # Saving it closes the reviewer's pending assignments
        # (``close_assignments_on_leaving_pool``).
        entry.save()


def close_assignments_on_leaving_pool(sender, instance, created=False, **kwargs):
    """A pool entry that stops being accepted, by whatever path, ends the
    assignments its reviewer has not answered: re-accepting it later must
    not bring them back."""
    if created or not instance.tracker.has_changed("invitation_status"):
        return
    if instance.is_accepted:
        return
    if (
        instance.tracker.previous("invitation_status")
        != ReviewerPoolInvitationStatuses.ACCEPTED
    ):
        return
    close_pending_assignments(instance, instance.decline_reason or LEFT_REASON)


def sync_call_reviewers(calls):
    """Bring each call's pool and reviewer role into step, for data written
    around the signals above (a demo preset's rows, say): every holder of the
    role joins the pool as accepted, and every accepted member gets the role.
    """
    for call in calls:
        grants = UserRole.objects.filter(
            Q(
                content_type=ContentType.objects.get_for_model(models.Call),
                object_id=call.pk,
            )
            | Q(
                content_type=ContentType.objects.get_for_model(models.Round),
                object_id__in=call.round_set.values("pk"),
            ),
            is_active=True,
        ).select_related("role__template", "user")
        for grant in grants:
            join_pool_on_role_grant(None, grant)
        for entry in models.CallReviewerPool.objects.filter(
            call=call, invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED
        ):
            grant_role_on_acceptance(None, entry, created=True)
