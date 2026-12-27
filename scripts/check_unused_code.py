#!/usr/bin/env python3
"""Find functions, classes, methods and module constants nothing refers to.

    uv run python scripts/check_unused_code.py            # report
    uv run python scripts/check_unused_code.py --check    # CI
    uv run python scripts/check_unused_code.py --write    # record removals

A definition in ``src/`` is reported when its name appears nowhere else in the
repository: not in Python code (tests and migrations included), string
constants, templates, or configuration. Comments, docstrings and Markdown do
not count as uses, and neither does a definition's use of its own name.

Much of a Django project is reached by other means than its name, so these are
not reported:

- a definition with a decorator that is not known to be passive, because the
  decorator may register it (``@action``, ``@register.filter``, ``@receiver``);
- a name the code builds at run time: ``getattr(handlers, f"{kind}_handler")``
  or a route's ``as_view({"get": f"{action}_detail"})``;
- ``get_<field>`` in a file that names ``<field>``, as serializers do;
- a subclass of a class that collects its subclasses, through
  ``__subclasses__()``, ``__init_subclass__`` or a metaclass;
- a Celery task whose registered name is used, in a beat schedule say;
- a method that overrides one of a class from outside this repository, which
  is what calls it. The class is imported to find out, so this step needs the
  project's environment and only runs for the methods still in question.

A definition that only tests refer to is reported too, apart from the rest: a
test does not make code needed. ``tests/`` directories, ``conftest.py``,
``testing.py`` and test settings count as tests.

The match is by name alone, which misses a definition that shares its name with
a used one. So for the functions and classes of a module whose name is defined
more than once, ty's language server is asked which of them the uses are of.
Methods are left out: frameworks call too many of them. So are the modules of a
package whose ``__getattr__`` forwards to them, which ty does not follow. A report is a candidate for a person to look at, never something
to delete unseen.

``docs/architecture/unused-code.json`` holds three sections. ``allowed`` maps a
definition that must stay to the reason, and is edited by hand. ``baseline``
and ``tests_only`` list the ones found when each check was added, used nowhere
and by tests only. ``--check`` exits 1 on a definition in none of them. It exits 2 when the only problem is an entry that is
used or gone, which CI shows as a warning: another merge request may have
caused it. Rerun with ``--write`` to drop such entries. ``--write`` only
removes entries; ``--accept-new`` also records new ones, so that growing the
baseline is a deliberate step a reviewer sees.
"""

from __future__ import annotations

import argparse
import ast
import collections
import dataclasses
import functools
import gc
import importlib
import json
import os
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ty_references import Location, find_references

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RECORD = ROOT / "docs" / "architecture" / "unused-code.json"

WORD = re.compile(r"\w+")

# Text that mentions code without using it, this check's own record and tests,
# and recorded data, which is large.
NOT_A_USE = re.compile(
    r"\.(md|lock|po|mo|pdf|svg)$|^docs/|(^|/)tests/.*\.json$"
    r"|(^|/)(test_)?check_unused_code\.py$",
)

# Tests and what only supports them. A use here does not make code needed.
TEST_CODE = re.compile(r"(^|/)tests/|(^|/)(conftest|testing|test_settings\w*)\.py$")

# Decorators that leave a function reachable by its name only. Any other
# decorator may register what it decorates, so it counts as a use.
PASSIVE_DECORATORS = {
    "abstractmethod",
    "atomic",
    "cache",
    "cached_property",
    "classmethod",
    "contextmanager",
    "dataclass",
    "deconstructible",
    "extend_schema",
    "extend_schema_field",
    "extend_schema_serializer",
    "lru_cache",
    "override",
    "property",
    "reraise_exceptions",
    "setter",
    "shared_task",
    "staticmethod",
    "total_ordering",
    "transition",
    "wraps",
}

