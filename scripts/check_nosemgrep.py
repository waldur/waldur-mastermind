#!/usr/bin/env python3
"""Enforce structured `# nosemgrep` suppression comments.

Every `# nosemgrep` comment in production Python code must specify:
1. One or more explicit rule IDs (`semgrep.<rule-id>`),
2. A short justification after `--`, and
3. A tracking issue reference (`[#<issue>]`).

Example:
    # nosemgrep: semgrep.unsafe-yaml-load -- NoAliasSafeLoader subclasses yaml.SafeLoader [#1696]
"""

import argparse
import re
import sys
from pathlib import Path

NOSEMGREP_MENTION_RE = re.compile(r"#\s*nosemgrep\b", re.IGNORECASE)
VALID_NOSEMGREP_RE = re.compile(
    r"#\s*nosemgrep:\s*[a-zA-Z0-9._-]+(?:\s*,\s*[a-zA-Z0-9._-]+)*\s+--\s+\S.*\[#\d+\]"
)
EXCLUDED_PARTS = frozenset({"tests", "migrations"})


def _is_excluded(path: Path) -> bool:
    return bool(EXCLUDED_PARTS.intersection(path.parts))


def _iter_python_files(paths: list[str]):
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            for py_file in sorted(path.rglob("*.py")):
                if not _is_excluded(py_file):
                    yield py_file
        elif path.is_file() and path.suffix == ".py" and not _is_excluded(path):
            yield path


def check_file(path: Path) -> list[tuple[int, str]]:
    violations: list[tuple[int, str]] = []
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if NOSEMGREP_MENTION_RE.search(line) and not VALID_NOSEMGREP_RE.search(line):
            violations.append((line_no, line.strip()))
    return violations


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Verify `# nosemgrep` comments include rule ID, reason, and [#issue]."
    )
    parser.add_argument("paths", nargs="+", help="Files or directories to scan")
    args = parser.parse_args(argv)

    failed = False
    for py_file in _iter_python_files(args.paths):
        for line_no, content in check_file(py_file):
            failed = True
            print(
                f"{py_file}:{line_no}: Invalid `# nosemgrep` comment. "
                "Expected `# nosemgrep: <rule-id> -- <reason> [#<issue>]`.\n"
                f"  Found: {content}",
                file=sys.stderr,
            )
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
