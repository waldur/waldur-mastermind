"""Experts assigned ahead of their contract, and what their contract opens.

On a call that ``requires_expert_contract`` a call manager may name an
expert -- a panel member or a reviewer of the call or of a round, a panel
chair or vice-chair, the holder of an evaluator role on a proposal -- before
the expert's contract is signed. The role or assignment is kept, waiting for
the contract: it gives no access, counts for no step and is told of nothing
(``expert_contracts.in_force_q``). The contract is signed once both parties'
signatures are recorded (``ExpertContract.signed_on``); that activates every
assignment of its expert it covers -- its round, or every round of the call
-- which is logged on the call's feed, naming who recorded it, and told to
the expert (``activate``). Each expert's contract opens their assignments
alone.

``experts`` lists, for the call's managers, every expert with an assignment
on the call and where their contract stands, per round.
"""

import dataclasses
from typing import Any

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import UserRole
from waldur_mastermind.proposal import expert_contracts, models, proposal_roles
from waldur_mastermind.proposal.enums import (
    ContractStates,
    PickApprovalStates,
    RoundLifecycleStates,
)


class AssignmentKinds:
    PANEL_MEMBER = "panel_member"
    REVIEWER = "reviewer"
    PANEL_CHAIR = "panel_chair"
    PANEL_VICE_CHAIR = "panel_vice_chair"
    EVALUATOR = "evaluator"

    CHOICES = (
        (PANEL_MEMBER, "Panel member"),
        (REVIEWER, "Reviewer"),
        (PANEL_CHAIR, "Panel chair"),
        (PANEL_VICE_CHAIR, "Panel vice-chair"),
        (EVALUATOR, "Evaluator role on a proposal"),
    )


_PERMISSION_KINDS = {
    PermissionEnum.EVALUATE_PROPOSALS: AssignmentKinds.PANEL_MEMBER,
    PermissionEnum.REVIEW_PROPOSALS: AssignmentKinds.REVIEWER,
}
_KIND_LABELS = dict(AssignmentKinds.CHOICES)


@dataclasses.dataclass
class Assignment:
    """One thing an expert was named for on a round."""

    kind: str
    name: str
    proposal_uuid: str | None = None
    proposal_name: str | None = None

    def describe(self) -> str:
        if self.proposal_name is not None:
            return f"{self.name} on proposal {self.proposal_name}"
        return self.name


def _content_types():
    return (
        ContentType.objects.get_for_model(models.Call),
        ContentType.objects.get_for_model(models.Round),
    )


def _rounds_of(call):
    return list(models.Round.objects.filter(call=call).order_by("start_time", "pk"))


def collect(call, user_ids=None) -> dict[tuple[int, int | None], list[Assignment]]:
    """``{(user id, round id): assignments}`` of ``call``'s experts: their
    panel member's and reviewer's roles, their panel chair seats and their
    evaluator roles on its proposals, per round they are for -- a role or a
    seat on the call is for each of its rounds, or for ``None`` on a call
    with no round yet. Revoked evaluator roles and picks waiting for a call
    manager's approval are left out. ``user_ids`` narrows it to those
    experts."""
    call_ct, round_ct = _content_types()
    rounds = _rounds_of(call)
    round_ids = [r.pk for r in rounds]
    call_round_ids = round_ids or [None]
    found: dict[tuple[int, int | None], list[Assignment]] = {}

    def add(user_id, round_ids_for, assignment):
        if user_id is None or (user_ids is not None and user_id not in user_ids):
            return
        for round_id in round_ids_for:
            found.setdefault((user_id, round_id), []).append(assignment)

    grants = (
        UserRole.objects.filter(is_active=True, user__is_active=True)
        .filter(
            Q(content_type=call_ct, object_id=call.pk)
            | Q(content_type=round_ct, object_id__in=round_ids)
        )
        .filter(role__permissions__permission__in=list(_PERMISSION_KINDS))
        .values_list(
            "user_id", "content_type_id", "object_id", "role__permissions__permission"
        )
        .distinct()
    )
    for user_id, content_type_id, object_id, permission in grants:
        kind = _PERMISSION_KINDS[permission]
        where = call_round_ids if content_type_id == call_ct.pk else [object_id]
        add(user_id, where, Assignment(kind, _KIND_LABELS[kind]))

    seats = (
        ("panel_chair_id", AssignmentKinds.PANEL_CHAIR),
        ("panel_vice_chair_id", AssignmentKinds.PANEL_VICE_CHAIR),
    )
    for field, kind in seats:
        add(getattr(call, field), call_round_ids, Assignment(kind, _KIND_LABELS[kind]))
        for call_round in rounds:
            add(
                getattr(call_round, field),
                [call_round.pk],
                Assignment(kind, _KIND_LABELS[kind]),
            )

    assignments = (
        proposal_roles.all_assignments()
        .filter(proposal__round__call=call, revoked_at__isnull=True)
        .exclude(approval_state=PickApprovalStates.PROPOSED)
        .select_related("role", "proposal")
        .order_by("proposal__name", "pk")
    )
    for assignment in assignments:
        add(
            assignment.user_id,
            [assignment.proposal.round_id],
            Assignment(
                AssignmentKinds.EVALUATOR,
                assignment.role.name,
                assignment.proposal.uuid.hex,
                assignment.proposal.name,
            ),
        )
    return found


def _covering(contracts, round_id):
    """The contract of ``contracts`` (one expert's) covering ``round_id``:
    a signed one first, as that is what puts the round in effect -- the
    round's own, else the call's -- and else the round's own, else the
    call's, to be signed."""
    own = [c for c in contracts if c.round_id == round_id and round_id is not None]
    whole = [c for c in contracts if c.round_id is None]
    for contract in [*own, *whole]:
        if contract.is_signed:
            return contract
    if own:
        return own[0]
    return whole[0] if whole else None


