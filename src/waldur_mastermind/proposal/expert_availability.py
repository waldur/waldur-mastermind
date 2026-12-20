"""Experts' availability per round, and the rule that a call may give its
panel-based evaluator roles only to the experts available for the round.

An expert answers themselves whether they are available to evaluate the
proposals of a round (a cut-off) of a call they sit on the panel of
(``answer``). The call's managers may confirm or override that answer
(``decide``); their decision, when they made one, is what counts, else the
expert's own answer. Without either, the expert is not available.

On a call that ``evaluators_need_availability``, an evaluator role held
through the members of the proposal's panel -- a rapporteur, say -- is
offered (``role_assignment_candidates``) and given (``proposal_roles.assign``)
only to members available for the proposal's round. Without the setting
availability is recorded and shown, and nothing is narrowed.
"""

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.permissions.enums import RoleEnum
from waldur_mastermind.proposal import call_team, models, panels
from waldur_mastermind.proposal.enums import (
    ExpertAvailabilityAnswers,
    ProposalRoleEligibility,
    RoundLifecycleStates,
)

# A round whose results are out has nobody left to pick.
ANSWERABLE_Q = Q(lifecycle_state__isnull=True) | Q(
    lifecycle_state__in=(RoundLifecycleStates.EVALUATING, RoundLifecycleStates.DECIDING)
)


def required(call) -> bool:
    return call.evaluators_need_availability


def applies_to(role) -> bool:
    """Whether who may hold ``role`` is narrowed to the available experts:
    a role held through the members of the proposal's panel, on a call that
    asks for availability."""
    return role.eligible_from == ProposalRoleEligibility.PANEL_MEMBER and required(
        role.call
    )


def available_q(prefix=""):
    """A ``Q`` on availability rows: available as the call's managers
    decided, or as the expert answered while the managers decided nothing."""
    p = prefix
    available = ExpertAvailabilityAnswers.AVAILABLE
    return Q(**{f"{p}office_decision": available}) | Q(
        **{f"{p}office_decision": "", f"{p}expert_answer": available}
    )


def available_user_ids(call_round) -> set[int]:
    """Ids of the experts available for ``call_round``."""
    return set(
        models.ExpertAvailability.objects.filter(round=call_round)
        .filter(available_q())
        .values_list("user_id", flat=True)
    )


def is_available(user, call_round) -> bool:
    return (
        models.ExpertAvailability.objects.filter(round=call_round, user=user)
        .filter(available_q())
        .exists()
    )


def by_user(call_round, user_ids) -> dict:
    """The availability rows of ``call_round`` of the users ``user_ids``, by
    user id."""
    return {
        row.user_id: row
        for row in models.ExpertAvailability.objects.filter(
            round=call_round, user_id__in=user_ids
        )
    }


def narrow(role, users, call_round):
    """``users`` but those not available for ``call_round``, when ``role``
    asks for available experts; ``users`` as given otherwise."""
    if not applies_to(role):
        return users
    return users.filter(
        id__in=models.ExpertAvailability.objects.filter(round=call_round)
        .filter(available_q())
        .values("user_id")
    )


def refusal(user, role, call_round) -> str | None:
    """Why ``user`` may not be given ``role`` on a proposal of
    ``call_round`` for want of availability, or None when they may."""
    if not applies_to(role) or is_available(user, call_round):
        return None
    return (
        f"{user.full_name or user.username} is not available for the round "
        f"{call_round.name}: they answer it themselves, or the call's managers "
        "mark them available."
    )


def check_available(user, role, call_round, field="user"):
    message = refusal(user, role, call_round)
    if message:
        raise serializers.ValidationError({field: message})


# -- the experts' side -----------------------------------------------------------


def answerable_rounds(user):
    """The rounds ``user`` may answer for: those of the calls they hold the
    panel member role for, on the round or on its call, whose results are
    not out yet."""
    return (
        models.Round.objects.filter(
            pk__in=call_team.round_ids(user, RoleEnum.CALL_PANEL_MEMBER)
        )
        .filter(ANSWERABLE_Q)
        .exclude(call__state=models.Call.States.ARCHIVED)
    )


def _check_open(call_round):
    if not models.Round.objects.filter(pk=call_round.pk).filter(ANSWERABLE_Q).exists():
        raise serializers.ValidationError(
            {"round_uuid": "The round's results are out: availability is closed."}
        )


@transaction.atomic
def answer(user, call_round, available, note=""):
    """``user`` answers whether they are available for ``call_round``.

    Refused for a round they hold no panel member role for, and for one
    whose results are out. The call managers' decision, when made, still
    counts over the answer.
    """
    if not call_team.holds(user, call_round, RoleEnum.CALL_PANEL_MEMBER):
        raise serializers.ValidationError(
            {"round_uuid": "You are not a panel member of this round."}
        )
    _check_open(call_round)
    row, _ = models.ExpertAvailability.objects.select_for_update().get_or_create(
        round=call_round, user=user
    )
    row.expert_answer = (
        ExpertAvailabilityAnswers.AVAILABLE
        if available
        else ExpertAvailabilityAnswers.UNAVAILABLE
    )
    row.expert_note = note or ""
    row.expert_answered_at = timezone.now()
    row.save(
        update_fields=["expert_answer", "expert_note", "expert_answered_at", "modified"]
    )
    return row


