#!/usr/bin/env python3
"""Enforce structured `# ty: ignore[...]` suppression comments.

Every `# ty: ignore` comment in production Python code must:
1. Name one or more explicit ty rule IDs (`# ty: ignore[<rule>]`), and
2. Carry a short reason either inline after the closing `]` or as a `# ...`
   comment on the line above (see `docs/guides/type-checking.md`).

Example:
    # The stubs type the argument as an instance; Django takes ids too.
    offering.organization_groups.set(group_ids)  # ty: ignore[invalid-argument-type]
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Iterator
from pathlib import Path

TY_IGNORE_RE = re.compile(r"#\s*ty:\s*ignore\b")
TY_IGNORE_RULE_RE = re.compile(
    r"#\s*ty:\s*ignore\[([a-z0-9-]+(?:\s*,\s*[a-z0-9-]+)*)\](.*)$"
)
EXCLUDED_PARTS = frozenset({"tests", "migrations"})


def _is_excluded(path: Path) -> bool:
    return bool(EXCLUDED_PARTS.intersection(path.parts))


def _iter_python_files(paths: list[str]) -> Iterator[Path]:
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for py_file in sorted(path.rglob("*.py")):
                if not _is_excluded(py_file):
                    yield py_file
        elif path.is_file() and path.suffix == ".py" and not _is_excluded(path):
            yield path


def _has_inline_reason(trailing: str) -> bool:
    """Whether text after `]` contains a non-empty explanation (ignoring other pragmas)."""
    text = trailing.strip()
    if not text:
        return False
    # Strip trailing ruff/noqa/fmt pragmas so they don't count as a reason.
    text = re.sub(r"#\s*(noqa|fmt|pragma|pylint)\b.*", "", text).strip()
    text = text.lstrip("#-: ").strip()
    return bool(text)


def _has_preceding_comment(lines: list[str], idx: int) -> bool:
    """Whether the line immediately above `idx` (0-based) is a comment line."""
    if idx <= 0:
        return False
    return lines[idx - 1].lstrip().startswith("#")


def check_file(path: Path) -> list[tuple[int, str, str]]:
    """Return `(line_no, reason, line_text)` for each invalid `# ty: ignore`."""
    violations: list[tuple[int, str, str]] = []
    lines = path.read_text(encoding="utf-8").splitlines()
    for idx, line in enumerate(lines):
        if not TY_IGNORE_RE.search(line):
            continue
        # Skip pure comment lines that merely mention the directive in prose.
        if line.lstrip().startswith("#"):
            continue
        match = TY_IGNORE_RULE_RE.search(line)
        if not match:
            violations.append(
                (idx + 1, "missing explicit rule name `[<rule>]`", line.strip())
            )
            continue
        if not _has_inline_reason(match.group(2)) and not _has_preceding_comment(
            lines, idx
        ):
            violations.append(
                (
                    idx + 1,
                    "missing reason comment on the line above or inline",
                    line.strip(),
                )
            )
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify `# ty: ignore[...]` comments name a rule and give a reason."
    )
    parser.add_argument("paths", nargs="+", help="Files or directories to scan")
    args = parser.parse_args(argv)

    failed = False
    for py_file in _iter_python_files(args.paths):
        for line_no, reason, content in check_file(py_file):
            failed = True
            print(
                f"{py_file}:{line_no}: Invalid `# ty: ignore` ({reason}).\n"
                f"  Found: {content}",
                file=sys.stderr,
            )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
