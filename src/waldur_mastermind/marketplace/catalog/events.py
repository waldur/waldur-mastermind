"""What a catalog command did to an offering.

``catalog.services`` publishes these (``waldur_core.core.events``) inside the
transaction of the command, once the change is written. Subscribers that must
hold or fall with the change subscribe in the transaction; those with external
effects (messages to agents, Celery tasks) subscribe on commit.

The events carry the offering as the command saved it. Nothing is published
under ``skip_side_effects()``.
"""

import dataclasses
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from waldur_core.structure.models import Customer
    from waldur_mastermind.marketplace.catalog.models import Offering


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingMoved:
    """The offering now belongs to another organization, and so to its
    service provider."""

    offering: "Offering"
    old_customer: "Customer | None"


@dataclasses.dataclass(frozen=True, kw_only=True)
class OfferingResourceOptionsChanged:
    """The offering's order or resource options were saved, so its resources
    may lack values of resource options they were ordered with."""

    offering: "Offering"
