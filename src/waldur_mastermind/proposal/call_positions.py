"""The kinds of expert position a user holds on calls.

Most of a call's experts hold no role a role check would find: a rapporteur
holds an evaluator role on a proposal (``ProposalRoleAssignment``), a panel
chair is named on the call, a panel or a round, a pre-assigned expert holds an
expert contract, and a reviewer an accepted place in the call's pool. The
portal offers a micro-app by these positions as well as by roles, so
``users/me`` answers them as ``call_positions``: the kinds held on any call
that is not archived, with no detail per call, in one query.
"""

from django.contrib.auth import get_user_model
from django.db.models import Exists, Q
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_mastermind.proposal import models, proposal_roles
from waldur_mastermind.proposal.enums import (
    CallStates,
    ReviewerPoolInvitationStatuses,
)

User = get_user_model()


class CallPosition:
    # An evaluator role on a proposal, such as lead or second rapporteur, not
    # revoked; one still waiting for the conflict-of-interest confirmation
    # counts, as confirming it is what the holder comes for. One a recorded
    # conflict or the applicant team blocks does not.
    EVALUATOR_ROLE = "evaluator_role"
    # The panel chair or vice-chair of a call or a round, or a panel's chair.
    PANEL_CHAIR = "panel_chair"
    # An expert contract, signed or not.
    EXPERT_CONTRACT = "expert_contract"
    # An accepted place in a call's reviewer pool, with a reviewer profile or
    # without one (a place the call's reviewer role gave).
    REVIEWER_POOL = "reviewer_pool"

    ALL = (EVALUATOR_ROLE, PANEL_CHAIR, EXPERT_CONTRACT, REVIEWER_POOL)


ARCHIVED = CallStates.ARCHIVED


def _lookups(user) -> dict[str, list]:
    """The querysets that answer each kind: the user holds the kind when one
    of its querysets has a row. Each starts from the user's side, which the
    foreign keys index, and drops archived calls from what it finds: a user
    holds few rows, a site many calls."""
    chair = Q(panel_chair=user) | Q(panel_vice_chair=user)
    return {
        CallPosition.EVALUATOR_ROLE: [
            proposal_roles.held_by(user).exclude(proposal__round__call__state=ARCHIVED)
        ],
        CallPosition.PANEL_CHAIR: [
            models.Call.objects.filter(chair).exclude(state=ARCHIVED),
            models.Round.objects.filter(chair).exclude(call__state=ARCHIVED),
            models.CallPanel.objects.filter(chair=user).exclude(call__state=ARCHIVED),
            models.CallPanelRoundChair.objects.filter(chair=user).exclude(
                panel__call__state=ARCHIVED
            ),
        ],
        CallPosition.EXPERT_CONTRACT: [
            models.ExpertContract.objects.filter(user=user).exclude(
                call__state=ARCHIVED
            )
        ],
        CallPosition.REVIEWER_POOL: [
            models.CallReviewerPool.objects.filter(
                models.CallReviewerPool.addressed_to(user),
                invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
            ).exclude(call__state=ARCHIVED)
        ],
    }


def positions_of(user) -> list[str]:
    """The kinds of position ``user`` holds on a call not archived, in
    ``CallPosition.ALL`` order; empty for an anonymous user. One query,
    each lookup an ``EXISTS`` in it."""
    if user is None or user.is_anonymous:
        return []
    columns, kind_of = {}, {}
    for kind, querysets in _lookups(user).items():
        for queryset in querysets:
            column = f"held_{len(columns)}"
            columns[column] = Exists(queryset)
            kind_of[column] = kind
    found = User.objects.filter(pk=user.pk).values(**columns).first() or {}
    held = {kind_of[column] for column, value in found.items() if value}
    return [kind for kind in CallPosition.ALL if kind in held]


def load_call_positions(users, ctx):
    return {user.pk: positions_of(user) for user in users}


# The expert positions a micro-app may be offered by, on users/me.
USER_CALL_POSITIONS = contributions.Contribution(
    key="proposal.call_positions",
    load=load_call_positions,
    fields={
        "call_positions": contributions.Projection(
            serializers.ListField(
                child=serializers.ChoiceField(choices=CallPosition.ALL),
                read_only=True,
                help_text=(
                    "The kinds of expert position the user holds on a call that is not "
                    "archived: evaluator_role (an evaluator role on a proposal), "
                    "panel_chair (a call's or round's chair or vice-chair, or a panel's chair), "
                    "expert_contract (an expert contract, signed or not) and "
                    "reviewer_pool (an accepted place in a reviewer pool)."
                ),
            ),
            default=[],
        )
    },
)