# Collected by a library, by base class name.
COLLECTED_BY_LIBRARIES = {
    "AppConfig",
    "BaseCommand",
    "OpenApiAuthenticationExtension",
    "OpenApiSerializerExtension",
    "OpenApiSerializerFieldExtension",
    "OpenApiViewExtension",
    "SessionScheme",
    "TokenScheme",
}

# This metaclass names tasks for Celery. It does not make a task used.
NOT_COLLECTING = {"TaskType"}

# Called by Django and DRF under a name built from a field's.
FIELD_HOOK = re.compile(r"^(validate|clean)_\w+$")

# Called by Django on any class that has them.
DUCK_TYPED = {
    "get_email_field_name",
    "get_session_auth_hash",
    "has_module_perms",
    "has_perm",
    "process_exception",
    "process_request",
    "process_response",
    "process_template_response",
    "process_view",
    "route_for_task",  # by Celery
}

# Read by Django from any module that defines them.
MODULE_HOOKS = {"app_name", "application", "register", "urlpatterns"}

# Settings are read by Django, Celery and other libraries.
SETTINGS = re.compile(r"^src/waldur_core/server/")

FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
DEFINITIONS = (*FUNCTIONS, ast.ClassDef)

# The uses of each definition, given by the position of its name.
References = Callable[[Iterable[Location]], dict[Location, list[Location]]]


@dataclass(frozen=True)
class Definition:
    path: str
    line: int
    kind: str  # function, class, method or constant
    qualname: str
    # Whether tests refer to it. Nothing else does.
    tests_only: bool = False
    end_line: int = 0
    column: int = 0  # of the name, from 0

    @property
    def key(self) -> str:
        return f"{self.path}::{self.qualname}"

    @property
    def name(self) -> str:
        return self.qualname.rpartition(".")[2]

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.kind} {self.qualname}"


@dataclass
class Module:
    path: str
    tree: ast.Module
    uses: collections.Counter[str]
    strings: set[str]
    # Names assigned anywhere in the file, class attributes included.
    assigned: set[str]

    @property
    def dotted(self) -> str:
        """The name the module is imported by."""
        path = self.path.removeprefix("src/").removesuffix(".py")
        return path.replace("/", ".").removesuffix(".__init__")

    def names_field(self, name: str) -> bool:
        """Whether the file names a serializer field, as an attribute or a string."""
        return name in self.strings or name in self.assigned


@dataclass
class Corpus:
    """What the files say: the uses in them, and the ways around a name."""

    modules: list[Module] = field(default_factory=list)
    uses: collections.Counter[str] = field(default_factory=collections.Counter)
    # Dotted strings, such as mock.patch targets.
    dotted: set[str] = field(default_factory=set)
    strings: collections.Counter[str] = field(default_factory=collections.Counter)
    # Regular expressions of the names the code builds at run time.
    built_names: set[str] = field(default_factory=set)
    collecting: set[str] = field(default_factory=set)
    # "module.name" of what is imported under another name.
    renamed: set[str] = field(default_factory=set)
    bases: dict[str, set[str]] = field(
        default_factory=lambda: collections.defaultdict(set)
    )

    def add_uses(self, other: Corpus) -> Corpus:
        """This corpus with the uses of ``other`` counted too."""
        return dataclasses.replace(
            self,
            uses=self.uses + other.uses,
            dotted=self.dotted | other.dotted,
            strings=self.strings + other.strings,
            renamed=self.renamed | other.renamed,
        )

    def is_collected(self, name: str) -> bool:
        """Whether a class descends from one that collects its subclasses."""
        return self.is_collecting(self.bases.get(name, ()))

    def is_collecting(self, bases: Iterable[str]) -> bool:
        """Whether one of the classes, or one they descend from, collects."""
        seen: set[str] = set()
        stack = list(bases)
        while stack:
            base = stack.pop()
            if base in seen:
                continue
            seen.add(base)
            if base in self.collecting or base in COLLECTED_BY_LIBRARIES:
                return True
            stack.extend(self.bases.get(base, ()))
        return False


