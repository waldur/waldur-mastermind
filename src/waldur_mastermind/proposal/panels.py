"""A call's panels: which panel a proposal goes to, and who sits on it.

A call may define panels (``CallPanel``), each covering some science domains
and sub-domains, with a chair and members drawn from the call's panel
members. A call whose team is per round names each panel's chair round by
round (``CallPanelRoundChair``), as it names its panel members: one person
chairs a panel in one cut-off, another in the next. A proposal is routed to one when its evaluation starts
(``route``), and evaluator roles eligible from ``panel:chair`` or
``panel:member`` are held by the chair or the members of the proposal's
panel only.

This module is the one place that reads ``Proposal.panel`` and a panel's
people: ``panel_of``, ``chair_of`` and ``chair_id_of_panel`` answer "which
panel, and whose chair"
for anything grouping a proposal's work by panel. Panel membership never
widens access: who sits on a panel is always narrowed to who holds the panel
member role now, and for a proposal to who holds it for the proposal's round
(``team``): when the call's team is per round, a round's panel is the
members who sit for that round.
"""

import logging

from django.db import transaction
from django.db.models import Q
from rest_framework import serializers

from waldur_core.core.models import User
from waldur_core.permissions.enums import RoleEnum
from waldur_mastermind.proposal import (
    call_team,
    expert_contracts,
    models,
    role_names,
    science_fields,
)
from waldur_mastermind.proposal.enums import (
    PANEL_BASED_ELIGIBILITY,
    ProposalRoleEligibility,
    ProposalStates,
    RoundLifecycleStates,
    StepContributionStatuses,
)

logger = logging.getLogger(__name__)

# A panel is changed only while the proposal is being evaluated or waits for
# its evaluation to start.
PANEL_CHANGEABLE_STATES = (ProposalStates.SUBMITTED, ProposalStates.IN_REVIEW)


def is_panel_based(role) -> bool:
    """Whether who may hold ``role`` depends on the proposal's panel."""
    return role.eligible_from in PANEL_BASED_ELIGIBILITY


# -- reading ------------------------------------------------------------------


def call_panel_members(call, round=None):
    """The call's panel members now, for ``round`` when given: the only
    people a panel counts."""
    return call_team.role_holders(call, RoleEnum.CALL_PANEL_MEMBER, round).filter(
        is_active=True
    )


def members_of(panel, round=None):
    """The panel's members who still hold the panel member role, for
    ``round`` when given."""
    return call_panel_members(panel.call, round).filter(
        id__in=panel.members.values_list("id", flat=True)
    )


def chair_id_of_panel(panel, round=None):
    """The id of the user ``panel`` names as its chair for ``round``: the
    round's seat on a call whose team is per round, the panel's own
    otherwise. None on a per-round call without a round: no one chairs a
    panel in every cut-off there. Whether they still hold the panel member
    role is not checked here (``chair_of_panel``)."""
    if panel is None:
        return None
    if not call_team.is_per_round(panel.call):
        return panel.chair_id
    if round is None:
        return None
    return (
        models.CallPanelRoundChair.objects.filter(panel=panel, round=round)
        .values_list("chair_id", flat=True)
        .first()
    )


def chair_ids_by_panel(call, round=None) -> dict[int, int]:
    """``{panel id: chair id}`` of ``call``'s panels that name a chair for
    ``round`` (``chair_id_of_panel``), in one query."""
    if not call_team.is_per_round(call):
        return dict(
            models.CallPanel.objects.filter(call=call, chair__isnull=False)
            .order_by()
            .values_list("pk", "chair_id")
        )
    if round is None:
        return {}
    return dict(
        models.CallPanelRoundChair.objects.filter(panel__call=call, round=round)
        .order_by()
        .values_list("panel_id", "chair_id")
    )


def chair_of_panel(panel, round=None):
    """The panel's chair for ``round`` (``chair_id_of_panel``) while they
    still hold the panel member role for it, else None."""
    chair_id = chair_id_of_panel(panel, round)
    if chair_id is None:
        return None
    return call_panel_members(panel.call, round).filter(pk=chair_id).first()


def panel_of(proposal):
    """The panel ``proposal`` is routed to, or None."""
    return proposal.panel if proposal.panel_id else None