def _state(call, contract) -> str:
    if not expert_contracts.required(call):
        return ContractStates.NOT_REQUIRED
    if contract is None:
        return ContractStates.NONE
    return ContractStates.SIGNED if contract.is_signed else ContractStates.SENT


def _signed_covering(contracts, round_id):
    """Whether a signed contract of ``contracts`` covers ``round_id``."""
    return any(
        c.is_signed and (c.round_id is None or c.round_id == round_id)
        for c in contracts
    )


def experts(call, call_round=None) -> list[dict]:
    """A row per expert and round of ``call`` -- of ``call_round`` only,
    when given -- with what they were named for there and the contract that
    covers it. An expert with a contract and no assignment is listed too.
    An assignment is ``pending`` while the call requires a contract and
    none signed covers the round."""
    found = collect(call)
    contracts = list(
        models.ExpertContract.objects.filter(call=call).select_related("round")
    )
    by_user: dict[int, list] = {}
    for contract in contracts:
        by_user.setdefault(contract.user_id, []).append(contract)
        # An expert with a contract and nothing assigned yet is listed too.
        if contract.round_id is not None:
            found.setdefault((contract.user_id, contract.round_id), [])
        elif not any(user_id == contract.user_id for user_id, _ in found):
            for round_id in [r.pk for r in _rounds_of(call)] or [None]:
                found.setdefault((contract.user_id, round_id), [])
    if call_round is not None:
        found = {key: value for key, value in found.items() if key[1] == call_round.pk}
    users = User.objects.in_bulk({user_id for user_id, _ in found})
    rounds = {r.pk: r for r in _rounds_of(call)}
    required = expert_contracts.required(call)
    rows: list[dict[str, Any]] = []
    for (user_id, round_id), assignments in found.items():
        user = users.get(user_id)
        if user is None:
            continue
        own = by_user.get(user_id, [])
        contract = _covering(own, round_id)
        signed = _signed_covering(own, round_id)
        rows.append(
            {
                "user": user,
                "round": rounds.get(round_id),
                "assignments": assignments,
                "contract": contract,
                "contract_state": (
                    ContractStates.SIGNED
                    if required and signed
                    else _state(call, contract)
                ),
                "pending": bool(assignments) and required and not signed,
            }
        )

    round_order = {round_id: index for index, round_id in enumerate(rounds)}
    rows.sort(
        key=lambda row: (
            (row["user"].full_name or row["user"].username).lower(),
            row["user"].pk,
            round_order.get(row["round"].pk if row["round"] else None, -1),
        )
    )
    return rows


def newly_covered_round_ids(contract) -> list[int | None]:
    """The rounds ``contract``, just signed, opens to its expert: those it
    covers that no other signed contract of theirs covered already."""
    others = list(
        models.ExpertContract.objects.filter(
            call_id=contract.call_id,
            user_id=contract.user_id,
            signed_on__isnull=False,
        ).exclude(pk=contract.pk)
    )
    if contract.round_id is not None:
        candidates = [contract.round_id]
    else:
        candidates = [r.pk for r in _rounds_of(contract.call)] or [None]
    return [
        round_id for round_id in candidates if not _signed_covering(others, round_id)
    ]


def activated_by(contract) -> list[tuple[int | None, Assignment]]:
    """What ``contract``, just signed, activates: its expert's assignments
    on the rounds it newly covers (``newly_covered_round_ids``) and not yet
    closed, where there is nothing left to do."""
    closed = set(
        models.Round.objects.filter(
            call_id=contract.call_id, lifecycle_state=RoundLifecycleStates.CLOSED
        ).values_list("pk", flat=True)
    )
    rounds = [r for r in newly_covered_round_ids(contract) if r not in closed]
    if not rounds:
        return []
    found = collect(contract.call, user_ids={contract.user_id})
    return [
        (round_id, assignment)
        for round_id in rounds
        for assignment in found.get((contract.user_id, round_id), [])
    ]


def _distinct(assignments):
    seen, result = set(), []
    for assignment in assignments:
        key = (assignment.kind, assignment.name, assignment.proposal_uuid)
        if key not in seen:
            seen.add(key)
            result.append(assignment)
    return result


def activate(contract, recorded_by=None) -> list[Assignment]:
    """Log and tell what ``contract`` activated, once both its signatures
    are recorded on a call requiring one; the assignments activated.

    The access itself needs nothing done: the roles were waiting for the
    contract and are in effect now that a signed one covers their round.
    """
    if not contract.is_signed or not expert_contracts.required(contract.call):
        return []
    activated = _distinct(a for _, a in activated_by(contract))
    if not activated:
        return []
    user = contract.user
    call = contract.call
    where = f"round {contract.round.name}" if contract.round_id else "every round"
    recorder = (
        (recorded_by.full_name or recorded_by.username) if recorded_by else "the system"
    )
    event_logger.emit(
        "Expert contract of %(expert)s for %(where)s of call %(call)s is signed "
        "by both parties, recorded by %(recorder)s: %(count)s assignment(s) "
        "activated."
        % {
            "expert": event_logger.literal(user.full_name or user.username),
            "where": event_logger.literal(where),
            "call": event_logger.literal(call.name),
            "recorder": event_logger.literal(recorder),
            "count": event_logger.literal(len(activated)),
        },
        event_type=EventType.EXPERT_ASSIGNMENTS_ACTIVATED,
        event_context={
            "call": call,
            "affected_user_uuid": user.uuid.hex,
            "recorded_by_uuid": recorded_by.uuid.hex if recorded_by else None,
            "assignments": [a.describe() for a in activated],
        },
        scopes=[call, call.manager.customer],
    )
    return activated
