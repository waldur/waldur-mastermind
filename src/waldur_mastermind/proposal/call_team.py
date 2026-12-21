"""Who is on a call's team as a panel member or a reviewer.

A call's panel members and reviewers hold their role on the call, for every
round of it, or on one round, when the call's team is per round
(``Call.team_scope``). As with an organisation owner and a project admin, the
two grants carry the same permission and are checked together: a role counts
for a round when it carries the permission on the round or on its call.
Nothing here asks which way the call is set up.

The permission says what a role is for, not its name: a custom call role
carrying ``PROPOSAL.EVALUATE`` sits on the panel. A site-wide grant puts nobody
on a call's team, and neither does being staff: team members are counted,
assigned and told, call by call.

Call managers are not here: they run the whole call, whichever way its team
is set up.

On a call that ``requires_expert_contract`` a panel member's role opens the
round's proposals -- what they read as the panel, their chair seats, the
steps they work on as the panel -- only while a signed expert contract
covers the round (``expert_contracts.in_force_q``). Who holds the role, for
its managers' lists, does not change with it; a round counts as staffed by
its panel only through members it is in effect for (``staffed_round_ids``),
so one whose panel all lack a contract is shown to its managers as not
staffed.

Where a call's team is set up decides only where the roles may be granted
(``guard_team_scope``): ``CALL.PANEL_MEMBER`` and ``CALL.REVIEWER`` on a call
named for every round, ``ROUND.PANEL_MEMBER`` and ``ROUND.REVIEWER`` on each
round of a call named per round. It is changed only before any round has
begun evaluation, and changing it moves the grants (``set_team_scope``).
"""

from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions, serializers

from waldur_core.core.models import User
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.utils import (
    RoleChange,
    add_user,
    get_users,
    has_user,
    validate_role_change,
    validate_role_grant,
)
from waldur_core.users import log as invitation_log
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import GroupInvitation, Invitation
from waldur_mastermind.proposal import expert_contracts, models
from waldur_mastermind.proposal.enums import (
    PanelReads,
    ReviewerPoolInvitationStatuses,
    RoundLifecycleStates,
    TeamScopes,
)

# The call role a step, an evaluator role or a filter names, as the
# permission its holders carry.
TEAM_PERMISSIONS = {
    RoleEnum.CALL_PANEL_MEMBER: PermissionEnum.EVALUATE_PROPOSALS,
    RoleEnum.CALL_REVIEWER: PermissionEnum.REVIEW_PROPOSALS,
}


# The role holding a call role's permission on one round.
ROUND_ROLES = {
    RoleEnum.CALL_PANEL_MEMBER: RoleEnum.ROUND_PANEL_MEMBER,
    RoleEnum.CALL_REVIEWER: RoleEnum.ROUND_REVIEWER,
}

TEAM_SCOPE_LOCKED_MESSAGE = _(
    "Cannot change where the call's team is named once a round of it has "
    "begun evaluation."
)
TEAM_SCOPE_NO_ROUND_MESSAGE = _(
    "The call has no round to name its team on yet: add a round first."
)
ROUND_GRANT_REFUSED_MESSAGE = _(
    "The call names one team for every round: add its panel members and "
    "reviewers on the call."
)
CALL_GRANT_REFUSED_MESSAGE = _(
    "The call names a team per round: add its panel members and reviewers on "
    "each round."
)
MOVED_REASON = "The call's team moved to where the call now names it."
POOL_MOVED_REASON = (
    "The call's reviewer pool moved to where the call now names its team: "
    "invite the reviewer there."
)

# Copied with an accepted pool entry when the pool moves.
_POOL_ENTRY_FIELDS = (
    "reviewer_id",
    "invited_email",
    "invited_user_id",
    "invited_by_id",
    "max_assignments",
    "expertise_match_score",
    "response_date",
)


def is_team_role(role_name) -> bool:
    return role_name in TEAM_PERMISSIONS


def team_permissions_of(role) -> set[str]:
    """The team permissions ``role`` carries."""
    return set(
        role.permissions.filter(
            permission__in=list(TEAM_PERMISSIONS.values())
        ).values_list("permission", flat=True)
    )


def call_role_of(permission):
    """The call role a team permission stands for."""
    return next(name for name, held in TEAM_PERMISSIONS.items() if held == permission)


def is_per_round(call) -> bool:
    return call.team_scope == TeamScopes.ROUND


def _content_types():
    return (
        ContentType.objects.get_for_model(models.Call),
        ContentType.objects.get_for_model(models.Round),
    )


def _grants(role_name):
    """Active grants of the permission behind ``role_name``."""
    return UserRole.objects.filter(
        is_active=True,
        role__permissions__permission=TEAM_PERMISSIONS[role_name],
    )


