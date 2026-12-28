#!/usr/bin/env python3
"""Check the enum rules of Semgrep against the violations already recorded (#1823).

    alias enums="uv run --no-project --with semgrep==1.189.0 python scripts/check_enum_baseline.py"
    enums            # check src/, as CI does
    enums FILE ...   # check some files, as the pre-commit hook does
    enums --write    # record the violations that were fixed

``semgrep/enums.yaml`` reports classes that list ``CHOICES`` by hand, and literal
lists and constants passed as ``choices=``. Those that predate the rules, and the
few constants that are not a set of ours (ISO countries), are recorded in
``docs/architecture/enum-baseline.json``, by file and by name: ``Order.States``
for a class, ``OrderSerializer.kind`` for a field. No line numbers and no
values, so adding a member to a recorded class does not trip the check.

A violation that is not recorded fails the check, and so does a recorded one
that is gone: left in, it would let the same name be added back. ``--write``
only removes entries; a new one is recorded only with ``--write --accept-new``,
so that growing the baseline is a deliberate step a reviewer sees. After moving
or renaming a file or a class, use that.
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "semgrep" / "enums.yaml"
DEFAULT_BASELINE = ROOT / "docs" / "architecture" / "enum-baseline.json"

NODE_TYPES = {
    "literal-choices": ast.Call,
    "named-choices": ast.Call,
    "plain-choices-class": ast.ClassDef,
}

Baseline = dict[str, dict[str, list[str]]]


@dataclass(frozen=True, order=True)
class Violation:
    file: str
    line: int
    rule: str
    name: str

    @property
    def key(self) -> tuple[str, str, str]:
        return self.rule, self.file, self.name

    def __str__(self) -> str:
        return f"{self.file}:{self.line}: {self.rule}: {self.name}"


def _target(node: ast.AST) -> str | None:
    if isinstance(node, ast.Assign) and len(node.targets) == 1:
        return ast.unparse(node.targets[0])
    if isinstance(node, ast.AnnAssign):
        return ast.unparse(node.target)
    return None


def named_nodes(tree: ast.AST, scope: tuple[str, ...] = ()):
    """Every class and call, with the dotted name of the place it is in."""
    for node in ast.iter_child_nodes(tree):
        inner = scope
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            inner = (*scope, node.name)
        elif target := _target(node):
            inner = (*scope, target)
        if isinstance(node, ast.ClassDef | ast.Call):
            yield node, ".".join(inner) or "<module>"
        yield from named_nodes(node, inner)


def name_of(source: str, rule: str, start: int, end: int) -> str:
    """The name of the violation Semgrep reports on lines ``start``-``end``."""
    found = [
        name
        for node, name in named_nodes(ast.parse(source))
        if isinstance(node, NODE_TYPES[rule])
        and node.lineno == start
        and node.end_lineno == end
    ]
    if not found:
        raise LookupError(f"no {rule} on lines {start}-{end}")
    # Calls nested on the same lines are all in the same place.
    return found[0]


def violations_of(report: dict, root: Path = ROOT) -> list[Violation]:
    found = []
    for result in report["results"]:
        rule = result["check_id"].rpartition(".")[2]
        file = Path(result["path"])
        source = (root / file).read_text(encoding="utf-8")
        start, end = result["start"]["line"], result["end"]["line"]
        name = name_of(source, rule, start, end)
        found.append(Violation(file.as_posix(), start, rule, name))
    return sorted(found)


def unscanned(report: dict) -> list[str]:
    """The files a rule gave up on, whose violations would look fixed."""
    return sorted(
        {str(e.get("path")) for e in report["errors"] if e["type"] == "Timeout"}
    )


def scan(paths: list[str]) -> list[Violation]:
    command = ["semgrep", "scan", "--config", str(RULES.relative_to(ROOT))]
    command += ["--max-target-bytes", "5000000", "--metrics=off", "--no-git-ignore"]
    # Without a limit: on a busy machine the largest files exceed the default five
    # seconds, and Semgrep then skips them, still exiting 0.
    command += ["--timeout", "0"]
    result = subprocess.run(
        [*command, "--json", "--quiet", *paths],
        cwd=ROOT,
        stdout=subprocess.PIPE,
        text=True,
        check=False,
    )
    if result.returncode:
        raise SystemExit(f"semgrep failed with exit code {result.returncode}")
    report = json.loads(result.stdout)
    if skipped := unscanned(report):
        raise SystemExit("semgrep did not finish: " + ", ".join(skipped))
    return violations_of(report)


def within(file: str, paths: list[str]) -> bool:
    return any(Path(file).is_relative_to(path) for path in paths)


@dataclass
class Comparison:
    new: list[Violation] = field(default_factory=list)
    fixed: list[tuple[str, str, str]] = field(default_factory=list)


def _entries(baseline: Baseline) -> list[tuple[str, str, str]]:
    return [
        (rule, file, name)
        for rule, files in baseline.items()
        for file, names in files.items()
        for name in names
    ]


def compare(
    violations: list[Violation], baseline: Baseline, paths: list[str]
) -> Comparison:
    """New violations, and recorded ones in ``paths`` that are gone."""
    recorded = collections.Counter(
        entry for entry in _entries(baseline) if within(entry[1], paths)
    )
    result = Comparison()
    for violation in violations:
        if recorded[violation.key] > 0:
            recorded[violation.key] -= 1
        else:
            result.new.append(violation)
    result.fixed = sorted(recorded.elements())
    return result


def updated(baseline: Baseline, result: Comparison, accept_new: bool) -> Baseline:
    entries = collections.Counter(_entries(baseline))
    entries.subtract(result.fixed)
    if accept_new:
        entries.update(violation.key for violation in result.new)
    record: Baseline = {rule: {} for rule in sorted(NODE_TYPES)}
    for rule, file, name in sorted(entries.elements()):
        record[rule].setdefault(file, []).append(name)
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("paths", nargs="*", default=["src"])
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    parser.add_argument(
        "--write",
        action="store_true",
        help="drop the violations that were fixed from the baseline",
    )
    parser.add_argument(
        "--accept-new",
        action="store_true",
        help="with --write, also record new violations in the baseline",
    )
    args = parser.parse_args(argv)
    if args.accept_new and not args.write:
        parser.error("--accept-new needs --write")

    baseline = json.loads(args.baseline.read_text()) if args.baseline.exists() else {}
    violations = scan(args.paths)
    result = compare(violations, baseline, args.paths)

    if args.write:
        record = updated(baseline, result, args.accept_new)
        args.baseline.write_text(json.dumps(record, indent=2) + "\n")
        print(f"Dropped {len(result.fixed)} fixed violations.")
        if args.accept_new:
            print(f"Recorded {len(result.new)} new violations.")
            return 0
        result.fixed = []

    if result.new:
        print("Enums that do not follow the standard:\n")
        for violation in result.new:
            print(f"  {violation}")
        print(
            "\nDefine the values as models.TextChoices in the app's enums.py and use"
            '\nits .choices. See "Enums" in CLAUDE.md.'
        )
    if result.fixed:
        print("Recorded violations that are gone:\n")
        for rule, file, name in result.fixed:
            print(f"  {file}: {rule}: {name}")
        print(
            "\nRecord it: scripts/check_enum_baseline.py --write (see its docstring)."
        )
    if result.new or result.fixed:
        return 1
    print(f"{len(violations)} known violations, none new.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