def last_name(node: ast.AST) -> str:
    """``c`` for ``a.b.c``, ``a.b.c(...)`` and ``a.b.c[...]``."""
    while isinstance(node, ast.Call | ast.Subscript):
        node = node.func if isinstance(node, ast.Call) else node.value
    if isinstance(node, ast.Attribute):
        return node.attr
    return node.id if isinstance(node, ast.Name) else ""


def is_reportable(path: str) -> bool:
    """Whether definitions of this file are checked, not only its uses."""
    return (
        path.startswith("src/")
        and path.endswith(".py")
        and not TEST_CODE.search(path)
        and "/migrations/" not in path
    )


def docstrings(nodes: list[ast.AST]) -> set[int]:
    return {
        id(node.value)
        for node in nodes
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant)
    }


def uses_in(nodes: list[ast.AST]) -> Iterator[str]:
    skipped = docstrings(nodes)
    for node in nodes:
        if isinstance(node, ast.Name):
            if not isinstance(node.ctx, ast.Store):
                yield node.id
        elif isinstance(node, ast.Attribute):
            yield node.attr
        elif isinstance(node, ast.alias):
            yield from WORD.findall(node.name)
        elif isinstance(node, ast.keyword) and node.arg:
            yield node.arg
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in skipped
        ):
            yield from WORD.findall(node.value)


def name_pattern(node: ast.AST) -> str | None:
    """The regular expression of a name built from literals and variables."""
    if isinstance(node, ast.JoinedStr):
        parts = [v.value if isinstance(v, ast.Constant) else None for v in node.values]
    elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        parts = [
            side.value if isinstance(side, ast.Constant) else None
            for side in (node.left, node.right)
        ]
    else:
        return None
    literal = "".join(p for p in parts if isinstance(p, str))
    # A shorter literal would match too much to say anything.
    if len(literal.strip("_")) < 3 or not WORD.fullmatch(literal):
        return None
    return "".join(re.escape(p) if isinstance(p, str) else r"\w+" for p in parts)


def built_names(nodes: list[ast.AST]) -> Iterator[str]:
    """Patterns of the names given to ``getattr``, ``hasattr`` and ``as_view``."""
    assigned: dict[str, list[ast.AST]] = collections.defaultdict(list)
    lookups = []
    for node in nodes:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned[target.id].append(node.value)
        elif (
            isinstance(node, ast.Call)
            and last_name(node.func) in ("getattr", "hasattr")
            and len(node.args) > 1
        ):
            lookups.append(node.args[1])
        elif isinstance(node, ast.Call) and last_name(node.func) == "as_view":
            # A router's {"get": f"{action}_detail"}.
            for actions in node.args:
                if isinstance(actions, ast.Dict):
                    lookups.extend(actions.values)
    for name in lookups:
        # The name may be put in a variable first.
        values = assigned[name.id] if isinstance(name, ast.Name) else [name]
        for value in values:
            if pattern := name_pattern(value):
                yield pattern


def renamed_imports(nodes: list[ast.AST]) -> Iterator[str]:
    """``b.c`` for ``from a.b import c as d``."""
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module:
            for alias in node.names:
                if alias.asname and alias.asname != alias.name:
                    yield f"{node.module.rpartition('.')[2]}.{alias.name}"


def collecting_classes(nodes: list[ast.AST]) -> Iterator[str]:
    for node in nodes:
        if isinstance(node, ast.Call):
            name = last_name(node.func)
            if name == "__subclasses__" and isinstance(node.func, ast.Attribute):
                yield last_name(node.func.value)
            elif name == "get_all_subclasses" and node.args:
                yield last_name(node.args[0])
        elif isinstance(node, ast.ClassDef):
            if any(
                k.arg == "metaclass" and last_name(k.value) not in NOT_COLLECTING
                for k in node.keywords
            ):
                yield node.name
            for item in ast.walk(node):
                if isinstance(item, FUNCTIONS) and item.name == "__init_subclass__":
                    yield node.name
                if (
                    isinstance(item, ast.Attribute)
                    and item.attr == "__subclasses__"
                    and last_name(item.value) == "cls"
                ):
                    yield node.name


