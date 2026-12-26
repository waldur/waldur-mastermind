"""The evaluation tracks proposals are on: which go first, and who is told.

``evaluation_tracks`` holds the tracks as a step's setting; here they are read
for the proposals given one. The priority is read from the call's current
setting, not from the path fixed when a proposal was submitted: it orders the
proposals of a round among each other, so all follow one setting. A proposal
given no track has no priority.
"""

from collections import defaultdict

from django.db.models import Case, IntegerField, Value, When

from waldur_mastermind.proposal import (
    evaluation_tracks,
    models,
    proposal_roles,
)
from waldur_mastermind.proposal import permissions as proposal_permissions


def tracks_by_call(call_ids) -> dict[int, list]:
    """The evaluation tracks each of the calls gives its proposals, by call id.

    One enabled step of a call assigns them. A disabled one is read as well:
    the proposals it gave a track keep it."""
    by_key: dict[int, dict] = defaultdict(dict)
    for call_id, tracks in (
        models.CallWorkflowStep.objects.filter(call_id__in=call_ids)
        .exclude(evaluation_tracks=[])
        # The enabled step last, so that it wins over a disabled one.
        .order_by("is_enabled", "pk")
        .values_list("call_id", "evaluation_tracks")
    ):
        by_key[call_id].update({track["key"]: track for track in tracks})
    return defaultdict(
        list, {call_id: list(tracks.values()) for call_id, tracks in by_key.items()}
    )


def priority_expression(call_ids, proposal=""):
    """The priority of a proposal's evaluation track, null without one, to
    order a queryset by. ``proposal`` is the lookup prefix of the proposal,
    ``"proposal__"`` say; empty on proposals themselves."""
    return Case(
        *(
            When(
                **{
                    f"{proposal}round__call_id": call_id,
                    f"{proposal}evaluation_track": key,
                },
                then=Value(priority),
            )
            for call_id, tracks in tracks_by_call(call_ids).items()
            for key, priority in evaluation_tracks.priorities(tracks).items()
        ),
        default=None,
        output_field=IntegerField(null=True),
    )


def known_priority_expression(call_ids, user, proposal=""):
    """``priority_expression`` for a list ``user`` reads: null as well for the
    proposals whose track they may not know, or their place would tell it."""
    known = proposals_with_known_track(models.Proposal.objects.all(), user)
    return Case(
        When(
            **{f"{proposal}pk__in": known.values("pk")},
            then=priority_expression(call_ids, proposal),
        ),
        default=None,
        output_field=IntegerField(null=True),
    )


def proposals_with_known_track(queryset, user):
    """The proposals whose evaluation track ``user`` may know, as the
    proposal payload shows it: never those they apply with, nor those they
    read a provider's part of."""
    if not user or not user.is_authenticated:
        return queryset.none()
    if user.is_staff or user.is_support:
        return queryset
    return queryset.filter(
        pk__in=proposal_permissions.proposals_read_whole(user)
    ).exclude(pk__in=proposal_roles.applicant_team_proposal_ids(user))


def known_tracks(proposal_ids, user) -> dict[int, dict]:
    """The name and the priority of the track of each of the proposals
    ``user`` may know it of, by proposal id."""
    rows = list(
        proposals_with_known_track(
            models.Proposal.objects.filter(pk__in=proposal_ids), user
        )
        .exclude(evaluation_track="")
        .values_list("pk", "round__call_id", "evaluation_track")
    )
    tracks = tracks_by_call({call_id for _, call_id, _ in rows}) if rows else {}
    return {
        pk: {
            "name": evaluation_tracks.names(tracks.get(call_id)).get(key, key),
            "priority": evaluation_tracks.priorities(tracks.get(call_id)).get(key),
        }
        for pk, call_id, key in rows
    }
