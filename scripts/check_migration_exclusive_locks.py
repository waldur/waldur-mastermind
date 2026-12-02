#!/usr/bin/env python3
"""Fail when one new migration takes an exclusive lock on two existing tables.

Postgres keeps an ``AccessExclusiveLock`` until the migration transaction
commits. While the previous release is still serving, a query that joins two
of those tables can deadlock with the migration and roll it back on every
retry. Splitting the tables into separate migrations removes the cycle.

The check is AST-only. It does not import Django and it does not open a
database. It looks at migration files added since the merge base, so history
is left alone.

A model created by any new migration in the same diff is not existing: the
old release does not query it, under any name a later new migration gives
it. A rename of an existing model is followed only inside the file that
renames it. Squashes (``replaces``) are skipped. RunPython, AddIndex and
AlterModelOptions are not counted: none of them takes a lock that blocks a
read.

Known gaps:

- The table a foreign key points at. Adding a foreign-key column also locks
  the target table against writes (not reads), in the same statement. That
  can deadlock with a transaction that writes the target and then reads the
  altered table. Splitting the migration cannot prevent it, so the target is
  not counted; the mitigation is a short ``lock_timeout`` with a retry on the
  migrate step, outside this check.
- AlterField counts even when it only changes ``choices``, ``help_text`` or
  ``verbose_name`` and runs no SQL.
- RunSQL is not inspected: a statement in a string can lock a table this
  check cannot see.

``atomic = False`` commits each operation on its own, so two tables there
cannot deadlock this way. Those migrations are still flagged. Using it to
pass this check leaves a half-applied file that is not safe to re-run.

Allow a file that has to lock more than one table with a comment that gives
the reason::

    # migration-lock-allow: one transaction because <why>

Usage::

    uv run python scripts/check_migration_exclusive_locks.py
    uv run python scripts/check_migration_exclusive_locks.py --base <commit>

Exit 0 when nothing new is wrong. Exit 2 when a migration breaks the rule.
Exit 1 when the check itself cannot run.
"""

from __future__ import annotations

import argparse
import ast
import io
import os
import subprocess
import sys
import tokenize
from dataclasses import dataclass, field
from pathlib import Path
from typing import NoReturn

ALLOW_MARKER = "migration-lock-allow:"

# These take ACCESS EXCLUSIVE on the table they name. AddIndex does not: it
# takes SHARE, which a SELECT does not conflict with, so it is not this check.
EXCLUSIVE_OPS = frozenset(
    {
        "AddField",
        "AlterField",
        "RemoveField",
        "RenameField",
        "AddConstraint",
        "RemoveConstraint",
        "RemoveIndex",
        "AlterUniqueTogether",
        "AlterModelTable",
        "DeleteModel",
        "AlterOrderWithRespectTo",
    }
)

# keyword, then the positional index Django accepts for the same value.
MODEL_ARG = {
    "AddField": ("model_name", 0),
    "AlterField": ("model_name", 0),
    "RemoveField": ("model_name", 0),
    "RenameField": ("model_name", 0),
    "AddConstraint": ("model_name", 0),
    "RemoveConstraint": ("model_name", 0),
    "RemoveIndex": ("model_name", 0),
    "AlterUniqueTogether": ("name", 0),
    "AlterModelTable": ("name", 0),
    "DeleteModel": ("name", 0),
    "AlterOrderWithRespectTo": ("name", 0),
    "CreateModel": ("name", 0),
}


@dataclass
class MigrationInfo:
    path: str
    app: str
    squash: bool = False
    created: set[str] = field(default_factory=set)
    renames: list[tuple[str, str]] = field(default_factory=list)
    locked: set[str] = field(default_factory=set)
    allow: str | None = None
    errors: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Violation:
    path: str
    tables: tuple[str, ...]
    message: str


def allow_reason(source: str) -> str | None:
    """Return the justification, ``""`` when the marker has none, or None."""

    found = False
    reason = ""
    try:
        tokens = tokenize.generate_tokens(io.StringIO(source).readline)
    except tokenize.TokenError:
        return None
    for token in tokens:
        if token.type != tokenize.COMMENT or ALLOW_MARKER not in token.string:
            continue
        found = True
        text = token.string.split(ALLOW_MARKER, 1)[1].strip()
        if text and not reason:
            reason = text
    if not found:
        return None
    return reason


def app_label(path: Path) -> str:
    if path.parent.name != "migrations":
        raise ValueError(f"{path} is not inside a migrations package")
    return path.parent.parent.name


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return None


def _string_arg(
    call: ast.Call, keyword: str, position: int
) -> tuple[str | None, str | None]:
    """Return ``(lowercased_value, error)``."""

    node = None
    for kw in call.keywords:
        if kw.arg == keyword:
            node = kw.value
            break
    if node is None and position < len(call.args):
        node = call.args[position]
    if node is None:
        return None, f"missing {keyword}"
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value.lower(), None
    return None, f"{keyword} is not a string literal"