def build_corpus(files: Iterable[tuple[str, str]]) -> Corpus:
    corpus = Corpus()
    for path, text in files:
        if NOT_A_USE.search(path):
            continue
        if not path.endswith(".py"):
            corpus.uses.update(WORD.findall(text))
            continue
        try:
            tree = ast.parse(text)
        except SyntaxError:
            # A template of a Python file, say.
            corpus.uses.update(WORD.findall(text))
            continue
        nodes = list(ast.walk(tree))
        module = Module(
            path,
            tree,
            collections.Counter(uses_in(nodes)),
            {
                n.value
                for n in nodes
                if isinstance(n, ast.Constant) and isinstance(n.value, str)
            },
            {
                n.id
                for n in nodes
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
            },
        )
        # Syntax trees are large: keep only those searched for definitions.
        if is_reportable(path):
            corpus.modules.append(module)
        corpus.uses.update(module.uses)
        corpus.strings.update(module.strings)
        corpus.dotted.update(s for s in module.strings if "." in s)
        corpus.built_names.update(built_names(nodes))
        corpus.collecting.update(collecting_classes(nodes))
        corpus.renamed.update(renamed_imports(nodes))
        for node in nodes:
            if isinstance(node, ast.ClassDef):
                corpus.bases[node.name].update(last_name(b) for b in node.bases)
    corpus.collecting -= {"", "cls"}
    return corpus


def registered_task_name(node: ast.AST) -> str | None:
    """The name Celery knows a task by, if the code states it."""
    if isinstance(node, ast.ClassDef):
        for item in node.body:
            if (
                isinstance(item, ast.Assign)
                and last_name(item.targets[0]) == "name"
                and isinstance(item.value, ast.Constant)
                and isinstance(item.value.value, str)
            ):
                return item.value.value
    for decorator in getattr(node, "decorator_list", ()):
        if isinstance(decorator, ast.Call) and last_name(decorator) == "shared_task":
            for keyword in decorator.keywords:
                if (
                    keyword.arg == "name"
                    and isinstance(keyword.value, ast.Constant)
                    and isinstance(keyword.value.value, str)
                ):
                    return keyword.value.value
    return None


def has_computed_task_name(node: ast.AST) -> bool:
    """Whether a Celery task's name is not written out where it is defined."""
    return any(
        isinstance(decorator, ast.Call)
        and last_name(decorator) == "shared_task"
        and any(
            keyword.arg == "name" and not isinstance(keyword.value, ast.Constant)
            for keyword in decorator.keywords
        )
        for decorator in getattr(node, "decorator_list", ())
    )


def forwards_attributes(module: Module) -> bool:
    """Whether a package looks its attributes up in its modules when asked."""
    return module.path.endswith("/__init__.py") and any(
        isinstance(node, ast.FunctionDef)
        and node.name == "__getattr__"
        and any(
            isinstance(item, ast.Call) and last_name(item.func) == "getattr"
            for item in ast.walk(node)
        )
        for node in module.tree.body
    )


def is_registered(node: ast.AST) -> bool:
    return any(
        last_name(d) not in PASSIVE_DECORATORS
        for d in getattr(node, "decorator_list", ())
    )


def is_used_module_name(name: str, module: Module, corpus: Corpus) -> bool:
    """Whether a name every module may define, such as ``logger``, is used here."""
    return module.uses[name] > 0 or f"{module.dotted}.{name}" in corpus.dotted


