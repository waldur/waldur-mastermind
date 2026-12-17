"""Reusable concurrency, row-lock, and TOCTOU testing utilities.

Consolidates row-lock inspection, lock-order assertions, deterministic
before-lock race injection (for fast ``TestCase`` suites), stale-instance
helpers, and multi-connection PostgreSQL concurrency runners (for
``TransactionTestCase`` suites).
"""

from __future__ import annotations

import contextlib
import re
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any
from unittest import mock

from django.db import connections
from django.db.models import Model
from django.db.models.query import QuerySet

_SELECT_LOCK_RE = re.compile(
    r"\bFOR\s+(NO\s+KEY\s+UPDATE|KEY\s+SHARE|UPDATE|SHARE)\b",
    re.IGNORECASE,
)
_OF_TABLE_RE = re.compile(
    r'\bFOR\s+(?:NO\s+KEY\s+UPDATE|KEY\s+SHARE|UPDATE|SHARE)\s+OF\s+"?([A-Za-z_][A-Za-z0-9_]*)"?',
    re.IGNORECASE,
)
_FROM_TABLE_RE = re.compile(r'\bFROM\s+"?([A-Za-z_][A-Za-z0-9_]*)"?', re.IGNORECASE)
_UPDATE_TABLE_RE = re.compile(
    r'^\s*UPDATE\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\b', re.IGNORECASE
)
_DELETE_TABLE_RE = re.compile(
    r'^\s*DELETE\s+FROM\s+"?([A-Za-z_][A-Za-z0-9_]*)"?\b', re.IGNORECASE
)
_ORDER_BY_RE = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)


def _strip_parenthesized(sql: str) -> str:
    """Replace parenthesized groups with spaces so outer clauses are unambiguous."""
    out: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    i = 0
    length = len(sql)
    while i < length:
        ch = sql[i]
        if in_single:
            if ch == "'" and i + 1 < length and sql[i + 1] == "'":
                i += 2
                continue
            if ch == "'":
                in_single = False
            i += 1
            continue
        if in_double:
            if ch == '"':
                in_double = False
            if depth == 0:
                out.append(ch)
            i += 1
            continue
        if ch == "'":
            in_single = True
            i += 1
            continue
        if ch == '"':
            in_double = True
            if depth == 0:
                out.append(ch)
            i += 1
            continue
        if ch == "(":
            depth += 1
            if depth == 1:
                out.append(" ")
            i += 1
            continue
        if ch == ")":
            if depth > 0:
                depth -= 1
            i += 1
            continue
        if depth == 0:
            out.append(ch)
        i += 1
    return "".join(out)


@dataclass(frozen=True)
class RowLockEvent:
    """A single SQL statement that acquired a PostgreSQL row-level lock."""

    table: str
    mode: str
    ordered: bool
    rowcount: int
    sql: str

    @property
    def is_select_lock(self) -> bool:
        return self.mode.startswith("FOR ")


def parse_row_lock(sql: str, rowcount: int = -1) -> RowLockEvent | None:
    """Parse a SQL statement into a ``RowLockEvent`` if it takes row locks.

    Recognizes ``SELECT ... FOR [NO KEY] UPDATE`` / ``FOR [KEY] SHARE`` as well
    as implicit DML row locks from ``UPDATE`` and ``DELETE``.
    """
    if not sql:
        return None
    stripped = sql.lstrip()
    head = stripped[:7].upper()
    if head.startswith("SELECT") or head.startswith("WITH "):
        outer = _strip_parenthesized(stripped)
        lock_match = _SELECT_LOCK_RE.search(outer)
        if not lock_match:
            return None
        of_match = _OF_TABLE_RE.search(outer)
        from_match = _FROM_TABLE_RE.search(outer)
        table = (
            of_match.group(1)
            if of_match
            else (from_match.group(1) if from_match else None)
        )
        if not table:
            return None
        mode = "FOR " + " ".join(lock_match.group(1).upper().split())
        ordered = bool(_ORDER_BY_RE.search(outer))
        return RowLockEvent(
            table=table,
            mode=mode,
            ordered=ordered,
            rowcount=rowcount,
            sql=sql,
        )
    if head.startswith("UPDATE"):
        match = _UPDATE_TABLE_RE.match(stripped)
        if not match:
            return None
        return RowLockEvent(
            table=match.group(1),
            mode="UPDATE",
            ordered=False,
            rowcount=rowcount,
            sql=sql,
        )
    if head.startswith("DELETE"):
        match = _DELETE_TABLE_RE.match(stripped)
        if not match:
            return None
        return RowLockEvent(
            table=match.group(1),
            mode="DELETE",
            ordered=False,
            rowcount=rowcount,
            sql=sql,
        )
    return None