def _list_arg(call: ast.Call, keyword: str, position: int) -> list[ast.expr] | None:
    """Return the list, ``[]`` when omitted, or None when it is not a list."""

    node = None
    for kw in call.keywords:
        if kw.arg == keyword:
            node = kw.value
            break
    if node is None and position < len(call.args):
        node = call.args[position]
    if node is None:
        return []
    if isinstance(node, (ast.List, ast.Tuple)):
        return list(node.elts)
    return None


def _walk_operations(elts: list[ast.expr], info: MigrationInfo) -> None:
    for elt in elts:
        if not isinstance(elt, ast.Call):
            info.errors.append("an operation is not a call")
            continue
        name = _call_name(elt)
        if name is None:
            info.errors.append("an operation call could not be read")
            continue
        if name == "SeparateDatabaseAndState":
            database_ops = _list_arg(elt, "database_operations", 0)
            if database_ops is None:
                info.errors.append(
                    "SeparateDatabaseAndState database_operations is not a list"
                )
                continue
            _walk_operations(database_ops, info)
            continue
        if name == "CreateModel":
            model, error = _string_arg(elt, *MODEL_ARG["CreateModel"])
            if error or model is None:
                info.errors.append(f"CreateModel {error}")
                continue
            info.created.add(model)
            continue
        if name == "RenameModel":
            old, old_error = _string_arg(elt, "old_name", 0)
            new, new_error = _string_arg(elt, "new_name", 1)
            if old_error or new_error or old is None or new is None:
                info.errors.append(
                    f"RenameModel {old_error or new_error or 'is missing a name'}"
                )
                continue
            info.renames.append((old, new))
            continue
        if name not in EXCLUSIVE_OPS:
            continue
        keyword, position = MODEL_ARG[name]
        model, error = _string_arg(elt, keyword, position)
        if error or model is None:
            info.errors.append(f"{name} {error}")
            continue
        info.locked.add(model)


def parse_source(path: Path, source: str) -> MigrationInfo:
    info = MigrationInfo(path=path.as_posix(), app=app_label(path))
    info.allow = allow_reason(source)
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        info.errors.append(f"syntax error: {exc}")
        return info
    for node in tree.body:
        if not isinstance(node, ast.ClassDef):
            continue
        replaces = False
        operations: list[ast.expr] | None = None
        broken = False
        for stmt in node.body:
            targets: list[tuple[str, ast.expr]] = []
            if isinstance(stmt, ast.Assign):
                targets = [
                    (target.id, stmt.value)
                    for target in stmt.targets
                    if isinstance(target, ast.Name)
                ]
            elif (
                isinstance(stmt, ast.AnnAssign)
                and isinstance(stmt.target, ast.Name)
                and stmt.value is not None
            ):
                targets = [(stmt.target.id, stmt.value)]
            for target_name, value in targets:
                if target_name == "replaces":
                    replaces = True
                elif target_name == "operations":
                    if isinstance(value, (ast.List, ast.Tuple)):
                        operations = list(value.elts)
                    else:
                        info.errors.append("operations is not a list")
                        broken = True
        if operations is None and not replaces:
            continue
        info.squash = replaces
        if replaces or broken or operations is None:
            return info
        _walk_operations(operations, info)
        return info
    return info


def parse_migration(path: Path, *, display: Path | None = None) -> MigrationInfo:
    shown = display if display is not None else path
    return parse_source(shown, path.read_text(encoding="utf-8"))


def _canonical(model: str, alias: dict[str, str]) -> str:
    """Follow renames in this file back to the name the table had before them."""

    seen: set[str] = set()
    while model in alias and model not in seen:
        seen.add(model)
        model = alias[model]
    return model


def existing_tables(infos: list[MigrationInfo]) -> dict[str, set[str]]:
    """Map a migration path to the existing tables it locks, as ``app.model``.

    Renames are resolved per file. A model created anywhere in the diff is
    not existing, including under the names it is renamed to later in the
    diff, in this file or a later one.
    """

    created = {
        (info.app, name) for info in infos if not info.squash for name in info.created
    }
    for info in sorted(infos, key=lambda info: info.path):
        if info.squash:
            continue
        for old, new in info.renames:
            if (info.app, old) in created:
                created.add((info.app, new))
    locked: dict[str, set[str]] = {}
    for info in infos:
        if info.squash:
            continue
        alias = {new: old for old, new in info.renames}
        tables: set[str] = set()
        mentioned = set(info.locked)
        mentioned.update(old for old, _new in info.renames)
        for model in mentioned:
            root = _canonical(model, alias)
            if (info.app, root) in created or (info.app, model) in created:
                continue
            tables.add(f"{info.app}.{root}")
        locked[info.path] = tables
    return locked


