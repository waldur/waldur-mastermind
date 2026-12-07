"""Callbacks ``waldur_mastermind.proposal`` registers with ``waldur_mastermind.marketplace.hooks``."""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING, cast

from django.db.models import Exists, OuterRef, Q, QuerySet

from waldur_mastermind.marketplace import hooks as marketplace_hooks
from waldur_mastermind.marketplace.enums import OrderTypes

from . import managers, models

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog.models import Offering


def _requested_offerings() -> managers.RequestedOfferingQuerySet:
    return cast(managers.RequestedOfferingQuerySet, models.RequestedOffering.objects)


def _filter_orders_from_award[QS: QuerySet](queryset: QS, value: bool) -> QS:
    from_award = Q(type=OrderTypes.CREATE) & Q(
        Exists(
            models.AwardedResource.objects.filter(resource_id=OuterRef("resource_id"))
        )
    )
    return queryset.filter(from_award if value else ~from_award)


def _annotate_offerings_open_for_proposals[QS: QuerySet](queryset: QS) -> QS:
    return managers.annotate_offerings_open_for_proposals(queryset)


def _is_offering_open_for_proposals(offering: Offering) -> bool:
    return (
        _requested_offerings().open_for_proposals().filter(offering=offering).exists()
    )


def _offering_ids_in_active_calls() -> Iterable[int]:
    return _requested_offerings().offering_ids_in_active_calls()


def _offering_ids_open_for_proposals() -> Iterable[int]:
    return _requested_offerings().offering_ids_open_for_proposals()


PROPOSAL_MARKETPLACE_PROVIDER = marketplace_hooks.ProposalProvider(
    filter_orders_from_award=_filter_orders_from_award,
    annotate_offerings_open_for_proposals=_annotate_offerings_open_for_proposals,
    is_offering_open_for_proposals=_is_offering_open_for_proposals,
    offering_ids_in_active_calls=_offering_ids_in_active_calls,
    offering_ids_open_for_proposals=_offering_ids_open_for_proposals,
)


def register_marketplace_hooks() -> None:
    marketplace_hooks.proposal.register(PROPOSAL_MARKETPLACE_PROVIDER)
