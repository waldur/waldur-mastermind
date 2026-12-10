"""What settling or annotating an order tells the rest of the platform.

``orders.services`` publishes these (``waldur_core.core.events``) inside the
transaction of the command. Their subscribers have external effects -- Celery
tasks, messages to agents -- so they subscribe on commit.

They differ from ``resources.events``, which tell what a *save* of a resource
was: these tell what an *order* did, whether or not it changed a field. A
create order on a resource that is OK already still provisions it; a renewal
applies limits that may equal the old ones.
"""

import dataclasses
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders.models import Order
    from waldur_mastermind.marketplace.resources.models import Resource


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceProvisioned:
    """A create or restore order succeeded: the resource is in service.

    ``order`` is ``None`` when a callback settles the resource without one.
    """

    resource: "Resource"
    order: "Order | None"
    order_type: int


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceLimitsApplied:
    """A limit update or renewal order put its limits on the resource."""

    resource: "Resource"
    order: "Order | None"


@dataclasses.dataclass(frozen=True, kw_only=True)
class OrderInfoSet:
    """One side of an order left information for the other."""

    order: "Order"
    action: Literal["provider_info_set", "consumer_info_set"]
