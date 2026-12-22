"""In-process domain events: one ``publish``, two kinds of subscriber.

A command announces what happened with ``publish(event)``, where the event is a
frozen dataclass defined in the publishing context's ``events.py``. Subscribers
connect from their app's ``AppConfig.ready()`` in one of two tiers:

- ``subscribe_in_transaction``: runs at once, inside the publisher's
  transaction. For changes that must hold or fall with the command (billing,
  plan periods): if the subscriber raises, the command rolls back.
- ``subscribe_on_commit``: runs once the publisher's transaction commits, and
  never if it rolls back. For external effects (Celery tasks, messages to
  agents, audit logs, emails). A failure is logged and does not stop the other
  subscribers. Such a subscriber must be idempotent.

Nothing is dispatched under ``skip_side_effects()``.

The test suite sets ``robust_on_commit`` to ``False``, so that an on-commit
subscriber that raises fails the test instead of leaving a line in its log.
"""

from __future__ import annotations

import dataclasses
import enum
import functools
from collections.abc import Callable, Generator
from contextlib import contextmanager
from types import UnionType
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction

from waldur_core.core.middleware import get_skip_side_effects

#: An event class, or a union of them for a subscriber that takes several.
EventType = type | UnionType

#: Whether an on-commit subscriber's failure is logged (``True``) or raised.
robust_on_commit = True


class Tier(enum.Enum):
    IN_TRANSACTION = "in_transaction"
    ON_COMMIT = "on_commit"


@dataclasses.dataclass(frozen=True)
class Subscription:
    event_type: EventType
    handler: Callable[[Any], object]
    tier: Tier
    dispatch_uid: str


_subscriptions: dict[str, Subscription] = {}


def _subscribe(subscription: Subscription) -> None:
    existing = _subscriptions.get(subscription.dispatch_uid)
    if existing is not None and existing != subscription:
        raise ImproperlyConfigured(
            f"{subscription.dispatch_uid} is already subscribed with {existing!r}; "
            f"refusing to replace it with {subscription!r}."
        )
    _subscriptions[subscription.dispatch_uid] = subscription


def subscribe_in_transaction(
    event_type: EventType, handler: Callable[[Any], object], *, dispatch_uid: str
) -> None:
    """Call ``handler(event)`` inside the publisher's transaction."""
    _subscribe(Subscription(event_type, handler, Tier.IN_TRANSACTION, dispatch_uid))


def subscribe_on_commit(
    event_type: EventType, handler: Callable[[Any], object], *, dispatch_uid: str
) -> None:
    """Call ``handler(event)`` once the publisher's transaction commits."""
    _subscribe(Subscription(event_type, handler, Tier.ON_COMMIT, dispatch_uid))


def unsubscribe(dispatch_uid: str) -> Subscription | None:
    """Remove a subscription; returns it, so that a test can put it back."""
    return _subscriptions.pop(dispatch_uid, None)


def publish(event: object) -> None:
    """Hand ``event`` to its subscribers, in the order they subscribed."""
    if get_skip_side_effects():
        return
    for subscription in list(_subscriptions.values()):
        if not isinstance(event, subscription.event_type):
            continue
        if subscription.tier is Tier.IN_TRANSACTION:
            subscription.handler(event)
        else:
            transaction.on_commit(
                _deferred(subscription.handler, event), robust=robust_on_commit
            )


def _deferred(handler: Callable[[Any], object], event: object) -> Callable[[], None]:
    """``handler(event)`` as a callback that Django logs under the handler's
    name if it fails."""

    def callback() -> None:
        handler(event)

    return functools.update_wrapper(callback, handler)


def subscriptions(event_type: EventType | None = None) -> list[Subscription]:
    """The current subscriptions, for one event type (as subscribed) or all."""
    return [
        s
        for s in _subscriptions.values()
        if event_type is None or s.event_type == event_type
    ]


@contextmanager
def captured() -> Generator[list[object]]:
    """Record, for the block, every event that is dispatched."""
    seen: list[object] = []
    uid = f"{__name__}.captured.{id(seen)}"
    subscribe_in_transaction(object, seen.append, dispatch_uid=uid)
    try:
        yield seen
    finally:
        unsubscribe(uid)