def _on_round_q(round_id, call_id):
    call_ct, round_ct = _content_types()
    return Q(content_type=call_ct, object_id=call_id) | Q(
        content_type=round_ct, object_id=round_id
    )


def _on_call_q(call_id):
    """On the call, or on any of its rounds."""
    call_ct, round_ct = _content_types()
    return Q(content_type=call_ct, object_id=call_id) | Q(
        content_type=round_ct,
        object_id__in=models.Round.objects.filter(call_id=call_id).values("pk"),
    )


def holds(user, round, role_name) -> bool:
    """Whether ``user`` holds ``role_name`` for ``round``: on it or on its
    call."""
    if user is None or user.is_anonymous:
        return False
    return (
        _grants(role_name)
        .filter(user=user)
        .filter(_on_round_q(round.pk, round.call_id))
        .exists()
    )


def holds_on_call(user, call, role_name) -> bool:
    """Whether ``user`` holds ``role_name`` on ``call`` or on any of its
    rounds."""
    if user is None or user.is_anonymous:
        return False
    return _grants(role_name).filter(user=user).filter(_on_call_q(call.pk)).exists()


def grants_for(user, round):
    """``user``'s active grants of any role on ``round`` or on its call."""
    return UserRole.objects.filter(is_active=True, user=user).filter(
        _on_round_q(round.pk, round.call_id)
    )


def without_team_roles(grants):
    """``grants`` but those of a role carrying a team permission: what is
    left is held call-wide, a call manager's say."""
    return grants.exclude(
        role__permissions__permission__in=list(TEAM_PERMISSIONS.values())
    )


def holders_on(scope, role_name):
    """The users granted ``role_name`` on ``scope`` itself, a call or a
    round."""
    return User.objects.filter(
        id__in=_grants(role_name)
        .filter(
            content_type=ContentType.objects.get_for_model(scope),
            object_id=scope.pk,
        )
        .values("user_id")
    )


def holders(round, role_name):
    """The users holding ``role_name`` for ``round``."""
    return User.objects.filter(
        id__in=_grants(role_name)
        .filter(_on_round_q(round.pk, round.call_id))
        .values("user_id")
    )


def call_holders(call, role_name):
    """The users holding ``role_name`` on ``call`` or on any of its rounds."""
    return User.objects.filter(
        id__in=_grants(role_name).filter(_on_call_q(call.pk)).values("user_id")
    )


def role_holders(call, role_name, round=None):
    """The holders of the call role ``role_name``: for ``round`` when given,
    else on the call or any of its rounds. Any other call role, a call
    manager's say, is held on the call."""
    if not is_team_role(role_name):
        return get_users(call, role_name=role_name)
    if round is not None:
        return holders(round, role_name)
    return call_holders(call, role_name)


def holds_role(user, call, role_name, round=None) -> bool:
    """Whether ``user`` is among ``role_holders(call, role_name, round)``."""
    if user is None or user.is_anonymous:
        return False
    if not is_team_role(role_name):
        return get_users(call, role_name=role_name).filter(pk=user.pk).exists()
    if round is not None:
        return holds(user, round, role_name)
    return holds_on_call(user, call, role_name)


def round_ids(user, role_name):
    """Ids of the rounds ``user`` holds ``role_name`` for: those granted
    directly, and every round of a call granted."""
    call_ct, round_ct = _content_types()
    grants = _grants(role_name).filter(user=user)
    return (
        models.Round.objects.filter(
            Q(pk__in=grants.filter(content_type=round_ct).values("object_id"))
            | Q(call_id__in=grants.filter(content_type=call_ct).values("object_id"))
        )
        .order_by()
        .values("pk")
    )


def rounds_by_holder(call, role_name) -> dict[int, set[int]]:
    """``{user id: ids of the rounds of call they hold role_name for}``, for
    every active holder at once: a grant on the call covers each of its
    rounds, a grant on a round that round. Two queries however many
    holders."""
    call_ct, _round_ct = _content_types()
    call_round_ids = set(
        models.Round.objects.filter(call=call).values_list("pk", flat=True)
    )
    holders: dict[int, set[int]] = {}
    grants = (
        _grants(role_name)
        .filter(_on_call_q(call.pk), user__is_active=True)
        .values_list("user_id", "content_type_id", "object_id")
        .distinct()
    )
    for user_id, content_type_id, object_id in grants:
        rounds = holders.setdefault(user_id, set())
        if content_type_id == call_ct.pk:
            rounds |= call_round_ids
        else:
            rounds.add(object_id)
    return holders


def call_ids(user, role_name):
    """Ids of the calls ``user`` holds ``role_name`` on, or on a round of."""
    call_ct, round_ct = _content_types()
    grants = _grants(role_name).filter(user=user)
    return (
        models.Call.objects.filter(
            Q(pk__in=grants.filter(content_type=call_ct).values("object_id"))
            | Q(
                pk__in=models.Round.objects.filter(
                    pk__in=grants.filter(content_type=round_ct).values("object_id")
                ).values("call_id")
            )
        )
        .order_by()
        .values("pk")
    )


