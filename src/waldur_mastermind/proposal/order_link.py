"""The award behind an order: which proposal, of which call, a marketplace
order provisions, and what it was awarded against what was asked.

Allocation places the orders of an award like any other order, so the
provider reviews them in its ordinary order list. That list is the
marketplace's and knows nothing of calls; this contributes ``award`` to the order
serializer from here (as ``project_link`` does for projects), so the
provider sees the call and proposal an order comes from before approving it.
A resource carries the same ``award`` for its provider, with the post-award
work open on the proposal.
"""

from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.structure.managers import filter_queryset_for_user
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import ProposalRunStates, WorkflowPhases


class OrderAwardSerializer(serializers.Serializer):
    proposal_uuid = serializers.UUIDField()
    proposal_name = serializers.CharField()
    call_uuid = serializers.UUIDField()
    call_name = serializers.CharField()
    round_name = serializers.CharField()
    requested_offering_uuid = serializers.UUIDField(
        help_text="The call's offering the resource is awarded on."
    )
    awarded_limits = serializers.DictField(
        help_text="What the award grants on the order's offering."
    )
    requested_limits = serializers.DictField(
        allow_null=True,
        help_text=(
            "What the applicant asked for on the awarded offering; null for an "
            "item the call manager added or moved from another offering."
        ),
    )
    can_read = serializers.BooleanField(
        help_text="Whether the viewer may open the proposal."
    )


def _requested_limits(item):
    """What the applicant asked for on the offering ``item`` is awarded on.
    None for an item the call manager moved there: the request it answers was
    for another offering, whose provider alone reads it."""
    request = item.requested_resource
    if request is None or request.requested_offering_id != item.requested_offering_id:
        return None
    return request.limits


def awards_by_resource(resource_ids) -> dict:
    items = (
        models.AwardedResource.objects.filter(resource_id__in=resource_ids)
        .select_related(
            "proposal__round__call", "requested_resource", "requested_offering"
        )
        .order_by("created")
    )
    return {
        item.resource_id: {
            "proposal_uuid": item.proposal.uuid.hex,
            "proposal_name": item.proposal.name,
            "call_uuid": item.proposal.round.call.uuid.hex,
            "call_name": item.proposal.round.call.name,
            "round_name": item.proposal.round.name,
            "requested_offering_uuid": item.requested_offering.uuid.hex,
            "awarded_limits": item.limits or {},
            "requested_limits": _requested_limits(item),
        }
        for item in items
    }


def readable_proposals(awards, user) -> set[str]:
    """Which of the awards' proposals ``user`` may open, by uuid."""
    if user is None or not awards:
        return set()
    return {
        uuid.hex
        for uuid in filter_queryset_for_user(
            models.Proposal.objects.filter(
                uuid__in={award["proposal_uuid"] for award in awards.values()}
            ),
            user,
        ).values_list("uuid", flat=True)
    }


def load_order_awards(orders, ctx) -> dict[int, dict]:
    """The award each order provisions, and whether the viewer may open its
    proposal: two queries for a page of orders."""
    awards = awards_by_resource({order.resource_id for order in orders})
    readable = readable_proposals(awards, ctx.user)
    return {
        order.pk: {
            **awards[order.resource_id],
            "can_read": awards[order.resource_id]["proposal_uuid"] in readable,
        }
        for order in orders
        if order.resource_id in awards
    }


class ResourceAwardSerializer(OrderAwardSerializer):
    open_run_phase = serializers.ChoiceField(
        choices=WorkflowPhases.choices,
        allow_null=True,
        help_text=(
            "The phase of the proposal's open run, as on the proposal: an "
            "extension that was asked for, or the closing with its final "
            "report. Null when none is open."
        ),
    )


def open_run_phases(awards) -> dict[str, str]:
    """The phase of the open run of each of the awards' proposals, by the
    proposal's uuid. Everyone shown the award is told that an extension or
    final report is open, the provider's owner too; what the run says stays
    with those who read it (``permissions.user_can_view_runs``)."""
    open_runs = models.ProposalRun.objects.filter(
        proposal__uuid__in={award["proposal_uuid"] for award in awards.values()},
        state=ProposalRunStates.OPEN,
    ).values_list("proposal__uuid", "phase")
    return {uuid.hex: phase for uuid, phase in open_runs}


def load_resource_awards(resources, ctx) -> dict[int, dict]:
    """The award each resource is delivered for, to those on its provider's
    side: the resource's own users find the award on their proposal."""
    awards = awards_by_resource({resource.pk for resource in resources})
    if not awards or ctx.user is None or not ctx.user.is_authenticated:
        return {}
    provided = set(
        resources_models.Resource.objects.filter(pk__in=awards)
        .filter_for_service_provider(ctx.user)
        .values_list("pk", flat=True)
    )
    awards = {pk: award for pk, award in awards.items() if pk in provided}
    readable = readable_proposals(awards, ctx.user)
    phases = open_run_phases(awards)
    return {
        pk: {
            **award,
            "can_read": award["proposal_uuid"] in readable,
            "open_run_phase": phases.get(award["proposal_uuid"]),
        }
        for pk, award in awards.items()
    }


ORDER_AWARD = contributions.Contribution(
    key="proposal.order_award",
    load=load_order_awards,
    fields={
        "award": contributions.Projection(
            contributions.ValueField(schema=OrderAwardSerializer(allow_null=True))
        )
    },
)

RESOURCE_AWARD = contributions.Contribution(
    key="proposal.resource_award",
    load=load_resource_awards,
    fields={
        "award": contributions.Projection(
            contributions.ValueField(schema=ResourceAwardSerializer(allow_null=True))
        )
    },
)
