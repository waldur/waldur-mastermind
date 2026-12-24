"""Targeted, low-noise runtime PostgreSQL row-lock guardrails for tests.

Provides two focused checks via Django's ``connection.execute_wrapper``:

1. ``guard_unordered_multi_row_for_update`` — fails immediately if any
   ``SELECT ... FOR [NO KEY] UPDATE`` (without ``SKIP LOCKED`` / ``NOWAIT``)
   locks more than one row (``cursor.rowcount > 1``) without an outer
   ``ORDER BY`` clause. Single-row locks (``rowcount <= 1``) never trigger.
2. ``detect_signal_lock_inversions`` — detects synchronous ``pre_save`` /
   ``post_save`` / ``post_delete`` signal receivers that lock or update a
   *different* domain table that was not already locked before the sender's
   ``save()`` / ``delete()``.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import threading
from collections.abc import Collection
from dataclasses import dataclass, field
from typing import Any, cast

from django.db import connections, transaction
from django.db.backends.base.base import BaseDatabaseWrapper
from django.db.models import Model
from django.db.models.signals import post_delete, post_save, pre_delete, pre_save

from waldur_core.core.tests.concurrency import RowLockEvent, parse_row_lock

_ALLOW_UNORDERED_FOR_UPDATE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "waldur_allow_unordered_for_update", default=False
)
_FOR_CLAUSE_RE = re.compile(r"\bFOR\s+", re.IGNORECASE)
_NON_BLOCKING_LOCK_RE = re.compile(r"\b(SKIP\s+LOCKED|NOWAIT)\b", re.IGNORECASE)

# Infrastructure, audit, revision, and bookkeeping tables commonly written by
# signal receivers that are not part of cross-aggregate lock hierarchies.
DEFAULT_IGNORED_SIGNAL_TABLES: frozenset[str] = frozenset(
    {
        "django_content_type",
        "django_session",
        "django_admin_log",
        "logging_event",
        "logging_feed",
        "logging_matchednotificationseen",
        "logging_notificationdelivery",
        "reversion_revision",
        "reversion_version",
        "quotas_quotausage",
        "quotas_quotalimit",
        "user_actions_useraction",
        "permissions_userrole",
        "core_user",
        "core_feature",
    }
)


class UnorderedMultiRowLockError(AssertionError):
    """Raised when a multi-row SELECT ... FOR UPDATE runs without ORDER BY."""


class SignalLockInversionError(AssertionError):
    """Raised in strict mode when a signal receiver locks an unlocked foreign table."""


@contextlib.contextmanager
def allow_unordered_for_update():
    """Temporarily allow unordered multi-row ``FOR UPDATE`` inside this block."""
    token = _ALLOW_UNORDERED_FOR_UPDATE.set(True)
    try:
        yield
    finally:
        _ALLOW_UNORDERED_FOR_UPDATE.reset(token)


def _check_unordered_for_update(event: RowLockEvent) -> None:
    if _ALLOW_UNORDERED_FOR_UPDATE.get():
        return
    if event.mode not in ("FOR UPDATE", "FOR NO KEY UPDATE"):
        return
    if event.rowcount <= 1 or event.ordered:
        return
    if _NON_BLOCKING_LOCK_RE.search(event.sql):
        return
    snippet = " ".join(event.sql.split())
    if len(snippet) > 220:
        snippet = snippet[:217] + "..."
    raise UnorderedMultiRowLockError(
        f"Unordered multi-row {event.mode} on table {event.table!r} "
        f"(locked {event.rowcount} rows without ORDER BY). "
        f'Chain .order_by("pk") to prevent intra-table deadlocks. SQL: {snippet}'
    )


@contextlib.contextmanager
def guard_unordered_multi_row_for_update(using: str = "default"):
    """Fail if any multi-row ``SELECT ... FOR [NO KEY] UPDATE`` lacks ``ORDER BY``.

    Violations are both raised immediately at the query site and recorded so
    that broad ``except Exception:`` handlers in production code (Celery tasks,
    sync loops, log-and-continue blocks) cannot silently swallow the failure;
    any swallowed violation is re-raised when the context exits.

    Note: ``connections[using]`` is thread-local in Django, so this guard
    covers the thread that entered the context manager. It only fires when
    test data has at least two matching rows, and ordering is checked
    syntactically (any outer ``ORDER BY`` is accepted, including
    ``Meta.ordering`` on non-unique columns such as ``-created``).
    """
    violations: list[UnorderedMultiRowLockError] = []

    def wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if sql and _FOR_CLAUSE_RE.search(sql):
            cursor = context.get("cursor")
            rowcount = getattr(cursor, "rowcount", -1) if cursor is not None else -1
            event = parse_row_lock(sql, rowcount=rowcount)
            if event is not None:
                try:
                    _check_unordered_for_update(event)
                except UnorderedMultiRowLockError as exc:
                    violations.append(exc)
                    raise
        return result

    propagating_violation = False
    try:
        with connections[using].execute_wrapper(wrapper):
            yield violations
    except UnorderedMultiRowLockError:
        propagating_violation = True
        raise
    finally:
        if violations and not propagating_violation:
            raise violations[0]


@dataclass(frozen=True)
class SignalLockInversion:
    """A foreign-table row lock acquired synchronously inside a Django model signal."""

    signal_name: str
    sender_table: str
    target_table: str
    mode: str
    sql: str
    test_node: str = ""

    @property
    def edge_key(self) -> tuple[str, str, str, str]:
        return (self.signal_name, self.sender_table, self.target_table, self.mode)


@dataclass
class SignalLockInversionReport:
    """Collected signal-origin lock inversions."""

    inversions: list[SignalLockInversion] = field(default_factory=list)

    def unique_edges(self) -> list[SignalLockInversion]:
        seen: set[tuple[str, str, str, str]] = set()
        out: list[SignalLockInversion] = []
        for item in self.inversions:
            if item.edge_key not in seen:
                seen.add(item.edge_key)
                out.append(item)
        return out


@contextlib.contextmanager
def detect_signal_lock_inversions(
    using: str = "default",
    *,
    strict: bool = False,
    ignored_tables: Collection[str] = DEFAULT_IGNORED_SIGNAL_TABLES,
    test_node: str = "",
):
    """Detect signal receivers acquiring row locks on unlocked foreign tables.

    Tracks tables locked in the current ``transaction.atomic()`` scope (using
    per-thread stacks, merging committed savepoints back into the enclosing
    transaction, discarding rolled-back savepoints, and isolating
    ``transaction.on_commit`` callbacks) and flags any synchronous ``pre_save``
    / ``post_save`` / ``pre_delete`` / ``post_delete`` receiver that acquires a
    row lock on a table other than ``sender._meta.db_table`` when that target
    table was not already locked before the signal fired.
    """
    report = SignalLockInversionReport()
    report_lock = threading.Lock()
    ignored = frozenset(ignored_tables)
    local_state = threading.local()

    def get_tx_stack() -> list[set[str]]:
        stack = getattr(local_state, "tx_stack", None)
        if stack is None:
            stack = [set()]
            local_state.tx_stack = stack
        return stack

    def get_signal_stack() -> list[tuple[str, str, frozenset[str]]]:
        stack = getattr(local_state, "signal_stack", None)
        if stack is None:
            stack = []
            local_state.signal_stack = stack
        return stack

    original_atomic_enter = transaction.Atomic.__enter__
    original_atomic_exit = transaction.Atomic.__exit__
    original_on_commit = transaction.on_commit
    original_db_on_commit = BaseDatabaseWrapper.on_commit

    def patched_atomic_enter(self):
        # Django's TestCase._enter_atomics() marks its outer rollback wrapper
        # with `_from_testcase = True`; ignore it so each production atomic()
        # starts with a clean lock set instead of inheriting setUp() locks.
        if not getattr(self, "_from_testcase", False):
            tx_stack = get_tx_stack()
            if len(tx_stack) == 1:
                tx_stack.append(set())
            else:
                tx_stack.append(set(tx_stack[-1]))
        return original_atomic_enter(self)

    def patched_atomic_exit(self, exc_type, exc_value, traceback):
        try:
            return original_atomic_exit(self, exc_type, exc_value, traceback)
        finally:
            if not getattr(self, "_from_testcase", False):
                tx_stack = get_tx_stack()
                if len(tx_stack) > 1:
                    frame = tx_stack.pop()
                    # A committed savepoint keeps its row locks until the outer
                    # transaction commits; a rolled-back savepoint releases them.
                    if exc_type is None and len(tx_stack) > 1:
                        tx_stack[-1].update(frame)

    def _wrap_on_commit_callback(func):
        if getattr(func, "_waldur_signal_lock_isolated", False):
            return func

        def isolated():
            # on_commit runs in a new transaction in production; isolate it
            # from the caller's signal stack and locked-table set.
            tx_stack = get_tx_stack()
            signal_stack = get_signal_stack()
            saved_signals = list(signal_stack)
            signal_stack.clear()
            tx_stack.append(set())
            try:
                return func()
            finally:
                tx_stack.pop()
                signal_stack.extend(saved_signals)

        cast(Any, isolated)._waldur_signal_lock_isolated = True
        return isolated

    def patched_on_commit(func, using=None, robust=False):
        return original_on_commit(
            _wrap_on_commit_callback(func), using=using, robust=robust
        )

    def patched_db_on_commit(self, func, robust=False):
        return original_db_on_commit(
            self, _wrap_on_commit_callback(func), robust=robust
        )

    signal_specs = [
        ("pre_save", pre_save),
        ("post_save", post_save),
        ("pre_delete", pre_delete),
        ("post_delete", post_delete),
    ]
    original_sends = [(sig, sig.send) for _, sig in signal_specs]

    def make_patched_send(signal_name: str, orig_send):
        def patched_send(sender, **named):
            sender_table = (
                sender._meta.db_table
                if isinstance(sender, type) and issubclass(sender, Model)
                else ""
            )
            if sender_table:
                tx_stack = get_tx_stack()
                signal_stack = get_signal_stack()
                snapshot = frozenset(tx_stack[-1])
                signal_stack.append((signal_name, sender_table, snapshot))
                try:
                    return orig_send(sender, **named)
                finally:
                    signal_stack.pop()
            return orig_send(sender, **named)

        return patched_send

    def sql_wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        if not sql:
            return result
        cursor = context.get("cursor")
        rowcount = getattr(cursor, "rowcount", -1) if cursor is not None else -1
        event = parse_row_lock(sql, rowcount=rowcount)
        if event is None:
            return result

        tx_stack = get_tx_stack()
        signal_stack = get_signal_stack()
        if signal_stack:
            signal_name, sender_table, locked_before = signal_stack[-1]
            if (
                event.table != sender_table
                and event.table not in ignored
                and event.table not in locked_before
            ):
                inversion = SignalLockInversion(
                    signal_name=signal_name,
                    sender_table=sender_table,
                    target_table=event.table,
                    mode=event.mode,
                    sql=" ".join(event.sql.split())[:220],
                    test_node=test_node,
                )
                with report_lock:
                    report.inversions.append(inversion)
                if strict:
                    raise SignalLockInversionError(
                        f"Signal lock inversion: {signal_name} on {sender_table!r} "
                        f"acquired {event.mode} on unlocked foreign table "
                        f"{event.table!r}. Lock {event.table!r} before saving "
                        f"{sender_table!r} or move the side effect to transaction.on_commit(). "
                        f"SQL: {inversion.sql}"
                    )

        # Only retain held locks inside an explicit production transaction;
        # standalone statements outside atomic() release locks on autocommit.
        if len(tx_stack) > 1:
            tx_stack[-1].add(event.table)
        return result

    transaction.Atomic.__enter__ = patched_atomic_enter
    cast(Any, transaction.Atomic).__exit__ = patched_atomic_exit
    cast(Any, transaction).on_commit = patched_on_commit
    BaseDatabaseWrapper.on_commit = patched_db_on_commit
    for (sig_name, sig), (_, orig_send) in zip(
        signal_specs, original_sends, strict=True
    ):
        sig.send = make_patched_send(sig_name, orig_send)

    try:
        with connections[using].execute_wrapper(sql_wrapper):
            yield report
    finally:
        transaction.Atomic.__enter__ = original_atomic_enter
        transaction.Atomic.__exit__ = original_atomic_exit
        transaction.on_commit = original_on_commit
        BaseDatabaseWrapper.on_commit = original_db_on_commit
        for sig, orig_send in original_sends:
            sig.send = orig_send
