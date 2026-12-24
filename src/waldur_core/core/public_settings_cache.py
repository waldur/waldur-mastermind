"""The cached copy of the public configuration that ``/api/configuration/`` serves.

Whatever changes a setting, a feature flag or an identity provider drops the
copy, and ``CACHE_TIMEOUT`` bounds how long a missed drop (a data migration, a
bulk write, a process ending before ``on_commit``) can keep old values around.

A request may read the old values before a change is committed and store them
after the drop, so dropping the copy alone would let old values stay until the
timeout. Every copy therefore carries a token that its reader took *before*
reading the values, and a drop deletes the token too. A copy is served only
while its token is the current one, so a copy that a drop overtook is never
served.
"""

import uuid
from typing import Any

from django.core.cache import cache
from django.db import transaction

COPY_KEY = "API_CONFIGURATION"
TOKEN_KEY = "API_CONFIGURATION_TOKEN"

# Kept inside the copy, not around it: during a rolling upgrade the previous
# release reads and serves the same cache entry.
TOKEN_FIELD = "CACHE_TOKEN"

# Safety-net expiry: invalidation is explicit, so this only bounds recovery if
# a drop is bypassed or interrupted.
CACHE_TIMEOUT = 5 * 60


def load() -> tuple[dict[str, Any] | None, str | None]:
    """The cached copy, or None, and the token to ``store`` a new one with.

    Call it before reading any of the values that go into the copy.
    """
    cached = cache.get_many([COPY_KEY, TOKEN_KEY])
    token = cached.get(TOKEN_KEY)
    if token is None:
        token = uuid.uuid4().hex
        if not cache.add(TOKEN_KEY, token, CACHE_TIMEOUT):
            # Another request was first; None if the token is gone again.
            token = cache.get(TOKEN_KEY)
        return None, token
    copy = cached.get(COPY_KEY)
    if copy is None or copy.pop(TOKEN_FIELD, None) != token:
        return None, token
    return copy, token


def store(public_settings: dict[str, Any], token: str | None) -> None:
    if token is not None:
        cache.set(COPY_KEY, {**public_settings, TOKEN_FIELD: token}, CACHE_TIMEOUT)


def drop() -> None:
    """Make sure that no copy of the values before this change is served.

    Inside a transaction the drop waits for the commit so it does not hold
    ``DatabaseCache`` row locks across the transaction or flush a warm cache on
    rollback, and is scheduled once per transaction scope.
    """
    connection = transaction.get_connection()
    if connection.in_atomic_block:
        if not _already_scheduled(connection):
            transaction.on_commit(_delete, robust=True)
    else:
        _delete()


def _already_scheduled(connection) -> bool:
    current = set(connection.savepoint_ids)
    return any(
        func is _delete and sids.issubset(current)
        for sids, func, *_ in connection.run_on_commit
    )


def _delete() -> None:
    cache.delete_many([COPY_KEY, TOKEN_KEY])