def chair_of(proposal):
    """The chair of ``proposal``'s panel, or None.

    The chair as the panel names them, provided they still hold the panel
    member role for the proposal's round. Whether they may act on this
    proposal -- a conflict of interest, the applicant team -- is the
    caller's to check, as for any evaluator.
    """
    return chair_of_panel(panel_of(proposal), proposal.round)


def eligible_users(role, proposal=None):
    """Who may hold the panel-based ``role``: the chair or the members of
    ``proposal``'s panel. Nobody without a proposal, or for a proposal with
    no panel."""
    if proposal is None or proposal.panel_id is None:
        return User.objects.none()
    panel = proposal.panel
    if role.eligible_from == ProposalRoleEligibility.PANEL_CHAIR:
        chair_id = chair_id_of_panel(panel, proposal.round)
        if chair_id is None:
            return User.objects.none()
        return call_panel_members(panel.call, proposal.round).filter(pk=chair_id)
    return members_of(panel, proposal.round)


def chair_seated_panel_ids(call) -> set[int]:
    """Ids of the panels of ``call``, a call whose team is per round, with a
    chair holding the panel member role in every round of it not yet
    closed. A call with no such round counts a panel as chaired when it
    names a chair holding the role in any round."""
    panel_ids = set(
        models.CallPanel.objects.filter(call=call).values_list("pk", flat=True)
    )
    rounds = list(
        models.Round.objects.filter(call=call).exclude(
            lifecycle_state=RoundLifecycleStates.CLOSED
        )
    )
    if not rounds:
        return set(
            models.CallPanelRoundChair.objects.filter(
                panel__call=call, chair__in=call_panel_members(call)
            ).values_list("panel_id", flat=True)
        )
    for call_round in rounds:
        member_ids = set(
            call_panel_members(call, call_round).values_list("id", flat=True)
        )
        chairs = chair_ids_by_panel(call, call_round)
        panel_ids = {pk for pk in panel_ids if chairs.get(pk) in member_ids}
    return panel_ids


def smallest_panel(call, eligibility):
    """``(panel, count)`` of the call's panel with the fewest people able to
    hold a role of ``eligibility``; ``(None, 0)`` when the call has none.
    On a call whose team is per round a panel has its chair only when every
    round not yet closed names one."""
    smallest, fewest = None, None
    member_ids = set(call_panel_members(call).values_list("id", flat=True))
    all_panels = list(call.panels.prefetch_related("members"))
    seated = (
        chair_seated_panel_ids(call)
        if eligibility == ProposalRoleEligibility.PANEL_CHAIR
        and call_team.is_per_round(call)
        else None
    )
    for panel in all_panels:
        if seated is not None:
            count = int(panel.pk in seated)
        elif eligibility == ProposalRoleEligibility.PANEL_CHAIR:
            count = int(panel.chair_id in member_ids)
        else:
            count = len(member_ids & {member.pk for member in panel.members.all()})
        if fewest is None or count < fewest:
            smallest, fewest = panel, count
    return smallest, fewest or 0


def panel_for(call, sub_domain):
    """The panel of ``call`` covering ``sub_domain``: the panel mapping the
    sub-domain itself, else the panel mapping its domain, else None."""
    if sub_domain is None:
        return None
    panels = models.CallPanel.objects.filter(call=call).order_by("order", "id")
    return (
        panels.filter(science_sub_domains=sub_domain).first()
        or panels.filter(science_domains=sub_domain.domain_id).first()
    )


# -- routing and moving -------------------------------------------------------


def route(proposal):
    """Send ``proposal`` to the panel covering the sub-domain of its primary
    science field, unless it already has one. Called when its evaluation
    starts, under the proposal's row lock, so the fields read are those the
    applicant last saved. Returns the panel it was sent to now, or None when
    it already had one or none covers it."""
    if proposal.panel_id is not None:
        return None
    panel = panel_for(proposal.round.call, science_fields.primary_sub_domain(proposal))
    if panel is None:
        return None
    proposal.panel = panel
    proposal.save(update_fields=["panel"])
    return panel


def lacks_panel(proposal) -> bool:
    """Whether ``proposal`` is in no panel of a call that has panels: once
    its evaluation started, someone has to choose one by hand."""
    return (
        proposal.panel_id is None
        and models.CallPanel.objects.filter(call=proposal.round.call_id).exists()
    )


