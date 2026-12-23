"""Runtime N+1 guardrail for tests.

``detect_n_plus_one`` watches every ``ListSerializer`` and reports a SELECT it
runs again, in the same shape, for a second row: a query per row that the view
should have preloaded with ``select_related`` / ``prefetch_related``.

A finding is named by the serializer of the row and the table read, for example
``proposal.ProtectedCallSerializer core_user``. Neither the module nor the
columns are part of the name, so moving a serializer within its app or adding a
model field does not turn a known finding into a new one.

The findings that existed when the guardrail was introduced are listed in
``n_plus_one_baseline.txt``; a test that meets any other one fails.
"""

from __future__ import annotations

import contextlib
import contextvars
import re
import traceback
from collections.abc import Collection, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from unittest import mock

from django.apps import apps
from django.db import connections
from django.db.models.manager import BaseManager
from rest_framework.serializers import ListSerializer

BASELINE_PATH = Path(__file__).with_name("n_plus_one_baseline.txt")

# Read through per-process caches: whether a test queries them depends on the
# tests that ran before it, not on the code under test.
IGNORED_TABLES: frozenset[str] = frozenset(
    {"configuration_setting", "core_feature", "django_content_type"}
)

_SRC = f"{Path(__file__).resolve().parents[3]}/"
_IN_LIST_RE = re.compile(r"\((?:%s(?:::\w+)?, )+%s(?:::\w+)?\)")
_FROM_RE = re.compile(r'\(|\)|\bFROM "(\w+)"')


class NPlusOneError(AssertionError):
    """Raised when a list serializer runs a query per row that is not known."""


@dataclass(frozen=True)
class NPlusOne:
    """A SELECT that serializing a list repeats for its rows."""

    serializer: str
    table: str
    sql: str
    site: tuple[str, ...] = ()

    @property
    def key(self) -> str:
        return f"{self.serializer} {self.table}"

    def describe(self) -> str:
        lines = [self.key, *(f"    at {line}" for line in self.site)]
        return "\n".join([*lines, f"    SQL: {self.sql}"])


@dataclass
class _ListFrame:
    """A list being serialized: its current row, and the rows of each query."""

    serializer: str
    row: int = -1
    first_row: dict[str, int] = field(default_factory=dict)


_FRAMES: contextvars.ContextVar[tuple[_ListFrame, ...]] = contextvars.ContextVar(
    "waldur_n_plus_one_frames", default=()
)


def load_baseline(path: Path = BASELINE_PATH) -> frozenset[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return frozenset(line for line in lines if line and not line.startswith("#"))


def _serializer_name(serializer) -> str:
    cls = type(serializer)
    # pytest imports test modules as "src.<module>".
    module = cls.__module__.removeprefix("src.")
    app = apps.get_containing_app_config(module)
    return f"{app.label if app else module}.{cls.__qualname__}"


def _main_table(sql: str) -> str:
    """The table of the outermost FROM: a subquery in the selected columns
    comes before it."""
    depth = 0
    first = ""
    for match in _FROM_RE.finditer(sql):
        if match[0] == "(":
            depth += 1
        elif match[0] == ")":
            depth -= 1
        elif depth == 0:
            return match[1]
        else:
            first = first or match[1]
    return first or "?"


def _call_site(limit: int = 4) -> tuple[str, ...]:
    """The innermost frames of our own code, which a lazy relation read by DRF
    itself has none of below the view."""
    frames = [
        f"{frame.filename.removeprefix(_SRC)}:{frame.lineno} {frame.name}"
        for frame in reversed(traceback.extract_stack())
        if frame.filename.startswith(_SRC) and "/tests/" not in frame.filename
    ]
    return tuple(frames[:limit])


@contextlib.contextmanager
def detect_n_plus_one(using: str = "default"):
    """Collect, by key, the queries list serializers repeat per row.

    Only what the test data shows is found: a list needs two rows that both run
    the query. Covers the thread that entered the context manager.
    """
    findings: dict[str, NPlusOne] = {}
    original = ListSerializer.to_representation

    def to_representation(self, data):
        frame = _ListFrame(_serializer_name(self.child))
        # Evaluated before the frame is entered: loading the rows of a nested
        # list is a query of the list around it.
        rows = list(data.all() if isinstance(data, BaseManager) else data)

        def numbered():
            for frame.row, row in enumerate(rows):
                yield row

        token = _FRAMES.set((*_FRAMES.get(), frame))
        try:
            return original(self, numbered())
        finally:
            _FRAMES.reset(token)

    def wrapper(execute, sql, params, many, context):
        frames = _FRAMES.get()
        if frames and str(sql).startswith("SELECT"):
            shape = _IN_LIST_RE.sub("(...)", str(sql))
            # No short circuit: every list has to learn of the query.
            repeated = [
                frame.first_row.setdefault(shape, frame.row) != frame.row
                for frame in frames
            ]
            if any(repeated):
                record(frames[-1].serializer, shape)
        return execute(sql, params, many, context)

    def record(serializer: str, shape: str) -> None:
        table = _main_table(shape)
        key = f"{serializer} {table}"
        if table in IGNORED_TABLES or key in findings:
            return
        sql = shape if len(shape) <= 300 else f"{shape[:297]}..."
        findings[key] = NPlusOne(serializer, table, sql, _call_site())

    with (
        mock.patch.object(ListSerializer, "to_representation", to_representation),
        connections[using].execute_wrapper(wrapper),
    ):
        yield findings


def check_n_plus_one(findings: Iterable[NPlusOne], baseline: Collection[str]) -> None:
    """Fail on the findings that are not in ``baseline``."""
    new = sorted(
        (item for item in findings if item.key not in baseline),
        key=lambda item: item.key,
    )
    if not new:
        return
    raise NPlusOneError(
        "A list serializer runs a query for every row (N+1). Preload the "
        "relation in the view's queryset with select_related / "
        "prefetch_related. If the query was there before your change, and the "
        "test only brought it to light, add the first line of the finding to "
        f"{BASELINE_PATH.relative_to(_SRC)}.\n\n"
        + "\n".join(item.describe() for item in new)
    )