def unused_in(
    module: Module, corpus: Corpus, built: re.Pattern
) -> Iterator[Definition]:
    def is_unused(name: str, node: ast.AST) -> bool:
        if name.startswith("__") and name.endswith("__"):
            return False
        if corpus.uses[name] > module.uses[name] or built.fullmatch(name):
            return False
        # A recursive function does not keep itself alive.
        if module.uses[name] > sum(
            1 for use in uses_in(list(ast.walk(node))) if use == name
        ):
            return False
        # The name is stated once where the task is defined.
        task = registered_task_name(node)
        return not (task and corpus.strings[task] > 1)

    def visit(body: list[ast.stmt], owner: str) -> Iterator[Definition]:
        for node in body:
            if isinstance(node, ast.If | ast.Try):
                yield from visit(node.body, owner)
            elif isinstance(node, DEFINITIONS):
                qualname = f"{owner}{node.name}"
                is_class = isinstance(node, ast.ClassDef)
                if is_class:
                    kind = "class"
                    exempt = corpus.is_collected(node.name)
                elif owner:
                    kind = "method"
                    exempt = (
                        node.name in DUCK_TYPED
                        or bool(FIELD_HOOK.match(node.name))
                        or (
                            node.name.startswith("get_")
                            and module.names_field(node.name.removeprefix("get_"))
                        )
                    )
                else:
                    kind = "function"
                    exempt = False
                if not (exempt or is_registered(node)) and is_unused(node.name, node):
                    yield Definition(module.path, node.lineno, kind, qualname)
                    continue  # What is inside goes with it.
                if is_class:
                    yield from visit(node.body, f"{qualname}.")
            elif not owner and isinstance(node, ast.Assign | ast.AnnAssign):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                for target in targets:
                    if not isinstance(target, ast.Name) or target.id in MODULE_HOOKS:
                        continue
                    if SETTINGS.match(module.path) and target.id.isupper():
                        continue
                    if target.id == "logger":
                        unused = not is_used_module_name("logger", module, corpus)
                    else:
                        unused = is_unused(target.id, node)
                    if unused:
                        yield Definition(
                            module.path, node.lineno, "constant", target.id
                        )

    yield from visit(module.tree.body, "")


def shares_name_in(
    module: Module, corpus: Corpus, built: re.Pattern, shared: set[str]
) -> Iterator[Definition]:
    """Module-level functions and classes whose name another definition has too."""
    lines: list[str] | None = None

    def visit(body: list[ast.stmt]) -> Iterator[Definition]:
        nonlocal lines
        for node in body:
            if isinstance(node, ast.If | ast.Try):
                yield from visit(node.body)
            elif isinstance(node, DEFINITIONS) and node.name in shared:
                task = registered_task_name(node)
                if (
                    (node.name.startswith("__") and node.name.endswith("__"))
                    or is_registered(node)
                    or has_computed_task_name(node)
                    or built.fullmatch(node.name)
                    or (task and corpus.strings[task] > 1)
                    or f"{module.dotted}.{node.name}" in corpus.dotted
                    # ty does not follow an import that renames.
                    or f"{module.dotted.rpartition('.')[2]}.{node.name}"
                    in corpus.renamed
                ):
                    continue
                if isinstance(node, ast.ClassDef):
                    # By its own bases: is_collected() goes by the name, which
                    # another class has too.
                    if corpus.is_collecting(last_name(b) for b in node.bases):
                        continue
                    # Django finds a command by the path of its file.
                    if node.name == "Command" and "/management/" in module.path:
                        continue
                    kind, keyword = "class", "class "
                else:
                    kind, keyword = "function", "def "
                    if isinstance(node, ast.AsyncFunctionDef):
                        keyword = "async def "
                yield Definition(
                    module.path,
                    node.lineno,
                    kind,
                    node.name,
                    end_line=node.end_lineno or node.lineno,
                    column=node.col_offset + len(keyword),
                )

    yield from visit(module.tree.body)