def held_panel_roles(proposal):
    """The proposal's assignments, not revoked, of roles held through its
    panel: while there are any, the panel cannot change."""
    return models.ProposalRoleAssignment.objects.filter(
        proposal=proposal,
        revoked_at__isnull=True,
        role__eligible_from__in=PANEL_BASED_ELIGIBILITY,
    )


def acted_on(user_id, proposal) -> bool:
    """Whether the user has done anything on ``proposal`` beyond confirming
    having no conflict of interest: a contribution taken up or submitted
    (their own or one handed to them), a step completed, a review, an
    evaluator assigned or changes requested."""
    if (
        models.StepContribution.objects.filter(
            Q(contributor_id=user_id) | Q(delegate_id=user_id),
            proposal_step__proposal=proposal,
        )
        .filter(
            Q(submitted_at__isnull=False)
            | Q(
                status__in=(
                    StepContributionStatuses.ACCEPTED,
                    StepContributionStatuses.SUBMITTED,
                )
            )
        )
        .exists()
    ):
        return True
    if proposal.workflow_step_instances.filter(completed_by_id=user_id).exists():
        return True
    if models.Review.objects.filter(proposal=proposal, reviewer_id=user_id).exists():
        return True
    if models.ProposalRoleAssignment.objects.filter(
        proposal=proposal, assigned_by_id=user_id
    ).exists():
        return True
    return models.ProposalChangeRequest.objects.filter(
        proposal=proposal, requested_by_id=user_id
    ).exists()


def why_not_movable(assignment) -> str | None:
    """Why ``assignment``, a panel-based role on its proposal, keeps the
    proposal on its panel, or None when moving the proposal may revoke it.

    Only the panel chair the workflow assigned itself goes with a move, and
    only while they have done nothing on the proposal yet.
    """
    role, user = assignment.role, assignment.user
    name = user.full_name or user.username
    if (
        role.eligible_from != ProposalRoleEligibility.PANEL_CHAIR
        or assignment.assigned_by_id is not None
        or assignment.assigned_in_id is None
    ):
        return (
            f"{name} was assigned the role '{role.name}' by hand: revoke it "
            "before moving the proposal to another panel."
        )
    if acted_on(user.pk, assignment.proposal):
        return (
            f"{name} has already worked on this proposal as '{role.name}': "
            "revoke the role before moving the proposal to another panel."
        )
    return None


@transaction.atomic
def set_panel(proposal, panel, user):
    """Move ``proposal`` to ``panel`` (None takes it off any panel).

    Refused for a panel of another call (answered as one that does not
    exist), outside evaluation, and while holders of the proposal's
    panel-based evaluator roles remain: they were picked from the old panel,
    and would keep their access -- except for the panel chair the workflow
    assigned itself who has done nothing on the proposal yet
    (``why_not_movable``), whose assignment the caller revokes. Returns
    ``(proposal, previous panel, assignments to revoke)``, the proposal as
    locked and changed; the previous panel is the current one when nothing
    changed.
    """
    proposal = models.Proposal.objects.select_for_update(of=("self",)).get(
        pk=proposal.pk
    )
    if panel is not None and panel.call_id != proposal.round.call_id:
        raise serializers.ValidationError(
            {"panel": "The call has no such panel."}, code="does_not_exist"
        )
    if proposal.state not in PANEL_CHANGEABLE_STATES:
        raise serializers.ValidationError(
            "A proposal changes panel only once it is submitted and while it "
            "is evaluated."
        )
    if proposal.panel_id == (panel.pk if panel else None):
        return proposal, panel, []
    held = list(
        held_panel_roles(proposal)
        .select_related("role", "user", "proposal")
        .order_by("id")
    )
    for assignment in held:
        reason = why_not_movable(assignment)
        if reason:
            raise serializers.ValidationError(reason)
    previous = panel_of(proposal)
    proposal.panel = panel
    proposal.save(update_fields=["panel"])
    logger.info(
        "Proposal %s moved from panel %s to panel %s by user %s",
        proposal.uuid.hex,
        previous.uuid.hex if previous else None,
        panel.uuid.hex if panel else None,
        user.uuid.hex if user else None,
    )
    return proposal, previous, held