def contracted(users, call, round=None):
    """``users`` but, on a call requiring an expert contract, those whose
    role still waits for it: for ``round``, those a signed contract covers
    it for; without a round, those with any signed contract on the call.
    Who is told, counted or asked to act as a panel member or a reviewer."""
    if not expert_contracts.required(call):
        return users
    contracts = models.ExpertContract.objects.filter(call=call, signed_on__isnull=False)
    if round is not None:
        contracts = contracts.filter(Q(round__isnull=True) | Q(round=round))
    return users.filter(id__in=contracts.values("user_id"))


def fewest_holders(call, role_name):
    """``(round, count)``: the round of ``call`` not yet closed with the
    fewest holders of ``role_name`` for it, and how many it has; ``(None,
    count)`` of the call's holders when it has no such round. Holders of a
    team role waiting for their expert contract are not counted
    (``contracted``)."""
    if not is_team_role(role_name):
        return None, get_users(call, role_name=role_name).count()
    rounds = models.Round.objects.filter(call=call).exclude(
        lifecycle_state=RoundLifecycleStates.CLOSED
    )
    # A holder waiting for their expert contract is not counted yet.
    counts = [
        (round, contracted(holders(round, role_name), call, round).count())
        for round in rounds
    ]
    if not counts:
        return None, contracted(call_holders(call, role_name), call).count()
    return min(counts, key=lambda pair: pair[1])


def fewest_chairs(call):
    """``(round, count)``: the round of ``call`` not yet closed with the
    fewest panel chair seats named for it, and how many; ``(None, count)``
    of the call's seats when it has no such round."""
    rounds = models.Round.objects.filter(call=call).exclude(
        lifecycle_state=RoundLifecycleStates.CLOSED
    )
    counts = [(round, len(chair_ids(call, round))) for round in rounds]
    if not counts:
        return None, len(chair_ids(call))
    return min(counts, key=lambda pair: pair[1])


def staffed_round_ids(call_ids, role_name):
    """Ids of the rounds of ``call_ids`` somebody holds ``role_name`` for --
    a team role's in effect: under a signed expert contract covering the
    round, on a call requiring one (``expert_contracts``)."""
    call_ct, round_ct = _content_types()
    grants = _grants(role_name)
    rounds = models.Round.objects.filter(call_id__in=call_ids)
    if not is_team_role(role_name):
        return (
            rounds.filter(
                Q(pk__in=grants.filter(content_type=round_ct).values("object_id"))
                | Q(call_id__in=grants.filter(content_type=call_ct).values("object_id"))
            )
            .order_by()
            .values_list("pk", flat=True)
        )
    held = grants.filter(
        Q(content_type=round_ct, object_id=OuterRef("pk"))
        | Q(content_type=call_ct, object_id=OuterRef("call_id"))
    )
    signed = held.filter(
        expert_contracts.covering_exists(
            OuterRef("user_id"), OuterRef(OuterRef("call_id")), OuterRef(OuterRef("pk"))
        )
    )
    return (
        rounds.filter(
            (Q(call__requires_expert_contract=False) & Q(Exists(held)))
            | Q(Exists(signed))
        )
        .order_by()
        .values_list("pk", flat=True)
    )


def effective_round_ids(user, role_name):
    """``round_ids`` whose role opens their proposals to ``user``: on a call
    requiring an expert contract, only those a signed contract of theirs
    covers."""
    return (
        models.Round.objects.filter(pk__in=round_ids(user, role_name))
        .filter(expert_contracts.in_force_q(user))
        .order_by()
        .values("pk")
    )


def proposals_q(user, role_name, prefix=""):
    """Proposals of the rounds ``user`` holds ``role_name`` for, under a
    signed expert contract on a call requiring one (``effective_round_ids``),
    as a ``Q`` on a proposal path ``prefix`` (``"proposal__"``, say)."""
    return Q(**{f"{prefix}round__in": effective_round_ids(user, role_name)})


def _panel_seat_q(user, prefix=""):
    """Proposals of the rounds whose panel chair or vice-chair seat ``user``
    holds: the round's, or the call's on a call whose team is the call's."""
    return (
        Q(**{f"{prefix}round__panel_chair": user})
        | Q(**{f"{prefix}round__panel_vice_chair": user})
        | Q(**{f"{prefix}round__call__panel_chair": user})
        | Q(**{f"{prefix}round__call__panel_vice_chair": user})
    )


def _own_panel_ids(user):
    """Panels ``user`` sits on or chairs for every round. A round's chair
    is one of the panel's members (``panels.set_round_chair``): a seat for
    one round must not open the panel's proposals of another."""
    return (
        models.CallPanel.objects.filter(Q(members=user) | Q(chair=user))
        .order_by()
        .values("pk")
    )


