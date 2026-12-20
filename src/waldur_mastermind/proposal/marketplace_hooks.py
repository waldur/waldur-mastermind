"""Callbacks ``waldur_mastermind.proposal`` registers with ``waldur_mastermind.marketplace.hooks``."""

from __future__ import annotations

from typing import TYPE_CHECKING, cast

from django.db.models import QuerySet

from waldur_mastermind.marketplace import hooks as marketplace_hooks

from . import managers, models

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.catalog.models import Offering


def _requested_offerings() -> managers.RequestedOfferingQuerySet:
    return cast(managers.RequestedOfferingQuerySet, models.RequestedOffering.objects)


def _annotate_offerings_open_for_proposals[QS: QuerySet](queryset: QS) -> QS:
    return managers.annotate_offerings_open_for_proposals(queryset)


def _is_offering_open_for_proposals(offering: Offering) -> bool:
    return (
        _requested_offerings().open_for_proposals().filter(offering=offering).exists()
    )


PROPOSAL_MARKETPLACE_PROVIDER = marketplace_hooks.ProposalProvider(
    annotate_offerings_open_for_proposals=_annotate_offerings_open_for_proposals,
    is_offering_open_for_proposals=_is_offering_open_for_proposals,
)


def register_marketplace_hooks() -> None:
    marketplace_hooks.proposal.register(PROPOSAL_MARKETPLACE_PROVIDER)