def _table_name(item: str | type[Model]) -> str:
    if isinstance(item, type) and issubclass(item, Model):
        return item._meta.db_table
    if isinstance(item, str):
        return item
    raise TypeError(f"Expected table name or Django Model class, got {item!r}")


def _unique_preserve_order(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            result.append(item)
    return result


@dataclass
class CapturedRowLocks:
    """Row-lock events captured during a ``capture_row_locks`` block."""

    events: list[RowLockEvent] = field(default_factory=list)

    @property
    def select_events(self) -> list[RowLockEvent]:
        return [event for event in self.events if event.is_select_lock]

    @property
    def tables(self) -> list[str]:
        return [event.table for event in self.events]

    @property
    def select_tables(self) -> list[str]:
        return [event.table for event in self.select_events]

    @property
    def unique_tables(self) -> list[str]:
        return _unique_preserve_order(self.tables)

    @property
    def unique_select_tables(self) -> list[str]:
        return _unique_preserve_order(self.select_tables)

    def assert_order(
        self,
        expected: Sequence[str | type[Model]],
        *,
        prefix: bool = False,
        unique: bool = False,
        select_only: bool = True,
    ) -> None:
        assert_lock_order(
            self,
            expected,
            prefix=prefix,
            unique=unique,
            select_only=select_only,
        )


def assert_lock_order(
    captured: CapturedRowLocks | Sequence[RowLockEvent] | Sequence[str],
    expected: Sequence[str | type[Model]],
    *,
    prefix: bool = False,
    unique: bool = False,
    select_only: bool = True,
) -> None:
    """Assert that captured row locks match ``expected`` table order.

    ``expected`` accepts either database table names or Django model classes.
    When ``prefix=True``, only the first ``len(expected)`` tables are compared.
    When ``unique=True``, duplicate consecutive/repeated locks on the same table
    are collapsed to first-seen order before comparison.
    """
    expected_tables = [_table_name(item) for item in expected]
    if isinstance(captured, CapturedRowLocks):
        actual = captured.select_tables if select_only else captured.tables
    elif captured and isinstance(captured[0], RowLockEvent):
        events = [
            e
            for e in captured
            if (not select_only or e.is_select_lock)  # type: ignore[union-attr]
        ]
        actual = [e.table for e in events]  # type: ignore[union-attr]
    else:
        actual = list(captured)  # type: ignore[arg-type]

    if unique:
        actual = _unique_preserve_order(actual)
    compared = actual[: len(expected_tables)] if prefix else actual
    if compared != expected_tables:
        mode_desc = "prefix " if prefix else ""
        raise AssertionError(
            f"Row lock order mismatch ({mode_desc}expected {expected_tables}, "
            f"got {compared}; full sequence: {actual})"
        )


@contextlib.contextmanager
def capture_row_locks(using: str = "default", *, include_dml: bool = False):
    """Capture row-locking SQL statements executed on ``using``.

    Uses ``connection.execute_wrapper`` so it works with ``DEBUG=False`` and
    records ``cursor.rowcount`` for each statement. By default only explicit
    ``SELECT ... FOR [NO KEY] UPDATE / FOR [KEY] SHARE`` locks are recorded;
    pass ``include_dml=True`` to also capture implicit ``UPDATE``/``DELETE``
    row locks.
    """
    captured = CapturedRowLocks()

    def wrapper(execute, sql, params, many, context):
        result = execute(sql, params, many, context)
        cursor = context.get("cursor")
        rowcount = getattr(cursor, "rowcount", -1) if cursor is not None else -1
        event = parse_row_lock(sql, rowcount=rowcount)
        if event is not None and (include_dml or event.is_select_lock):
            captured.events.append(event)
        return result

    with connections[using].execute_wrapper(wrapper):
        yield captured


@dataclass
class LockInjectionHandle:
    """Tracks how many times an ``inject_before_lock`` hook fired."""

    triggered: int = 0


@contextlib.contextmanager
def inject_before_lock(
    model: type[Model],
    callback: Callable[[], Any],
    *,
    count: int = 1,
):
    """Run ``callback()`` when ``select_for_update()`` is called on a queryset for ``model``.

    Works inside regular ``TestCase`` tests (no threads or ``TransactionTestCase``
    required) to deterministically simulate a concurrent transaction committing
    a state change before the code under test acquires its row lock.

    Patches ``QuerySet.select_for_update`` globally (covering both
    ``Model.objects.select_for_update()`` and related/filtered querysets), so
    it triggers on the first queryset construction for ``model`` rather than
    SQL execution, and decrements its trigger counter before calling
    ``callback`` so queries inside ``callback`` do not recurse.
    """
    handle = LockInjectionHandle()
    remaining = count
    original = QuerySet.select_for_update

    def intercepted(self, *args, **kwargs):
        nonlocal remaining
        if self.model is model and remaining > 0:
            remaining -= 1
            handle.triggered += 1
            callback()
        return original(self, *args, **kwargs)

    with mock.patch.object(QuerySet, "select_for_update", intercepted):
        yield handle


def stale_instance[TModel: Model](obj: TModel, **updates: Any) -> TModel:
    """Update ``obj`` directly in the database and return the untouched stale copy.

    Models a view or caller passing an in-memory instance after another
    transaction has already updated the row.
    """
    type(obj).objects.filter(pk=obj.pk).update(**updates)
    return obj


def wait_until_blocked_on_us(timeout: float = 10.0, using: str = "default") -> None:
    """Block until another PostgreSQL backend is waiting on a lock held by this connection.

    Intended for deterministic two-connection deadlock/contention tests in
    ``TransactionTestCase`` without fragile ``time.sleep()`` delays.
    """
    deadline = time.monotonic() + timeout
    with connections[using].cursor() as cursor:
        while time.monotonic() < deadline:
            # pg_stat_activity is snapshotted once per transaction; drop the
            # snapshot on each poll so newly-blocked backends become visible.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid))"
            )
            row = cursor.fetchone()
            if row and row[0]:
                return
            time.sleep(0.05)
    raise AssertionError(f"No other backend waited on our lock within {timeout:.1f}s.")