def panel_proposals_q(user, prefix=""):
    """Proposals ``user`` reads as a panel member, as a ``Q`` on a proposal
    path ``prefix``: those of the rounds they hold the panel member role
    for, narrowed on a call that keeps its panels to their own proposals
    (``Call.panel_reads``) to those routed to a panel they sit on or chair,
    unless they hold a panel chair seat of the round. None of a round their
    expert contract does not cover, on a call requiring one. Drafts and
    conflicts of interest are the caller's to leave out."""
    return proposals_q(user, RoleEnum.CALL_PANEL_MEMBER, prefix) & (
        Q(**{f"{prefix}round__call__panel_reads": PanelReads.ALL})
        | Q(**{f"{prefix}panel__in": _own_panel_ids(user)})
        | _panel_seat_q(user, prefix)
    )


def reads_as_panel(user, proposal) -> bool:
    """Whether ``user`` reads ``proposal`` as a panel member: one proposal
    of ``panel_proposals_q``."""
    if user is None or user.is_anonymous:
        return False
    call_round = proposal.round
    if not holds(user, call_round, RoleEnum.CALL_PANEL_MEMBER):
        return False
    call = call_round.call
    if not expert_contracts.is_in_force(user, call, call_round):
        return False
    if call.panel_reads == PanelReads.ALL:
        return True
    if user.pk in chair_ids(call, call_round):
        return True
    panel = proposal.panel
    return panel is not None and (
        panel.chair_id == user.pk
        or panel.members.filter(pk=user.pk).exists()
        or panel.round_chairs.filter(round=call_round, chair=user).exists()
    )


def panel_readers(users, proposal):
    """``users`` but those who do not read ``proposal`` as the panel
    (``reads_as_panel``), for a queryset of its round's panel members."""
    call_round = proposal.round
    call = call_round.call
    if expert_contracts.required(call):
        users = users.filter(
            id__in=models.ExpertContract.objects.filter(
                expert_contracts.covering_q(call, call_round)
            ).values("user_id")
        )
    if call.panel_reads == PanelReads.ALL:
        return users
    ids = chair_ids(call, call_round)
    panel = proposal.panel
    if panel is not None:
        ids |= {panel.chair_id} - {None}
        ids |= set(
            panel.round_chairs.filter(round=call_round).values_list(
                "chair_id", flat=True
            )
        )
        ids |= set(panel.members.values_list("pk", flat=True))
    return users.filter(id__in=ids)


def panel_round_ids(user):
    """Ids of the rounds ``user`` reads as the panel as a whole (their
    ranking and meeting notes): those they hold the panel member role for,
    on a call whose panel members read every proposal, and those whose
    panel chair seat they hold -- under a signed expert contract on a call
    requiring one."""
    return (
        models.Round.objects.filter(
            id__in=effective_round_ids(user, RoleEnum.CALL_PANEL_MEMBER)
        )
        .filter(
            Q(call__panel_reads=PanelReads.ALL)
            | Q(panel_chair=user)
            | Q(panel_vice_chair=user)
            | Q(call__panel_chair=user)
            | Q(call__panel_vice_chair=user)
        )
        .order_by()
        .values("pk")
    )


def chair_ids(call, round=None) -> set[int]:
    """The ids the panel chair and vice-chair seats name: the call's, and
    ``round``'s when given. Whoever holds them is not checked here."""
    ids = {call.panel_chair_id, call.panel_vice_chair_id}
    if round is not None:
        ids |= {round.panel_chair_id, round.panel_vice_chair_id}
    return ids - {None}


# -- where the team is named ---------------------------------------------------


