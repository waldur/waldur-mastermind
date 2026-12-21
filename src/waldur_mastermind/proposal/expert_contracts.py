"""Experts' contracts, and the rule that a call lets an expert evaluate only
under a signed contract.

On a call with ``requires_expert_contract`` a panel member's or reviewer's
role on one of its rounds -- or on the call itself -- a panel chair seat and
an evaluator role on one of its proposals may be given before the expert's
``ExpertContract`` for that round, or for the whole call, is signed: they
wait for it (``expert_activation``). Without the setting nothing is checked.

The contract is a condition of a panel member's role, and of an evaluator
role, being in effect, checked whenever it is used (``in_force_q``): a role
given ahead of the contract, granted before the call required contracts, or
whose contract was unsigned or removed since, is kept --
``call_team.uncontracted`` lists it for the call's managers -- but opens
none of the round's proposals until a signed contract covers the round.
Recording the second signature gives the access at once; unsigning or
deleting the contract takes it away. A reviewer reads through their own
reviews, and none is given to them without a signed contract
(``check_signed``).
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, When
from rest_framework import serializers

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_mastermind.proposal import models


def required(call) -> bool:
    """Whether ``call``'s roles are in effect only under a signed contract."""
    return call.requires_expert_contract


# What a panel member's or a reviewer's role carries, on a call or a round.
TEAM_PERMISSIONS = (PermissionEnum.EVALUATE_PROPOSALS, PermissionEnum.REVIEW_PROPOSALS)


def covering_q(call, round=None, prefix=""):
    """Signed contracts covering ``round`` of ``call`` -- or, without a
    round, the whole call: a contract for one round never covers another."""
    p = prefix
    scope = Q(**{f"{p}round__isnull": True})
    if round is not None:
        scope |= Q(**{f"{p}round": round})
    return Q(**{f"{p}call": call, f"{p}signed_on__isnull": False}) & scope


def covering_exists(user, call, round):
    """``Exists`` over a signed contract of ``user`` covering ``round`` of
    ``call``: one for that round, or for the whole call. Each argument is a
    value or an expression naming the outer query's field (``OuterRef``)."""
    return Exists(
        models.ExpertContract.objects.filter(
            user=user, call=call, signed_on__isnull=False
        ).filter(Q(round__isnull=True) | Q(round=round))
    )


def in_force_q(user, round_path=""):
    """A ``Q`` on rows that name a round through ``round_path`` (``"round"``
    on proposals, ``"proposal__round"`` on their rows, empty on rounds
    themselves): the round's call requires no expert contract, or ``user``
    -- a user or an expression -- has a signed one covering the round."""
    if round_path:
        call_ref, round_ref = f"{round_path}__call", round_path
    else:
        call_ref, round_ref = "call", "pk"
    return Q(**{f"{call_ref}__requires_expert_contract": False}) | Q(
        covering_exists(user, OuterRef(call_ref), OuterRef(round_ref))
    )


def is_signed(user, call, round=None) -> bool:
    return models.ExpertContract.objects.filter(
        covering_q(call, round), user=user
    ).exists()


def signed_user_ids(call, round=None) -> set[int]:
    return set(
        models.ExpertContract.objects.filter(covering_q(call, round)).values_list(
            "user_id", flat=True
        )
    )


def is_in_force(user, call, round) -> bool:
    """Whether a role of ``user``'s on ``call`` may be used for ``round``:
    the call requires no expert contract, or a signed one covers the round."""
    if not required(call):
        return True
    return is_signed(user, call, round)


def awaiting_message(call, round=None) -> str:
    """What a holder waiting for their contract is told when they try to use
    the role."""
    where = f"the round {round.name}" if round is not None else "the call"
    return (
        f"You have no signed expert contract for {where} of {call.name}: the "
        "proposal opens to you once the call's managers record it as signed."
    )


def refusal(user, call, round=None) -> str | None:
    """Why ``user`` may not be given evaluation on ``round`` of ``call`` for
    want of a contract, or None when they may."""
    if not call.requires_expert_contract or is_signed(user, call, round):
        return None
    where = f"the round {round.name}" if round is not None else "the call"
    return (
        f"{user.full_name or user.username} has no signed expert contract for "
        f"{where}. Record the contract's signature first."
    )


def check_signed(user, call, round=None, field="user"):
    message = refusal(user, call, round)
    if message:
        raise serializers.ValidationError({field: message})


def uncovered_round(user, call, proposals):
    """The first round of ``proposals`` (of ``call``) that no signed contract
    of ``user``'s covers, on a call requiring one; None when there is none."""
    if not required(call):
        return None
    for proposal in proposals:
        if not is_signed(user, call, proposal.round):
            return proposal.round
    return None


def check_covers(user, call, proposals, field="user"):
    """Refuse review work for ``user`` on ``proposals`` of a round their
    contract does not cover: the role waits for it."""
    call_round = uncovered_round(user, call, proposals)
    if call_round is not None:
        raise serializers.ValidationError({field: refusal(user, call, call_round)})


def with_access(contracts):
    """Annotate ``has_access``: whether the contract's expert holds a panel
    member's or a reviewer's role where it covers -- on its round or on the
    call, or, for a contract for the whole call, on the call or any of its
    rounds."""
    call_ct = ContentType.objects.get_for_model(models.Call)
    round_ct = ContentType.objects.get_for_model(models.Round)
    grants = UserRole.objects.filter(
        user=OuterRef("user_id"),
        is_active=True,
        role__permissions__permission__in=TEAM_PERMISSIONS,
    )
    on_call = Q(content_type=call_ct, object_id=OuterRef("call_id"))
    on_round = Q(content_type=round_ct, object_id=OuterRef("round_id"))
    on_any_round = Q(
        content_type=round_ct,
        object_id__in=models.Round.objects.filter(
            call_id=OuterRef(OuterRef("call_id"))
        ).values("pk"),
    )
    return contracts.annotate(
        _on_round=Exists(grants.filter(on_call | on_round)),
        _on_call=Exists(grants.filter(on_call | on_any_round)),
    ).annotate(
        has_access=Case(
            When(round__isnull=True, then="_on_call"),
            default="_on_round",
            output_field=BooleanField(),
        )
    )
