"""Experts' contracts, and the rule that a call may grant evaluation only to
an expert whose contract is signed.

A call with ``requires_expert_contract`` grants a panel member or reviewer
role on one of its rounds -- or on the call itself -- and an evaluator role
on one of its proposals, only to someone with a signed ``ExpertContract``
for that round or for the whole call. Without the setting nothing is
checked. The grants a call already holds are not taken away when a contract
is missing; ``call_team.uncontracted`` lists them for the call's managers.
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, When
from rest_framework import serializers

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_mastermind.proposal import models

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