def find_hidden_by_name(
    corpus: Corpus, built: re.Pattern, reported: set[str], references: References
) -> Iterator[Definition]:
    """Unused definitions that a match by name takes for used.

    ``references`` tells which of the definitions that share a name a use is of.
    """
    names = collections.Counter(
        node.name
        for module in corpus.modules
        for node in ast.walk(module.tree)
        if isinstance(node, DEFINITIONS)
    )
    shared = {name for name, count in names.items() if count > 1}
    # ty does not see the uses that go through such a package.
    forwarding = {
        str(Path(module.path).parent)
        for module in corpus.modules
        if forwards_attributes(module)
    }
    asked = {
        Location(d.path, d.line, d.column): d
        for module in corpus.modules
        if str(Path(module.path).parent) not in forwarding
        for d in shares_name_in(module, corpus, built, shared)
        if d.key not in reported
    }
    if not asked:
        return
    found = references(asked)
    unused = []
    for location, definition in asked.items():
        # A recursive function does not keep itself alive.
        uses = [
            use
            for use in found[location]
            if use.path != definition.path
            or not definition.line <= use.line <= definition.end_line
        ]
        if not uses:
            unused.append(definition)
        elif all(TEST_CODE.search(use.path) for use in uses):
            unused.append(dataclasses.replace(definition, tests_only=True))
    if len(unused) > max(10, len(asked) / 4):
        # Not that much code is unused. ty answers "no references" also when it
        # reads the modules from somewhere else.
        raise SystemExit(
            f"ty found no use of {len(unused)} definitions out of {len(asked)}:"
            " it does not see this checkout's modules."
        )
    yield from unused


def overrides_library(definition: Definition) -> bool:
    """Whether a method overrides one of a class from outside this repository."""
    dotted = definition.path.removeprefix("src/").removesuffix(".py")
    dotted = dotted.replace("/", ".").removesuffix(".__init__")
    target = importlib.import_module(dotted)
    *owners, name = definition.qualname.split(".")
    for owner in owners:
        target = getattr(target, owner)
    # A mixin's method may override one of a class it is mixed into.
    family = [target]
    for cls in family:
        family.extend(cls.__subclasses__())
    return any(
        name in vars(base)
        for cls in family
        for base in cls.__mro__
        if not base.__module__.startswith("waldur_")
    )


def find_unused(
    files: Iterable[tuple[str, str]],
    is_override: Callable[[Definition], bool] = overrides_library,
    references: References | None = None,
) -> list[Definition]:
    code, tests = [], []
    for path, text in files:
        (tests if TEST_CODE.search(path) else code).append((path, text))
    corpus = build_corpus(code)
    built = re.compile("|".join(sorted(corpus.built_names)) or r"(?!)")

    def scan(corpus: Corpus) -> dict[str, Definition]:
        return {
            definition.key: definition
            for module in corpus.modules
            for definition in unused_in(module, corpus, built)
        }

    everything = corpus.add_uses(build_corpus(tests))
    unused = scan(everything)
    without_tests = scan(corpus)
    found = [
        *unused.values(),
        *(
            dataclasses.replace(definition, tests_only=True)
            for key, definition in without_tests.items()
            if key not in unused
        ),
    ]
    if references:
        reported = {d.key for d in found}
        # A test may be what renames, and it would break without the definition.
        with_tests = dataclasses.replace(corpus, renamed=everything.renamed)
        found.extend(find_hidden_by_name(with_tests, built, reported, references))
    return sorted(
        (d for d in found if d.kind != "method" or not is_override(d)),
        key=lambda d: (d.path, d.line),
    )


def repository_files(root: Path = ROOT) -> Iterator[tuple[str, str]]:
    listed = subprocess.run(
        ["git", "ls-files", "-z"], cwd=root, check=True, capture_output=True, text=True
    )
    for path in listed.stdout.split("\0"):
        file = root / path
        if path and file.is_file():
            try:
                yield path, file.read_text()
            except UnicodeDecodeError:
                continue


@dataclass
class Comparison:
    # Definitions in no section of the record.
    new: list[Definition]
    stale: list[str]
    moved: list[Definition]


