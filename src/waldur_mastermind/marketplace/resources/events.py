"""What happened to a resource, decided once when it is saved.

``resources.lifecycle.classify`` tells, for one save of a ``Resource``, which
of these moments it was; ``Resource.save`` sends each through
``resource_lifecycle_event`` inside the transaction of the save. Receivers
that must hold or fall with the change (billing, plan periods) act at once:
if one raises, the save rolls back. Receivers with external effects (Celery,
messages to agents) wrap them in ``transaction.on_commit`` themselves.

The events carry the saved instance: receivers run in the same process and
transaction, and need the resource as saved. Saves under
``skip_side_effects()`` send none.
"""

import dataclasses
import datetime
from typing import TYPE_CHECKING, Any

from django.dispatch import Signal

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
    """``old_limits`` are the limits the resource had before this save, also
    when the save changes them along with the plan."""

    resource: "Resource"
    old_plan_id: int | None
    old_limits: dict[str, Any]


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceLimitsChanged:
    resource: "Resource"
    old_limits: dict[str, Any]


ResourceLifecycleEvent = (
    ResourceActivated | ResourceTerminated | ResourcePlanChanged | ResourceLimitsChanged
)

#: Sent with ``event=`` one of the events above, by ``Resource`` as sender.
resource_lifecycle_event = Signal()
