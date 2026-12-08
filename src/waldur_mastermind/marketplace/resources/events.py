"""What happened to a resource, decided once when it is saved.

``resources.lifecycle.classify`` tells, for one save of a ``Resource``, which
of these moments it was; ``Resource.save`` publishes each
(``waldur_core.core.events``) inside the transaction of the save. Subscribers
that must hold or fall with the change (billing, plan periods) subscribe in
the transaction: if one raises, the save rolls back. Subscribers with external
effects (Celery, messages to agents) subscribe on commit.

The events carry the saved instance: in-transaction subscribers run in the
same process and transaction, and need the resource as saved. Saves under
``skip_side_effects()`` publish none.
"""

import dataclasses
import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.resources.models import Resource


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceActivated:
    """The resource went into service: it reached OK after being created,
    restored, or recovered from an error before it was ever in service."""

    resource: "Resource"
    previous_state: int
    at: datetime.datetime


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceTerminated:
    """The resource ended: this save set its ``terminated_at``."""

    resource: "Resource"
    previous_state: int
    at: datetime.datetime


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourcePlanChanged:
    resource: "Resource"
    old_plan_id: int | None


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceLimitsChanged:
    resource: "Resource"
    old_limits: dict[str, Any]


ResourceLifecycleEvent = (
    ResourceActivated | ResourceTerminated | ResourcePlanChanged | ResourceLimitsChanged
)