def compare(found: list[Definition], record: dict) -> Comparison:
    baseline = {*record["baseline"], *record["tests_only"]}
    recorded = {*record["allowed"], *baseline}
    stale = sorted(recorded - {d.key for d in found})
    new = [d for d in found if d.key not in recorded]
    # Moving code to another file neither adds unused code nor removes it.
    left = collections.Counter(
        key.partition("::")[2] for key in stale if key in baseline
    )
    moved = []
    for definition in new:
        if left[definition.qualname]:
            left[definition.qualname] -= 1
            moved.append(definition)
    return Comparison([d for d in new if d not in moved], stale, moved)


def load_record(path: Path) -> dict:
    record = json.loads(path.read_text()) if path.exists() else {}
    record = {"allowed": {}, "baseline": [], "tests_only": [], **record}
    for key, reason in record["allowed"].items():
        if not isinstance(reason, str) or not reason.strip():
            raise SystemExit(f"{path}: {key} is allowed without a reason.")
    return record


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--record", type=Path, default=DEFAULT_RECORD)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check",
        action="store_true",
        help="fail on new unused code, warn on a stale record",
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="drop what is used or gone from the record",
    )
    parser.add_argument(
        "--accept-new",
        action="store_true",
        help="with --write, also add new unused code to the baseline",
    )
    args = parser.parse_args(argv)
    if args.accept_new and not args.write:
        parser.error("--accept-new needs --write")

    record = load_record(args.record)
    # The syntax trees are millions of objects that live until the end.
    # Collecting garbage among them doubles the run time and frees nothing.
    gc.disable()

    sys.path.insert(0, str(ROOT / "src"))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "waldur_core.server.base_settings")
    import django

    django.setup()
    found = find_unused(
        repository_files(), references=functools.partial(find_references, ROOT)
    )
    result = compare(found, record)

    if args.write:
        dropped = {d.key for d in result.new} if not args.accept_new else set()
        allowed = {
            key: reason
            for key, reason in sorted(record["allowed"].items())
            if key not in result.stale
        }
        kept = [d for d in found if d.key not in dropped and d.key not in allowed]
        updated = {
            "allowed": allowed,
            "baseline": sorted(d.key for d in kept if not d.tests_only),
            "tests_only": sorted(d.key for d in kept if d.tests_only),
        }
        args.record.write_text(json.dumps(updated, indent=2) + "\n")
        print(
            f"Recorded {len(updated['baseline'])} unused definitions,"
            f" {len(updated['tests_only'])} only tests use, {len(allowed)} allowed."
        )
        if result.new and not args.accept_new:
            print("\nNew unused code, not recorded:\n")
            print("\n".join(f"  {d}" for d in result.new))
            print("\nRemove it, or record it on purpose with --write --accept-new.")
            return 1
        return 0

    if not args.check:
        print("\n".join(f"{d}{' (tests only)' if d.tests_only else ''}" for d in found))
        print(f"\n{len(found)} unused definitions", file=sys.stderr)
        return 0

    for tests_only, title in (
        (False, "Nothing in the repository refers to:"),
        (True, "Only tests refer to:"),
    ):
        listed = [d for d in result.new if d.tests_only == tests_only]
        if listed:
            print(f"{title}\n")
            print("\n".join(f"  {d}" for d in listed), end="\n\n")
    if result.new:
        print(
            "Remove it, with its tests. If something outside the repository or a"
            "\nframework uses it, or tests need it to be there,"
            f'\nadd "path::name": "reason" to "allowed" in {args.record.name}.'
        )
    if result.stale:
        print("\nRecorded as unused, but used, moved or gone:\n")
        print("\n".join(f"  {key}" for key in result.stale))
        print("\nUpdate the record: scripts/check_unused_code.py --write")
    if result.new:
        return 1
    if result.stale:
        return 2
    print(f"{len(found)} known unused definitions, none new.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
