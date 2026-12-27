#!/usr/bin/env python3
"""Fail when a branch records more ty errors than the commit it started from.

    uv run python scripts/check_ty_baseline.py --base origin/develop

``uv run ty check`` reports only what ``docs/architecture/ty-baseline.json`` does
not record, and ``uv run ty check --update-baseline`` records new errors as readily
as it drops fixed ones. This check keeps the record from growing:

- Production files (outside ``tests/`` and ``migrations/``) are tracked separately
  from tests and migrations, so deleting or fixing tests cannot mask new production
  baseline entries. Production files may not carry baseline entries at all.
- A branch that changes ``uv.lock`` may add to the record only in files not
  modified by the branch (a new release of ty, stubs, or a typed package can
  report errors in untouched code, but not in code the branch itself edits).
- With ``--check-stale``, verifies that no recorded baseline entries have already
  been fixed without running ``uv run ty check --update-baseline``.
"""

from __future__ import annotations

import argparse
import collections
import json
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = "docs/architecture/ty-baseline.json"
LOCK = "uv.lock"

Counts = collections.Counter[tuple[str, str]]


def is_non_prod(path: str) -> bool:
    """Whether ``path`` is a test or migration file rather than production code."""
    p = Path(path)
    parts = set(p.parts)
    return (
        "tests" in parts
        or "migrations" in parts
        or p.name.startswith("test_")
        or p.name.endswith("_test.py")
    )


def counts(baseline: str) -> Counts:
    """How many errors are recorded, by file and rule."""
    return collections.Counter(
        (file, entry["rule"])
        for file, entries in json.loads(baseline)["files"].items()
        for entry in entries
    )


def _split(c: Counts) -> tuple[Counts, Counts]:
    prod: Counts = collections.Counter()
    non_prod: Counts = collections.Counter()
    for (file, rule), n in c.items():
        if is_non_prod(file):
            non_prod[(file, rule)] = n
        else:
            prod[(file, rule)] = n
    return prod, non_prod


def _format_added(diff: Counts) -> str:
    return "\n".join(
        f"  {file}: {rule} (+{number})" for (file, rule), number in sorted(diff.items())
    )


def verdict(
    before: Counts,
    after: Counts,
    lock_changed: bool,
    modified_files: set[str] | None = None,
) -> tuple[bool, str]:
    """Whether the record may change like this, and what to tell the author."""
    prod_before, non_prod_before = _split(before)
    prod_after, non_prod_after = _split(after)
    summary = (
        f"{after.total()} recorded ty errors "
        f"(prod: {prod_after.total()}, tests/migrations: {non_prod_after.total()}), "
        f"{before.total()} before "
        f"(prod: {prod_before.total()}, tests/migrations: {non_prod_before.total()})."
    )

    if lock_changed:
        # A lockfile change may surface new errors in untouched files, never in
        # files modified by this branch.
        if modified_files:
            touched_added = collections.Counter(
                {k: v for k, v in (after - before).items() if k[0] in modified_files}
            )
            if touched_added:
                return False, (
                    f"{summary}\n\nRecorded in files modified by this branch "
                    f"(not allowed even when {LOCK} changed):\n"
                    f"{_format_added(touched_added)}\n\n"
                    "Fix the new errors instead. See docs/guides/type-checking.md."
                )
        if after.total() > before.total():
            return True, f"{summary} Allowed: {LOCK} changed too."
        return True, summary

    # Production code may not gain baseline entries, even if test/migration
    # errors were reduced in the same branch.
    prod_added = prod_after - prod_before
    if prod_after.total() > prod_before.total() or (
        prod_before.total() == 0 and prod_after.total() > 0
    ):
        return False, (
            f"{summary}\n\nRecorded in production code by this branch:\n"
            f"{_format_added(prod_added)}\n\n"
            "Fix the new errors instead. See docs/guides/type-checking.md."
        )

    if non_prod_after.total() > non_prod_before.total():
        non_prod_added = non_prod_after - non_prod_before
        return False, (
            f"{summary}\n\nRecorded by this branch:\n"
            f"{_format_added(non_prod_added)}\n\n"
            "Fix the new errors instead. See docs/guides/type-checking.md."
        )

    return True, summary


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


def changed_files(base: str) -> set[str]:
    """Files modified between ``base`` and HEAD."""
    res = subprocess.run(
        ["git", "diff", "--name-only", base],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    return {line.strip() for line in res.stdout.splitlines() if line.strip()}


def check_stale(current: Counts) -> tuple[bool, str]:
    """Return False when ``ty check --update-baseline`` would drop stale entries."""
    with tempfile.TemporaryDirectory() as tmpdir:
        tmp_baseline = Path(tmpdir) / "ty-baseline.json"
        shutil.copy2(ROOT / BASELINE, tmp_baseline)
        subprocess.run(
            ["ty", "check", "--baseline", str(tmp_baseline), "--update-baseline"],
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        updated = counts(tmp_baseline.read_text())
    stale = current - updated
    if stale:
        lines = "\n".join(
            f"  {file}: {rule} (-{number})"
            for (file, rule), number in sorted(stale.items())
        )
        return False, (
            f"{stale.total()} stale entries in {BASELINE}:\n{lines}\n\n"
            "Run `uv run ty check --update-baseline` to drop them."
        )
    return True, f"No stale entries in {BASELINE}."


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", required=True, help="the commit to compare with")
    parser.add_argument(
        "--check-stale",
        action="store_true",
        help="also fail (exit 2) when fixed errors are still recorded in the baseline",
    )
    args = parser.parse_args(argv)

    before = show(args.base, BASELINE)
    if before is None:
        print(f"{args.base} has no {BASELINE} yet; nothing to compare with.")
        return 0
    current = counts((ROOT / BASELINE).read_text())
    allowed, message = verdict(
        counts(before),
        current,
        lock_changed=show(args.base, LOCK) != (ROOT / LOCK).read_text(),
        modified_files=changed_files(args.base),
    )
    print(message)
    if not allowed:
        return 1
    if args.check_stale:
        clean, stale_msg = check_stale(current)
        print(stale_msg)
        if not clean:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