def remove_from_call_panels(call, user):
    """Take ``user`` off every panel of ``call`` and clear them as chair,
    the panel's or a round's: they no longer hold the call's panel member
    role. Under the panels' row locks, so a panel being edited meanwhile
    cannot put them back unseen."""
    panels = list(
        models.CallPanel.objects.select_for_update().filter(call=call).order_by("id")
    )
    if not panels:
        return
    models.CallPanel.members.through.objects.filter(
        callpanel_id__in=[panel.pk for panel in panels], user_id=user.pk
    ).delete()
    models.CallPanel.objects.filter(
        pk__in=[panel.pk for panel in panels], chair_id=user.pk
    ).update(chair=None)
    models.CallPanelRoundChair.objects.filter(
        panel__in=[panel.pk for panel in panels], chair_id=user.pk
    ).delete()


def clear_unheld_round_chairs(call, user):
    """Clear ``user``'s seats as a panel's chair of ``call`` for the rounds
    they no longer hold the panel member role for."""
    # The panels' row locks, as seating a chair takes them: a seat being
    # made meanwhile is either seen here or refused there.
    list(
        models.CallPanel.objects.select_for_update()
        .filter(call=call)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    seats = models.CallPanelRoundChair.objects.filter(panel__call=call, chair=user)
    held = set(
        models.Round.objects.filter(
            pk__in=call_team.round_ids(user, RoleEnum.CALL_PANEL_MEMBER)
        ).values_list("pk", flat=True)
    )
    seats.exclude(round_id__in=held).delete()


def clear_chairs_off_panel(panel, user_ids):
    """Clear the round seats of ``panel`` held by ``user_ids``, taken off
    it: a chair is one of the panel's members."""
    return models.CallPanelRoundChair.objects.filter(
        panel=panel, chair_id__in=user_ids
    ).delete()[0]


@transaction.atomic
def set_round_chair(panel, call_round, user):
    """Name ``user`` the chair of ``panel`` for ``call_round``, on a call
    whose team is per round; None empties the seat. ``user`` sits on the
    panel and holds the panel member role for the round -- on a call
    requiring an expert contract, granted only under one signed for it.
    Returns the previous chair's id, or None."""
    # The call, then the panel: in the order switching where the call's
    # team is named locks them, so a seat is not made after the switch
    # moved the seats away.
    call = models.Call.objects.select_for_update().get(pk=panel.call_id)
    if not call_team.is_per_round(call):
        raise serializers.ValidationError(
            {
                "round": (
                    "The call names one team for every round: set the panel's "
                    "chair on the panel."
                )
            }
        )
    if call_round.call_id != call.pk:
        raise serializers.ValidationError(
            {"round": "The round is not one of this call's."}, code="does_not_exist"
        )
    # Locked as editing the panel and revoking the panel member role lock
    # it (``clear_unheld_round_chairs``), so a member taken off, or whose
    # role is revoked, meanwhile is not seated unseen.
    panel = models.CallPanel.objects.select_for_update().get(pk=panel.pk)
    seat = (
        models.CallPanelRoundChair.objects.select_for_update()
        .filter(panel=panel, round=call_round)
        .first()
    )
    previous = seat.chair_id if seat else None
    if user is None:
        if seat is not None:
            seat.delete()
        return previous
    if not panel.members.filter(pk=user.pk).exists():
        raise serializers.ValidationError(
            {"chair": "The chair must be one of the panel's members."}
        )
    if not call_panel_members(call, call_round).filter(pk=user.pk).exists():
        raise serializers.ValidationError(
            {
                "chair": (
                    f"The chair must hold the {role_names.panel_member(per_round=True)} "
                    "role on this round."
                )
            }
        )
    # A chair is an expert of the round as any other: on a call requiring
    # one, only under an expert contract signed for it.
    expert_contracts.check_signed(user, call, call_round, field="chair")
    if seat is None:
        models.CallPanelRoundChair.objects.create(
            panel=panel, round=call_round, chair=user
        )
    elif seat.chair_id != user.pk:
        seat.chair = user
        seat.save(update_fields=["chair", "modified"])
    return previous
