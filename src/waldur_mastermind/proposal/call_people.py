"""Everyone holding a position on one call, and which.

A call's people are kept in several places, and most of them are not role
grants a user list could find:

- call roles (call manager, reviewer, panel member, custom ones) are
  ``UserRole`` grants on the call, or on one of its rounds when its team is
  named per round;
- the panel chair and vice-chair are named on the call or on a round, and a
  domain panel (``CallPanel``) names its members and its chair -- for every
  round, or round by round when the call's team is per round;
- evaluator roles, such as a lead rapporteur, are held per proposal
  (``ProposalRoleAssignment``), as ``proposal_roles`` counts them held;
- a pre-assigned expert has an expert contract, and may hold no role until it
  is signed.

The accepted reviewer pool is kept in step with the reviewer role
(``reviewer_membership``), so its reviewers are listed by their role.

``people`` reads each place once, whatever the number of rows, and returns
one row per person and position.
"""

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q

from waldur_core.core.models import User
from waldur_core.permissions.models import UserRole
from waldur_mastermind.proposal import models, proposal_roles


class PersonKind:
    CALL_ROLE = "call_role"
    PANEL_CHAIR = "panel_chair"
    PANEL_VICE_CHAIR = "panel_vice_chair"
    PANEL_MEMBER = "panel_member"
    EVALUATOR_ROLE = "evaluator_role"
    EXPERT_CONTRACT = "expert_contract"

    ALL = (
        CALL_ROLE,
        PANEL_CHAIR,
        PANEL_VICE_CHAIR,
        PANEL_MEMBER,
        EVALUATOR_ROLE,
        EXPERT_CONTRACT,
    )


class PositionScope:
    CALL = "call"
    ROUND = "round"
    PANEL = "panel"
    PROPOSAL = "proposal"

    ALL = (CALL, ROUND, PANEL, PROPOSAL)


def _row(user, kind, scope_type, scope, **extra):
    return {
        "user": user,
        "kind": kind,
        "scope_type": scope_type,
        "scope_uuid": scope.uuid,
        "scope_name": scope.name,
        "scope_slug": getattr(scope, "slug", None),
        "position_name": None,
        "position_uuid": None,
        "is_lead": False,
        "contract_signed_on": None,
        "since": None,
        "expiration_time": None,
        **extra,
    }


def _role_grants(call, rounds):
    call_ct = ContentType.objects.get_for_model(models.Call)
    round_ct = ContentType.objects.get_for_model(models.Round)
    grants = UserRole.objects.filter(
        Q(content_type=call_ct, object_id=call.pk)
        | Q(content_type=round_ct, object_id__in=list(rounds))
    ).filter(is_active=True)
    for grant in grants.select_related("user", "role", "content_type"):
        if grant.content_type == call_ct:
            scope_type, scope = PositionScope.CALL, call
        else:
            scope_type, scope = PositionScope.ROUND, rounds[grant.object_id]
        yield _row(
            grant.user,
            PersonKind.CALL_ROLE,
            scope_type,
            scope,
            position_name=grant.role.name,
            position_uuid=grant.role.uuid,
            since=grant.created,
            expiration_time=grant.expiration_time,
        )


def _call_and_round_chairs(call, rounds, kinds):
    seats = []
    for scope_type, scope in [(PositionScope.CALL, call)] + [
        (PositionScope.ROUND, call_round) for call_round in rounds.values()
    ]:
        for kind, field in (
            (PersonKind.PANEL_CHAIR, "panel_chair_id"),
            (PersonKind.PANEL_VICE_CHAIR, "panel_vice_chair_id"),
        ):
            user_id = getattr(scope, field)
            if kind in kinds and user_id:
                seats.append((user_id, kind, scope_type, scope))
    if not seats:
        return
    users = User.objects.in_bulk({user_id for user_id, *_ in seats})
    for user_id, kind, scope_type, scope in seats:
        if user_id in users:
            yield _row(users[user_id], kind, scope_type, scope)


