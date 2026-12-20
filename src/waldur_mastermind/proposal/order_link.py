"""The award behind an order: which proposal, of which call, a marketplace
order provisions, and what it was awarded against what was asked.

Allocation places the orders of an award like any other order, so the
provider reviews them in its ordinary order list. That list is the
marketplace's and knows nothing of calls; this contributes ``award`` to the order
serializer from here (as ``project_link`` does for projects), so the
provider sees the call and proposal an order comes from before approving it.
"""

from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.structure.managers import filter_queryset_for_user
from waldur_mastermind.proposal import models


class OrderAwardSerializer(serializers.Serializer):
    proposal_uuid = serializers.UUIDField()
    proposal_name = serializers.CharField()
    call_uuid = serializers.UUIDField()
    call_name = serializers.CharField()
    round_name = serializers.CharField()
    awarded_limits = serializers.DictField(
        help_text="What the award grants on the order's offering."
    )
    requested_limits = serializers.DictField(
        allow_null=True,
        help_text="What the applicant asked for; null for an item the call manager added.",
    )
    can_read = serializers.BooleanField(
        help_text="Whether the viewer may open the proposal."
    )


def awards_by_resource(resource_ids) -> dict:
    items = (
        models.AwardedResource.objects.filter(resource_id__in=resource_ids)
        .select_related("proposal__round__call", "requested_resource")
        .order_by("created")
    )
    return {
        item.resource_id: {
            "proposal_uuid": item.proposal.uuid.hex,
            "proposal_name": item.proposal.name,
            "call_uuid": item.proposal.round.call.uuid.hex,
            "call_name": item.proposal.round.call.name,
            "round_name": item.proposal.round.name,
            "awarded_limits": item.limits or {},
            "requested_limits": (
                item.requested_resource.limits if item.requested_resource else None
            ),
        }
        for item in items
    }


def load_order_awards(orders, ctx) -> dict[int, dict]:
    """The award each order provisions, and whether the viewer may open its
    proposal: two queries for a page of orders."""
    awards = awards_by_resource({order.resource_id for order in orders})
    readable = set()
    if ctx.user is not None and awards:
        readable = {
            uuid.hex
            for uuid in filter_queryset_for_user(
                models.Proposal.objects.filter(
                    uuid__in={award["proposal_uuid"] for award in awards.values()}
                ),
                ctx.user,
            ).values_list("uuid", flat=True)
        }
    return {
        order.pk: {
            **awards[order.resource_id],
            "can_read": awards[order.resource_id]["proposal_uuid"] in readable,
        }
        for order in orders
        if order.resource_id in awards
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
