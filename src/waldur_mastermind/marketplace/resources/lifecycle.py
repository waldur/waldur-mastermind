"""The one definition of what a save of a ``Resource`` means.

Before ``resources.events`` there was none: billing, plan periods and the
terminated date each guessed from the field tracker, with rules of their own,
and drifted apart -- a resource terminated without passing TERMINATING was
billed to the month's end, one that recovered from an error before going into
service was not billed for its first month. ``classify`` decides what one save
was.

A command that changes a resource's state, plan or limits saves it with
``save_and_publish``, which publishes what ``classify`` makes of the save. A
save that does not go through it is still classified and published from
``post_save`` by ``publish_after_save``, until every such save is a command
(#1493).
"""

from collections.abc import Iterable
from typing import TYPE_CHECKING

from django.db import transaction
from django.utils import timezone

from waldur_core.core import events as domain_events
from waldur_core.core.middleware import get_skip_side_effects
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import events

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.resources.models import Resource

#: The states a resource reaches OK from without having been in service. A
#: resource that erred or was terminated may or may not have been: it counts
#: as activated only when it has no open plan period.
NOT_YET_IN_SERVICE = (ResourceStates.CREATING,)
MAYBE_IN_SERVICE = (ResourceStates.ERRED, ResourceStates.TERMINATED)


#: The fields whose change an event of a save announces.
ANNOUNCED_FIELDS = ("state", "plan_id", "limits", "name")


def _written_change(resource: "Resource", written_fields, field, *names) -> bool:
    """Whether the save writes ``field`` (by any of its ``names``) changed."""
    written = written_fields is None or bool(written_fields & {field, *names})
    return written and resource.tracker.has_changed(field)


def may_announce(resource: "Resource", update_fields: Iterable[str] | None) -> bool:
    """Whether this save of ``resource`` may send events: it is not the one
    that creates it, and it writes a changed state, plan, limits or name.

    ``Resource.save`` opens a transaction only then: a save that announces
    nothing keeps what a receiver of its own signals records before raising,
    as a cost policy refusing a new resource records why.
    """
    if resource._state.adding or get_skip_side_effects():
        return False
    written_fields = set(update_fields) if update_fields is not None else None
    return any(
        _written_change(resource, written_fields, field, "plan")
        if field == "plan_id"
        else _written_change(resource, written_fields, field)
        for field in ANNOUNCED_FIELDS
    )


def classify(
    resource: "Resource", update_fields: Iterable[str] | None = None
) -> list[events.ResourceSaveEvent]:
    """The moments one save of an existing ``resource`` was, in the order
    receivers get them: activation, termination, plan change, limits change,
    rename.

    Read from the tracker during the save (``post_save``), before it resets.
    A field the save does not write has not changed, whatever the instance
    holds: ``save(update_fields=["state"])`` changes no limits.
    """
    tracker = resource.tracker
    written_fields = set(update_fields) if update_fields is not None else None

    def changed(field, *names):
        return _written_change(resource, written_fields, field, *names)

    found: list[events.ResourceSaveEvent] = []
    previous_state = tracker.previous("state")
    if changed("state") and previous_state is not None:
        if _went_into_service(resource, previous_state):
            found.append(
                events.ResourceActivated(
                    resource=resource,
                    previous_state=previous_state,
                    at=timezone.now(),
                )
            )
        # Resource._update_terminated_at decides when a resource ends,
        # including a failed restore and a retried terminate order, which do
        # not end it again.
        if (
            resource.state == ResourceStates.TERMINATED
            and resource.terminated_at is not None
            and changed("terminated_at")
        ):
            found.append(
                events.ResourceTerminated(
                    resource=resource,
                    previous_state=previous_state,
                    at=resource.terminated_at,
                )
            )
    # As stored before this save: the instance may hold limits it does not write.
    old_limits = dict(tracker.previous("limits") or {})
    if changed("plan_id", "plan"):
        found.append(
            events.ResourcePlanChanged(
                resource=resource,
                old_plan_id=tracker.previous("plan_id"),
                old_limits=old_limits,
            )
        )
    if changed("limits"):
        found.append(
            events.ResourceLimitsChanged(resource=resource, old_limits=old_limits)
        )
    if changed("name"):
        found.append(
            events.ResourceRenamed(
                resource=resource, old_name=tracker.previous("name") or ""
            )
        )
    return found


def _went_into_service(resource: "Resource", previous_state: int) -> bool:
    """Whether reaching OK put the resource into service.

    From CREATING it always did: a create or a restore completed. From ERRED
    or TERMINATED only when it was not in service already, which an open plan
    period tells: a create that erred and recovered was not, a running
    resource that erred and recovered was. A resource without a plan has no
    plan period to tell by, and nothing bills it: it counts only from
    CREATING. UPDATING and TERMINATING never left service.
    """
    if resource.state != ResourceStates.OK:
        return False
    if previous_state in NOT_YET_IN_SERVICE:
        return True
    if previous_state in MAYBE_IN_SERVICE:
        return resource.plan is not None and not resource.has_open_plan_period()
    return False


#: Set on a resource while ``save_and_publish`` saves it, so that
#: ``publish_after_save`` leaves the save to it.
_PUBLISHED_BY_CALLER = "_lifecycle_published_by_caller"


def save_and_publish(
    resource: "Resource", *, update_fields: Iterable[str] | None = None
) -> list[events.ResourceSaveEvent]:
    """Save ``resource`` and publish what the save was; return the events.

    One transaction holds the save and the in-transaction subscribers: one
    that cannot follow the change (billing, plan periods) undoes it. The
    tracker keeps what the save changed until they have run, as it does for
    ``post_save`` receivers, since they -- or code they call, such as renewal
    billing -- may read it.

    A save that may announce nothing (``may_announce``: a new resource, which
    is not in service until it reaches OK, or one that writes no changed
    state, plan, limits or name) is a plain save, without a transaction of
    its own, as ``Resource.save`` makes it.
    """
    tracker = resource.tracker
    written = None
    tracked = tracker.fields
    if update_fields is not None:
        written = set(update_fields)
        if "state" in written:
            # Resource.save sets terminated_at, and only it does, when a
            # write of the state ends or revives the resource.
            written.add("terminated_at")
        # The tracker knows a foreign key by its column: plan as plan_id.
        tracked = {
            f"{field}_id" if f"{field}_id" in tracker.fields else field
            for field in written
        } & set(tracker.fields)
    if not may_announce(resource, written):
        resource.save(update_fields=written)
        return []
    with transaction.atomic(), tracker(*tracked):
        setattr(resource, _PUBLISHED_BY_CALLER, True)
        try:
            resource.save(update_fields=written)
        finally:
            delattr(resource, _PUBLISHED_BY_CALLER)
        found = classify(resource, written)
        for event in found:
            domain_events.publish(event)
    return found


def publish_after_save(
    sender, instance: "Resource", created=False, raw=False, update_fields=None, **kwargs
):
    """``post_save`` receiver: publish what this save of ``instance`` was,
    unless ``save_and_publish`` made it.

    From post_save, inside the transaction ``Resource.save`` opens and while
    the tracker still holds what the save changed: it resets in ``save_base``,
    and receivers -- or code they call, such as renewal billing -- may read
    it. A resource that is created is not in service until it reaches OK, and
    fixtures (``raw``) are loaded as they are: neither sends anything.
    """
    if getattr(instance, _PUBLISHED_BY_CALLER, False):
        return
    # publish() would drop the events too; returning first spares a bulk
    # import the classification, which may query plan periods.
    if created or raw or get_skip_side_effects():
        return
    for event in classify(instance, update_fields):
        domain_events.publish(event)