def guard_team_scope(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """A panel member's or a reviewer's role is granted where the call names
    its team: on the call, or on each of its rounds. Revoking is always
    possible."""
    if change == RoleChange.REVOKE:
        return
    if isinstance(scope, models.Round):
        call, wanted, message = (
            scope.call,
            TeamScopes.ROUND,
            ROUND_GRANT_REFUSED_MESSAGE,
        )
    elif isinstance(scope, models.Call):
        call, wanted, message = scope, TeamScopes.CALL, CALL_GRANT_REFUSED_MESSAGE
    else:
        return
    if call.team_scope != wanted and team_permissions_of(role):
        raise serializers.ValidationError(message)


def uncontracted(call, call_round=None):
    """The team grants of ``call`` -- of ``call_round`` only, when given --
    whose holder has no signed contract covering where they were granted:
    granted before the call required contracts, or whose contract was
    unsigned or removed since."""
    call_ct, round_ct = _content_types()
    if call_round is None:
        scope_q = _on_call_q(call.pk)
    else:
        scope_q = Q(content_type=call_ct, object_id=call.pk) | Q(
            content_type=round_ct, object_id=call_round.pk
        )
    rounds = {r.pk: r for r in call.round_set.all()}
    signed = {}
    missing = []
    for grant in _team_grants(scope_q).order_by("user__first_name", "pk"):
        where = (
            rounds.get(grant.object_id)
            if grant.content_type_id == round_ct.pk
            else None
        )
        key = where.pk if where else None
        if key not in signed:
            signed[key] = expert_contracts.signed_user_ids(call, where)
        if grant.user_id not in signed[key]:
            missing.append(grant)
    return missing


def _evaluating_rounds(call):
    return models.Round.objects.filter(call=call, lifecycle_state__isnull=False)


def _started_workflows(call):
    return models.ProposalWorkflowStepInstance.objects.filter(
        proposal__round__call=call
    )


def annotate_team_scope_locked(queryset):
    """``queryset`` with ``team_scope_locked_annotated`` on each call, so that
    a list of calls asks once rather than once per call."""
    return queryset.annotate(
        team_scope_locked_annotated=Exists(_evaluating_rounds(OuterRef("pk")))
        | Exists(_started_workflows(OuterRef("pk")))
    )


def team_scope_locked(call) -> bool:
    """Whether a round of ``call`` has begun evaluation: past its cut-off, or
    with a proposal whose workflow has started."""
    annotated = getattr(call, "team_scope_locked_annotated", None)
    if annotated is not None:
        return annotated
    return _evaluating_rounds(call).exists() or _started_workflows(call).exists()


def team_scope_refusal(call, team_scope):
    """Why ``call``'s team cannot be named at ``team_scope`` now, or None."""
    if team_scope_locked(call):
        return TEAM_SCOPE_LOCKED_MESSAGE
    # With no round to move to, the call's team and pool would be dropped.
    if team_scope == TeamScopes.ROUND and not call.round_set.exists():
        return TEAM_SCOPE_NO_ROUND_MESSAGE
    return None


def _team_grants(scope_q):
    return (
        UserRole.objects.filter(is_active=True)
        .filter(scope_q)
        .filter(role__permissions__permission__in=list(TEAM_PERMISSIONS.values()))
        .select_related("role", "user")
        .distinct()
    )


def _system_role(name, model):
    return Role.objects.get_system_role(
        name, content_type=ContentType.objects.get_for_model(model)
    )


def _held_ids(scope_q) -> set[int]:
    return set(
        UserRole.objects.filter(is_active=True)
        .filter(scope_q)
        .values_list("pk", flat=True)
    )


def _carried_terms(grants):
    """``{(user, call role name): (expiry, reason)}`` of the team roles
    ``grants`` give. The expiry is the latest of a user's, None when any of
    them is permanent; the reason joins the different reasons they were
    granted for (an expert's contracts, say), so the move keeps them."""
    terms = {}
    for grant in grants:
        for permission in team_permissions_of(grant.role):
            key = (grant.user, call_role_of(permission))
            held, reasons = terms.get(key, (grant.expiration_time, []))
            expiry = (
                None
                if held is None or grant.expiration_time is None
                else max(held, grant.expiration_time)
            )
            if grant.grant_reason and grant.grant_reason not in reasons:
                reasons = [*reasons, grant.grant_reason]
            terms[key] = (expiry, reasons)
    return {
        key: (expiry, "; ".join(reasons)) for key, (expiry, reasons) in terms.items()
    }


def _grant(
    scope, user, role, acting_user, expiration_time, held_before, grant_reason=""
):
    """Grant ``role`` on ``scope`` until ``expiration_time``, for
    ``grant_reason``. A grant the move has made there already -- the
    reviewer pool's, on accepting the moved entry, which is permanent --
    takes the expiry too, and the reason when it has none; one held before
    the move (``held_before``) is left as it is."""
    held = UserRole.objects.filter(
        is_active=True,
        user=user,
        role=role,
        content_type=ContentType.objects.get_for_model(scope),
        object_id=scope.pk,
    )
    if not held.exists():
        add_user(
            scope,
            user,
            role,
            created_by=acting_user,
            expiration_time=expiration_time,
            reason=MOVED_REASON,
            grant_reason=grant_reason,
        )
        return
    for grant in held.exclude(pk__in=held_before):
        if grant_reason and not grant.grant_reason:
            grant.grant_reason = grant_reason
            grant.save(update_fields=["grant_reason"])
        if grant.expiration_time != expiration_time:
            grant.set_expiration_time(
                expiration_time, current_user=acting_user, reason=MOVED_REASON
            )


def _move_pool(call, sources, targets):
    """Give each of ``targets`` (rounds, or None for the call) an accepted
    entry for each reviewer accepted in ``sources``' entries, and close those
    entries: the accepted declined, the unanswered expired, both kept as
    history. Saving an accepted entry grants its reviewer the role there
    (``reviewer_membership.grant_role_on_acceptance``)."""
    Statuses = ReviewerPoolInvitationStatuses
    seen = set()
    for entry in sources.order_by("round__start_time", "pk"):
        if entry.invitation_status == Statuses.ACCEPTED:
            key = entry.reviewer_id or (entry.invited_email or "").lower()
            if key not in seen:
                seen.add(key)
                for target in targets:
                    pool = models.CallReviewerPool.objects.filter(
                        call=call, round=target
                    )
                    taken = (
                        pool.filter(reviewer_id=entry.reviewer_id)
                        if entry.reviewer_id
                        else pool.filter(invited_email__iexact=entry.invited_email)
                    )
                    if not taken.exists():
                        models.CallReviewerPool.objects.create(
                            call=call,
                            round=target,
                            invitation_status=Statuses.ACCEPTED,
                            **{
                                field: getattr(entry, field)
                                for field in _POOL_ENTRY_FIELDS
                            },
                        )
            entry.invitation_status = Statuses.DECLINED
        elif entry.invitation_status == Statuses.PENDING:
            entry.invitation_status = Statuses.EXPIRED
        else:
            continue
        entry.decline_reason = POOL_MOVED_REASON
        entry.save(update_fields=["invitation_status", "decline_reason", "modified"])


def _cancel_team_invitations(call, acting_user):
    """Cancel the open invitations to a panel member's or a reviewer's role
    on ``call``: once its team is per round, accepting one would be refused
    (``guard_team_scope``)."""
    of_team = Q(
        content_type=ContentType.objects.get_for_model(models.Call),
        object_id=call.pk,
        role__permissions__permission__in=list(TEAM_PERMISSIONS.values()),
    )
    for invitation in Invitation.objects.filter(
        of_team, state__in=[InvitationState.PENDING, InvitationState.REQUESTED]
    ).distinct():
        invitation.cancel()
        invitation_log.log_invitation_canceled(invitation, acting_user)
    for invitation in GroupInvitation.objects.filter(
        of_team, is_active=True
    ).distinct():
        invitation.cancel()


@transaction.atomic
def _check_move(moves, acting_user, held_before):
    """Refuse the move unless every grant it would make, ``(scope, user,
    role, expiry, reason)``, could be made through the API: moving a team must not
    give anyone a role they could not be given -- a suspended reviewer, say;
    an expert without a contract for a cut-off is given the role, which
    waits for the contract (``expert_activation``). Nobody is dropped instead:
    the move is refused with who and why, and nothing changes. A grant
    already held there, or one expired, is not checked."""
    now = timezone.now()
    refusals = []
    for scope, user, role, expiry, _reason in moves:
        if expiry is not None and expiry <= now:
            continue
        if UserRole.objects.filter(
            pk__in=held_before, user=user, role=role, object_id=scope.pk
        ).exists():
            continue
        refusal = _grant_refusal(scope, user, role, acting_user)
        if refusal:
            refusals.append(
                _("%(user)s cannot be given %(role)s on %(scope)s: %(reason)s")
                % {
                    "user": user.full_name or user.username,
                    "role": role.description or role.name,
                    "scope": scope.name,
                    "reason": refusal,
                }
            )
    if refusals:
        raise serializers.ValidationError({"team_scope": refusals})


def set_team_scope(call, team_scope, acting_user=None, rounds=None):
    """Name ``call``'s team on the call or on each of its rounds, moving the
    grants, the panel chair seats and the domain panels' chairs there.

    To per round, the call's team moves only to ``rounds`` (rounds of the
    call), and to none when none is given: being on a call's team must not
    open a round's proposals to someone the round was never given to -- a
    panel member not contracted for that cut-off, say. The call's grants
    are revoked and its pool entries closed either way. Back to the call,
    the call gets everyone any of its rounds had, and the seats of its
    first round that named them.

    The switch is refused, changing nothing, while any of those grants
    could not be made through the API (``_check_move``). Switching to per
    round with no round named grants nothing, so it is always possible."""
    call = models.Call.objects.select_for_update().get(pk=call.pk)
    if call.team_scope == team_scope:
        return call
    refusal = team_scope_refusal(call, team_scope)
    if refusal:
        raise serializers.ValidationError({"team_scope": refusal})
    call_ct, round_ct = _content_types()
    all_rounds = list(call.round_set.order_by("start_time", "id"))
    chosen = {r.pk for r in rounds or []}
    targets = [r for r in all_rounds if r.pk in chosen]
    call.team_scope = team_scope
    call.save(update_fields=["team_scope"])
    pool = models.CallReviewerPool.objects.filter(call=call)
    if team_scope == TeamScopes.ROUND:
        _cancel_team_invitations(call, acting_user)
        held_before = _held_ids(
            Q(content_type=round_ct, object_id__in=[r.pk for r in targets])
        )
        grants = list(_team_grants(Q(content_type=call_ct, object_id=call.pk)))
        carried = [
            (
                call_round,
                user,
                _system_role(ROUND_ROLES[call_role], models.Round),
                expiry,
                reason,
            )
            for (user, call_role), (expiry, reason) in _carried_terms(grants).items()
            for call_round in targets
        ]
        _check_move(carried, acting_user, held_before)
        _move_pool(call, pool.filter(round__isnull=True), targets)
        seats = {
            "panel_chair": call.panel_chair,
            "panel_vice_chair": call.panel_vice_chair,
        }
        for call_round, user, round_role, expiry, reason in carried:
            _grant(
                call_round, user, round_role, acting_user, expiry, held_before, reason
            )
        for call_round in targets:
            for field, user in seats.items():
                if user is not None and holds(
                    user, call_round, RoleEnum.CALL_PANEL_MEMBER
                ):
                    setattr(call_round, field, user)
            call_round.save(update_fields=list(seats))
        models.Call.objects.filter(pk=call.pk).update(
            panel_chair=None, panel_vice_chair=None
        )
        _move_panel_chairs_to_rounds(call, targets)
        for grant in grants:
            grant.revoke(current_user=acting_user, reason=MOVED_REASON)
    else:
        held_before = _held_ids(Q(content_type=call_ct, object_id=call.pk))
        grants = list(
            _team_grants(
                Q(content_type=round_ct, object_id__in=[r.pk for r in all_rounds])
            )
        )
        carried = [
            (call, user, _system_role(call_role, models.Call), expiry, reason)
            for (user, call_role), (expiry, reason) in _carried_terms(grants).items()
        ]
        _check_move(carried, acting_user, held_before)
        _move_pool(call, pool.filter(round__isnull=False), [None])
        for scope, user, role, expiry, reason in carried:
            _grant(scope, user, role, acting_user, expiry, held_before, reason)
        seated = next(
            (r for r in all_rounds if r.panel_chair_id or r.panel_vice_chair_id),
            None,
        )
        if seated is not None:
            models.Call.objects.filter(pk=call.pk).update(
                panel_chair=seated.panel_chair, panel_vice_chair=seated.panel_vice_chair
            )
        models.Round.objects.filter(call=call).update(
            panel_chair=None, panel_vice_chair=None
        )
        _move_panel_chairs_to_call(call)
        for grant in grants:
            grant.revoke(current_user=acting_user, reason=MOVED_REASON)
    call.refresh_from_db()
    return call


def _move_panel_chairs_to_rounds(call, targets):
    """Each panel's chair chairs it in each of ``targets`` they now hold the
    panel member role for, and no longer for the whole call."""
    call_panels = list(
        models.CallPanel.objects.select_for_update(of=("self",))
        .filter(call=call, chair__isnull=False)
        .select_related("chair")
        .order_by("pk")
    )
    for panel in call_panels:
        for call_round in targets:
            if holds(
                panel.chair, call_round, RoleEnum.CALL_PANEL_MEMBER
            ) and expert_contracts.is_in_force(panel.chair, call, call_round):
                models.CallPanelRoundChair.objects.get_or_create(
                    panel=panel, round=call_round, defaults={"chair": panel.chair}
                )
    models.CallPanel.objects.filter(pk__in=[p.pk for p in call_panels]).update(
        chair=None
    )


def _move_panel_chairs_to_call(call):
    """Each panel's chair of its first round that names one chairs it for
    the whole call; the round seats go."""
    seats = models.CallPanelRoundChair.objects.filter(panel__call=call)
    chairs = {}
    for panel_id, chair_id in seats.order_by(
        "round__start_time", "round_id"
    ).values_list("panel_id", "chair_id"):
        chairs.setdefault(panel_id, chair_id)
    for panel_id, chair_id in chairs.items():
        models.CallPanel.objects.filter(pk=panel_id, chair__isnull=True).update(
            chair_id=chair_id
        )
    seats.delete()


def _copy_panel_chairs(source, target):
    """``source``'s domain panel chairs chair the same panels in ``target``
    where it names none, when they hold the panel member role for it."""
    taken = set(
        models.CallPanelRoundChair.objects.filter(round=target).values_list(
            "panel_id", flat=True
        )
    )
    member_ids = set(
        holders(target, RoleEnum.CALL_PANEL_MEMBER).values_list("pk", flat=True)
    )
    # A chair is an expert of the round: on a call requiring one, only under
    # an expert contract signed for it.
    if expert_contracts.required(target.call):
        member_ids &= expert_contracts.signed_user_ids(target.call, target)
    copied = 0
    for seat in models.CallPanelRoundChair.objects.filter(round=source).order_by("pk"):
        if seat.panel_id in taken or seat.chair_id not in member_ids:
            continue
        models.CallPanelRoundChair.objects.create(
            panel_id=seat.panel_id, round=target, chair_id=seat.chair_id
        )
        copied += 1
    return copied


def _copy_refusal(target, grant, acting_user):
    """Why ``grant`` may not be copied onto ``target``, or None: what
    granting it there through the API would be refused for."""
    if grant.expiration_time is not None and grant.expiration_time <= timezone.now():
        return str(_("The role has expired."))
    return _grant_refusal(target, grant.user, grant.role, acting_user)


def _grant_refusal(target, user, role, acting_user):
    """Why granting ``role`` on ``target`` to ``user`` through the API would
    be refused, or None."""
    if not user.is_active and not (acting_user and acting_user.is_staff):
        return str(_("Only staff users can assign roles to deactivated users."))
    try:
        validate_role_change(target, role, acting_user, RoleChange.GRANT, user=user)
        validate_role_grant(target, user, role)
    except (exceptions.ValidationError, exceptions.PermissionDenied) as error:
        detail = error.detail
        while isinstance(detail, (list, dict)) and detail:
            detail = next(iter(detail.values() if isinstance(detail, dict) else detail))
        return str(detail)
    return None


def copy_team(source, target, acting_user=None):
    """Give ``target`` the team of ``source``, another round of the same
    call: its panel members and reviewers, until when they hold their role
    there, keeping those ``target`` has, and its panel chair seats and its
    domain panels' chairs where ``target`` names none. A role is copied only where it could be granted:
    not to a reviewer refused review work or to a user the round's
    restrictions turn away. An expert without a signed contract for
    ``target``, on a call requiring one, is copied all the same: the role
    waits for the contract (``expert_activation``).

    Returns how many grants were made and ``(user, role, reason)`` of those
    skipped."""
    _, round_ct = _content_types()
    made = 0
    skipped = []
    with transaction.atomic():
        for grant in _team_grants(Q(content_type=round_ct, object_id=source.pk)):
            if has_user(target, grant.user, grant.role, match_clones=False):
                continue
            refusal = _copy_refusal(target, grant, acting_user)
            if refusal:
                skipped.append((grant.user, grant.role, refusal))
                continue
            add_user(
                target,
                grant.user,
                grant.role,
                created_by=acting_user,
                expiration_time=grant.expiration_time,
                reason=f"Copied from the team of {source.name}.",
                grant_reason=grant.grant_reason,
            )
            made += 1
        target = models.Round.objects.select_for_update().get(pk=target.pk)
        changed = []
        for field in ("panel_chair", "panel_vice_chair"):
            user = getattr(source, field)
            if (
                getattr(target, f"{field}_id") is None
                and user is not None
                and holders_on(target, RoleEnum.CALL_PANEL_MEMBER)
                .filter(pk=user.pk)
                .exists()
            ):
                setattr(target, field, user)
                changed.append(field)
        if (
            target.panel_chair_id is not None
            and target.panel_chair_id == target.panel_vice_chair_id
        ):
            target.panel_vice_chair = None
        if changed:
            target.save(update_fields=["panel_chair", "panel_vice_chair"])
        _copy_panel_chairs(source, target)
    return made, skipped


def pool_round(call, call_round):
    """The round a reviewer pool invitation of ``call`` is for: one of its
    rounds on a call whose team is per round, else none, for the call."""
    if is_per_round(call):
        if call_round is None:
            raise serializers.ValidationError(
                {
                    "round": _(
                        "The call names a team per round: name the round the "
                        "reviewers are invited for."
                    )
                }
            )
        if call_round.call_id != call.pk:
            raise serializers.ValidationError(
                {"round": _("The round is not one of this call's.")}
            )
        return call_round
    if call_round is not None:
        raise serializers.ValidationError(
            {
                "round": _(
                    "The call names one team for every round: invite reviewers "
                    "to the call."
                )
            }
        )
    return None


def pool_round_of(proposal):
    """The round whose reviewer pool ``proposal``'s reviewers are in: its
    own, on a call whose team is per round; none, for the call's pool."""
    return proposal.round if is_per_round(proposal.round.call) else None


def fewest_in_pool(call):
    """How many reviewers who may still be given reviews the pool of the
    round of ``call`` not yet closed with the fewest has; of the call's pool
    when it has no such round."""
    eligible = models.CallReviewerPool.objects.eligible()
    rounds = models.Round.objects.filter(call=call).exclude(
        lifecycle_state=RoundLifecycleStates.CLOSED
    )
    counts = [
        eligible.covering(round).contracted_for(round).count() for round in rounds
    ]
    if not counts:
        return eligible.filter(call=call, round__isnull=True).count()
    return min(counts)