def _terminate_backends(pids: Iterable[int], using: str = "default") -> None:
    """Best-effort termination of hung PostgreSQL worker backends after timeout."""
    pid_list = list(pids)
    if not pid_list:
        return
    try:
        with connections[using].cursor() as cursor:
            for pid in pid_list:
                cursor.execute("SELECT pg_terminate_backend(%s)", [pid])
    except Exception:
        pass


def run_concurrently(
    *callables: Callable[[], Any],
    timeout: float = 30.0,
    raise_on_error: bool = True,
    using: str = "default",
) -> list[BaseException]:
    """Run ``callables`` concurrently in separate daemon threads with clean DB teardown.

    Each thread closes all Django database connections in a ``finally`` block so
    ``TransactionTestCase`` teardown never hangs on leaked connections. If a
    worker hangs past ``timeout``, its PostgreSQL backend is terminated via
    ``pg_terminate_backend`` before raising ``AssertionError`` so the test
    teardown (table flush) and process exit cannot block on held locks.
    """
    errors: list[BaseException] = []
    worker_pids: dict[str, int] = {}
    lock = threading.Lock()

    def target(fn: Callable[[], Any]) -> None:
        thread_name = threading.current_thread().name

        def record_pid(execute, sql, params, many, context):
            conn = context.get("connection")
            raw = getattr(conn, "connection", None)
            info = getattr(raw, "info", None)
            pid = getattr(info, "backend_pid", None)
            if isinstance(pid, int):
                with lock:
                    worker_pids[thread_name] = pid
            return execute(sql, params, many, context)

        try:
            with connections[using].execute_wrapper(record_pid):
                fn()
        except BaseException as exc:
            with lock:
                errors.append(exc)
        finally:
            with lock:
                worker_pids.pop(thread_name, None)
            connections.close_all()

    threads = [
        threading.Thread(target=target, args=(fn,), daemon=True) for fn in callables
    ]
    deadline = time.monotonic() + timeout
    for thread in threads:
        thread.start()
    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(remaining)

    alive_threads = [thread for thread in threads if thread.is_alive()]
    if alive_threads:
        alive_names = [thread.name for thread in alive_threads]
        with lock:
            stuck_pids = [
                worker_pids[name] for name in alive_names if name in worker_pids
            ]
        _terminate_backends(stuck_pids, using=using)
        for thread in alive_threads:
            thread.join(2.0)
        raise AssertionError(
            f"Concurrent worker thread(s) did not finish within {timeout:.1f}s: {alive_names}"
        )
    if raise_on_error and errors:
        raise AssertionError(f"Concurrent worker(s) raised: {errors!r}") from errors[0]
    return errors
