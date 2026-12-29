"""Whether a kind of push may still go out, asked again when it is sent.

``sender.send`` is called by the app that owns a kind of notification, after
checking its own switches. A push then waits in the queue, and for retries up to
the expiry of its TTL; an app whose switch can turn off in that time registers
the check here, from its ``AppConfig.ready()``, so that core never imports it::

    gates.register(["mention"], is_active)
"""

from collections.abc import Callable, Iterable

_checks: dict[str, Callable[[], bool]] = {}


def register(kinds: Iterable[str], is_open: Callable[[], bool]) -> None:
    for kind in kinds:
        _checks[kind] = is_open


def is_open(kind: str) -> bool:
    check = _checks.get(kind)
    return check is None or check()
