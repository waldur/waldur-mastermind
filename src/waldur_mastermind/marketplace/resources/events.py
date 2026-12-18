"""What happened to a resource.

The lifecycle events, and ``ResourceRenamed``, are decided once when the
resource is saved: ``resources.lifecycle.classify`` tells, for one save of a
``Resource``, which of these moments it was, and the command that saves it
publishes each (``waldur_core.core.events``) inside the transaction of the
save, through ``resources.lifecycle.save_and_publish``. A save no command makes
yet is published from ``post_save`` instead (``resources.lifecycle``). The
others are published by the resource command that did it: ``ResourceMoved`` by
``move_resource``, ``ResourceGracePeriodChanged`` when the grace period signal
is logged (``resources.utils``).

Subscribers that must hold or fall with the change (billing, plan periods)
subscribe in the transaction: if one raises, the change rolls back.
Subscribers with external effects (Celery, messages to agents) subscribe on
commit.

The events carry the instance: in-transaction subscribers run in the same
process and transaction, and need the resource as saved. Nothing is published
under ``skip_side_effects()``.
"""

import dataclasses
import datetime
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from waldur_core.structure.models import Project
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


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceRenamed:
    """The resource's name changed. Not a lifecycle event: nothing billed or
    kept in plan periods depends on the name, so the subscribers of
    ``ResourceLifecycleEvent`` do not get it."""

    resource: "Resource"
    old_name: str


#: What one save of a resource may announce (``resources.lifecycle.classify``).
ResourceSaveEvent = ResourceLifecycleEvent | ResourceRenamed


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceMoved:
    """The resource, its backend scope, its orders and its invoice items moved
    from ``old_project`` to the resource's project."""

    resource: "Resource"
    old_project: "Project"


@dataclasses.dataclass(frozen=True, kw_only=True)
class ResourceGracePeriodChanged:
    """The resource's grace period window opened, ended or was cancelled.

    ``event_type`` is the ``MARKETPLACE_RESOURCE_GRACE_PERIOD_*`` audit event
    just logged. The grace flag is computed, not stored, so no save of the
    resource tells it.
    """

    resource: "Resource"
    event_type: str