# -- the call managers' side -----------------------------------------------------


@transaction.atomic
def decide(call_round, user, decision, decided_by, note=""):
    """The call's managers confirm or override whether ``user`` is available
    for ``call_round``; an empty ``decision`` leaves it to the expert's own
    answer again. Only for a panel member of the round."""
    if not call_team.holds(user, call_round, RoleEnum.CALL_PANEL_MEMBER):
        raise serializers.ValidationError(
            {"user_uuid": "The user is not a panel member of this round."}
        )
    _check_open(call_round)
    row, _ = models.ExpertAvailability.objects.select_for_update().get_or_create(
        round=call_round, user=user
    )
    row.office_decision = decision or ""
    row.office_note = (note or "") if decision else ""
    row.office_decided_by = decided_by if decision else None
    row.office_decided_at = timezone.now() if decision else None
    row.save(
        update_fields=[
            "office_decision",
            "office_note",
            "office_decided_by",
            "office_decided_at",
            "modified",
        ]
    )
    return row


# -- reading ---------------------------------------------------------------------


def _panel_refs(call, call_round, user_ids) -> dict[int, list[dict]]:
    """The call's panels each of ``user_ids`` chairs or sits on, by user id,
    as far as ``panels`` counts them for the round."""
    refs: dict[int, list[dict]] = {user_id: [] for user_id in user_ids}
    for panel in models.CallPanel.objects.filter(call=call).order_by("order", "id"):
        chair = panels.chair_of_panel(panel, call_round)
        members = set(
            panels.members_of(panel, call_round)
            .filter(id__in=user_ids)
            .values_list("id", flat=True)
        )
        if chair is not None and chair.pk in refs:
            members.add(chair.pk)
        for user_id in members:
            refs[user_id].append(
                {
                    "uuid": panel.uuid,
                    "name": panel.name,
                    "is_chair": chair is not None and chair.pk == user_id,
                }
            )
    return refs


def describe(call_round, users) -> list[dict]:
    """Each of ``users`` with their availability for ``call_round``, as
    ``ExpertAvailabilitySerializer`` reads it."""
    users = list(users)
    user_ids = [user.pk for user in users]
    rows = {
        row.user_id: row
        for row in models.ExpertAvailability.objects.filter(
            round=call_round, user_id__in=user_ids
        ).select_related("office_decided_by")
    }
    call = call_round.call
    refs = _panel_refs(call, call_round, user_ids)
    result = []
    for user in users:
        row = rows.get(user.pk)
        decided_by = row.office_decided_by if row else None
        result.append(
            {
                "round_uuid": call_round.uuid,
                "round_name": call_round.name,
                "round_cutoff_time": call_round.cutoff_time,
                "round_lifecycle_state": call_round.lifecycle_state,
                "call_uuid": call.uuid,
                "call_name": call.name,
                "user_uuid": user.uuid,
                "user_full_name": user.full_name or user.username,
                "panels": refs.get(user.pk, []),
                "expert_answer": (row.expert_answer or None) if row else None,
                "expert_note": row.expert_note if row else "",
                "expert_answered_at": row.expert_answered_at if row else None,
                "office_decision": (row.office_decision or None) if row else None,
                "office_note": row.office_note if row else "",
                "office_decided_at": row.office_decided_at if row else None,
                "office_decided_by_full_name": (
                    decided_by.full_name if decided_by else None
                ),
                "is_available": bool(row and row.is_available),
            }
        )
    return result


def round_experts(call_round, panel=None):
    """The panel members of ``call_round`` -- of ``panel`` alone when given:
    its chair and members -- whose availability the call's managers keep."""
    if panel is None:
        users = panels.call_panel_members(call_round.call, call_round)
    else:
        ids = set(panels.members_of(panel, call_round).values_list("id", flat=True))
        chair = panels.chair_of_panel(panel, call_round)
        if chair is not None:
            ids.add(chair.pk)
        users = User.objects.filter(id__in=ids)
    return users.order_by("first_name", "last_name", "username", "id")


def for_user(user) -> list[dict]:
    """``user``'s availability for each round they may answer for, the
    soonest cut-off first."""
    result = []
    rounds = (
        answerable_rounds(user)
        .select_related("call")
        .order_by(F("cutoff_time").asc(nulls_last=True), "start_time", "id")
    )
    for call_round in rounds:
        result.extend(describe(call_round, [user]))
    return result
