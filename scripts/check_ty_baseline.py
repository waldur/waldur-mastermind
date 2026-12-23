#!/usr/bin/env python3
"""Fail when a branch records more ty errors than the commit it started from.

    uv run python scripts/check_ty_baseline.py --base origin/develop

``uv run ty check`` reports only what ``docs/architecture/ty-baseline.json`` does
not record, and ``uv run ty check --update-baseline`` records new errors as readily
as it drops fixed ones. This check keeps the record from growing.

The total is compared, not each file, so that code may move between files. A
branch that changes ``uv.lock`` may add to the record: a new release of ty, the
stubs or a typed package can report errors in code nobody touched.
"""

from __future__ import annotations

import argparse
import collections
import json
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "docs/architecture/ty-baseline.json"
LOCK = "uv.lock"

Counts = collections.Counter[tuple[str, str]]


def counts(baseline: str) -> Counts:
    """How many errors are recorded, by file and rule."""
    return collections.Counter(
        (file, entry["rule"])
        for file, entries in json.loads(baseline)["files"].items()
        for entry in entries
    )


def verdict(before: Counts, after: Counts, lock_changed: bool) -> tuple[bool, str]:
    """Whether the record may change like this, and what to tell the author."""
    growth = after.total() - before.total()
    summary = f"{after.total()} recorded ty errors, {before.total()} before."
    if growth <= 0:
        return True, summary
    if lock_changed:
        return True, f"{summary} Allowed: {LOCK} changed too."
    added = "\n".join(
        f"  {file}: {rule} (+{number})"
        for (file, rule), number in sorted((after - before).items())
    )
    return False, (
        f"{summary}\n\nRecorded by this branch:\n{added}\n\n"
        "Fix the new errors instead. See docs/guides/type-checking.md."
    )


def show(ref: str, path: str) -> str | None:
    """The file at ``ref``, or None when that commit does not have it."""
    listed = subprocess.run(
        ["git", "ls-tree", "--name-only", ref, "--", path],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    if not listed.stdout.strip():
        return None
    return subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", required=True, help="the commit to compare with")
    args = parser.parse_args(argv)

    before = show(args.base, BASELINE)
    if before is None:
        print(f"{args.base} has no {BASELINE} yet; nothing to compare with.")
        return 0
    allowed, message = verdict(
        counts(before),
        counts((ROOT / BASELINE).read_text()),
        lock_changed=show(args.base, LOCK) != (ROOT / LOCK).read_text(),
    )
    print(message)
    return 0 if allowed else 1


if __name__ == "__main__":
    raise SystemExit(main())