def collect_violations(infos: list[MigrationInfo]) -> list[Violation]:
    tables_by_path = existing_tables(infos)
    violations: list[Violation] = []
    for info in infos:
        if info.squash:
            continue
        if info.errors:
            detail = "; ".join(info.errors)
            violations.append(
                Violation(
                    info.path,
                    (),
                    f"{info.path} could not be checked: {detail}",
                )
            )
        tables = tuple(sorted(tables_by_path.get(info.path, ())))
        if len(tables) <= 1:
            continue
        if info.allow:
            continue
        if info.allow == "":
            message = (
                f"{info.path} takes an exclusive lock on {len(tables)} existing "
                f"tables ({', '.join(tables)}) and its {ALLOW_MARKER} comment "
                "has no justification."
            )
        else:
            message = (
                f"{info.path} takes an exclusive lock on {len(tables)} existing "
                f"tables: {', '.join(tables)}\n"
                "    The lock is held until the migration commits, so a query "
                "that joins two of them can deadlock with the previous release "
                "still serving.\n"
                "    Split the change, or allow this file with a justification "
                "on its own line:\n"
                f"    # {ALLOW_MARKER} <why these tables have to be locked together>"
            )
        violations.append(Violation(info.path, tables, message))
    return violations


def git(*args: str, cwd: Path | None = None) -> str:
    """Run git and return stdout. Raise RuntimeError when it fails."""

    result = subprocess.run(
        ["git", *args],
        check=False,
        capture_output=True,
        text=True,
        cwd=cwd,
    )
    if result.returncode != 0:
        detail = (result.stderr or result.stdout).strip()
        raise RuntimeError(detail or f"git {' '.join(args)} failed")
    return result.stdout


def resolve_base(explicit: str | None, root: Path) -> str:
    """Commit to diff against.

    ``--base`` wins. In GitLab CI the merge-request base is required, so a
    develop or tag pipeline cannot silently check nothing. Locally, the
    default is the merge base with ``origin/develop``.
    """

    if explicit:
        return explicit
    if os.environ.get("GITLAB_CI"):
        base = os.environ.get("CI_MERGE_REQUEST_DIFF_BASE_SHA", "")
        if not base:
            raise RuntimeError(
                "CI_MERGE_REQUEST_DIFF_BASE_SHA is not set. "
                "This check runs on merge request pipelines."
            )
        return base
    for ref in ("origin/develop", "develop"):
        try:
            return git("merge-base", "HEAD", ref, cwd=root).strip()
        except RuntimeError:
            continue
    raise RuntimeError("No merge base with origin/develop or develop.")


def added_migration_paths(base: str, root: Path) -> list[Path]:
    output = git(
        "diff",
        "--name-only",
        "--no-renames",
        "--diff-filter=A",
        base,
        "HEAD",
        "--",
        "src",
        cwd=root,
    )
    paths: list[Path] = []
    for line in output.splitlines():
        path = Path(line.strip())
        if path.name == "__init__.py" or path.suffix != ".py":
            continue
        if path.parent.name != "migrations":
            continue
        paths.append(path)
    return paths


def check(base: str | None = None, root: Path | None = None) -> list[Violation]:
    resolved_root = root or Path(git("rev-parse", "--show-toplevel").strip())
    resolved_base = resolve_base(base, resolved_root)
    paths = added_migration_paths(resolved_base, resolved_root)
    infos = [
        parse_migration(resolved_root / path, display=path)
        for path in paths
        if (resolved_root / path).is_file()
    ]
    violations = collect_violations(infos)
    if violations:
        return violations
    print(f"Checked {len(paths)} new migration(s) since {resolved_base}.")
    return []


class _ArgumentParser(argparse.ArgumentParser):
    """Raise on a usage error: argparse's own exit 2 is the violation code."""

    def error(self, message: str) -> NoReturn:
        raise ValueError(message)


def main(argv: list[str] | None = None) -> int:
    parser = _ArgumentParser(description=__doc__)
    parser.add_argument(
        "--base",
        help="Commit to compare against. Defaults to the merge request base "
        "in CI, or the merge base with origin/develop locally.",
    )
    parser.add_argument(
        "--root",
        type=Path,
        help="Repository to inspect. Defaults to the git toplevel.",
    )
    try:
        args = parser.parse_args(argv)
        violations = check(args.base, args.root)
    except (RuntimeError, ValueError) as exc:
        print(exc, file=sys.stderr)
        return 1
    if not violations:
        return 0
    for violation in violations:
        print(violation.message)
    return 2


if __name__ == "__main__":
    sys.exit(main())