def _panels(call, panel, kinds):
    panels = models.CallPanel.objects.filter(call=call).select_related("chair")
    if panel is not None:
        panels = panels.filter(pk=panel.pk)
    if PersonKind.PANEL_MEMBER in kinds:
        panels = panels.prefetch_related("members")
    if PersonKind.PANEL_CHAIR in kinds:
        panels = panels.prefetch_related("round_chairs__chair", "round_chairs__round")
    for call_panel in panels:
        if PersonKind.PANEL_CHAIR in kinds and call_panel.chair:
            yield _row(
                call_panel.chair,
                PersonKind.PANEL_CHAIR,
                PositionScope.PANEL,
                call_panel,
            )
        if PersonKind.PANEL_CHAIR in kinds:
            # A call whose team is per round names the chair round by
            # round: the round is the position's name.
            for seat in call_panel.round_chairs.all():
                yield _row(
                    seat.chair,
                    PersonKind.PANEL_CHAIR,
                    PositionScope.PANEL,
                    call_panel,
                    position_name=seat.round.name,
                    position_uuid=seat.round.uuid,
                    since=seat.created,
                )
        if PersonKind.PANEL_MEMBER in kinds:
            for member in call_panel.members.all():
                yield _row(
                    member, PersonKind.PANEL_MEMBER, PositionScope.PANEL, call_panel
                )


def _evaluator_roles(call, panel, evaluator_role):
    assignments = proposal_roles.held_on_call(call).select_related(
        "user", "role", "proposal"
    )
    if panel is not None:
        assignments = assignments.filter(proposal__panel=panel)
    if evaluator_role is not None:
        assignments = assignments.filter(role=evaluator_role)
    for assignment in assignments:
        yield _row(
            assignment.user,
            PersonKind.EVALUATOR_ROLE,
            PositionScope.PROPOSAL,
            assignment.proposal,
            position_name=assignment.role.name,
            position_uuid=assignment.role.uuid,
            is_lead=assignment.is_lead,
            since=assignment.created,
        )


def _expert_contracts(call):
    contracts = models.ExpertContract.objects.filter(call=call).select_related(
        "user", "round"
    )
    for contract in contracts:
        if contract.round:
            scope_type, scope = PositionScope.ROUND, contract.round
        else:
            scope_type, scope = PositionScope.CALL, call
        yield _row(
            contract.user,
            PersonKind.EXPERT_CONTRACT,
            scope_type,
            scope,
            contract_signed_on=contract.signed_on,
            since=contract.created,
        )


def _matches(user, user_uuid, search_string):
    if user_uuid is not None and user.uuid.hex != user_uuid.hex:
        return False
    if search_string:
        needle = search_string.lower()
        return any(
            needle in (value or "").lower()
            for value in (user.first_name, user.last_name, user.email, user.username)
        )
    return True


def _sort_key(row):
    user = row["user"]
    return (
        PersonKind.ALL.index(row["kind"]),
        PositionScope.ALL.index(row["scope_type"]),
        row["scope_name"] or "",
        row["position_name"] or "",
        (user.full_name or user.username).lower(),
        user.pk,
    )


def people(
    call,
    kinds=None,
    panel=None,
    evaluator_role=None,
    user_uuid=None,
    search_string="",
):
    """The rows of ``call``'s people, in order: by kind, then scope, then
    name. ``panel`` keeps the panel's own seats and the evaluator roles on the
    proposals routed to it; ``evaluator_role`` keeps that role's holders
    only. Those who read the list run the call, and see all of it."""
    kinds = set(kinds or PersonKind.ALL)
    if evaluator_role is not None:
        kinds &= {PersonKind.EVALUATOR_ROLE}
    if panel is not None:
        kinds &= {
            PersonKind.PANEL_CHAIR,
            PersonKind.PANEL_MEMBER,
            PersonKind.EVALUATOR_ROLE,
        }

    sources = []
    needs_rounds = kinds & {
        PersonKind.CALL_ROLE,
        PersonKind.PANEL_CHAIR,
        PersonKind.PANEL_VICE_CHAIR,
    }
    rounds = (
        models.Round.objects.filter(call=call) if needs_rounds and panel is None else []
    )
    rounds = {call_round.pk: call_round for call_round in rounds}
    if panel is None:
        if PersonKind.CALL_ROLE in kinds:
            sources.append(_role_grants(call, rounds))
        sources.append(_call_and_round_chairs(call, rounds, kinds))
        if PersonKind.EXPERT_CONTRACT in kinds:
            sources.append(_expert_contracts(call))
    if kinds & {PersonKind.PANEL_CHAIR, PersonKind.PANEL_MEMBER}:
        sources.append(_panels(call, panel, kinds))
    if PersonKind.EVALUATOR_ROLE in kinds:
        sources.append(_evaluator_roles(call, panel, evaluator_role))

    rows = [
        row
        for source in sources
        for row in source
        if _matches(row["user"], user_uuid, search_string)
    ]
    return sorted(rows, key=_sort_key)
