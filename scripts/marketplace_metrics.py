#!/usr/bin/env python
"""Architecture metrics of the marketplace, and a ratchet that stops them getting worse.

Each metric of epic waldur/waldur-mastermind#1486 is counted here from the
code itself: Python ``ast``, ``tach.toml``, the Django app registry (through
``orm_coupling_report.py``), ``ruff`` and ``.gitlab-ci.yml``. Nothing is
matched with regular expressions. A name such as ``Order`` counts only when
the file's imports bind it to the marketplace's ``Order``, and a module is
inside the marketplace only when its dotted name is
``waldur_mastermind.marketplace`` or starts with
``waldur_mastermind.marketplace.``: ``marketplace_openstack`` is not.

The committed baseline is ``docs/architecture/marketplace-metrics.json``.
``--check`` compares every ratcheted number with it and fails when one is
worse, and also when one is better but the baseline still holds the old
number: an improvement that is not written down can be lost again unnoticed.
An MR that improves a number runs ``--write`` and commits the new baseline.

Production code only: ``tests`` and ``migrations`` directories are skipped
everywhere. Each counter's docstring says what else it includes and excludes.

Usage::

    DJANGO_SETTINGS_MODULE=waldur_core.server.base_settings \\
        uv run python scripts/marketplace_metrics.py [--details] [--json]
    ... scripts/marketplace_metrics.py --check    # CI: compare with the baseline
    ... scripts/marketplace_metrics.py --write    # rewrite the baseline
"""

from __future__ import annotations

import argparse
import ast
import collections
import json
import shlex
import sys
import tomllib
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"
MP = "waldur_mastermind.marketplace"
MP_DIR = SRC / "waldur_mastermind" / "marketplace"
BASELINE = ROOT / "docs" / "architecture" / "marketplace-metrics.json"
MODULARIZATION_DOC = ROOT / "docs" / "guides" / "modularization.md"
CI_FILE = ROOT / ".gitlab-ci.yml"

LOWER = "lower"
HIGHER = "higher"

# The marketplace's three central models, by every dotted name they are
# reachable under: the defining module and the app shell's re-export.
MODEL_CLASSES = {
    "Order": {f"{MP}.orders.models.Order", f"{MP}.models.Order"},
    "Resource": {f"{MP}.resources.models.Resource", f"{MP}.models.Resource"},
    "Offering": {f"{MP}.catalog.models.Offering", f"{MP}.models.Offering"},
}
MODEL_MODULES = {
    f"{MP}.orders.models",
    f"{MP}.resources.models",
    f"{MP}.catalog.models",
    f"{MP}.models",
}

# Domain packages that are not a context of their own: helpers every context
# shares. A package missing from both this set and the context table is
# reported, and counted as a context of its own.
KERNEL_PACKAGES = {"shared", "pricing", "option_registry"}

# Contexts that exist without a row in the context table. Pricing (#1476) is a
# set of rules over values rather than a context with data, so the table
# leaves it out, but it gets a CONTEXT.md like the others (#1488).
EXTRA_CONTEXT_LEADS = {"Pricing": "pricing"}

MODEL_SIGNALS = {
    f"django.db.models.signals.{name}"
    for name in ("pre_save", "post_save", "pre_delete", "post_delete", "m2m_changed")
}
RECEIVER_DECORATORS = {
    "django.dispatch.receiver",
    "django.dispatch.dispatcher.receiver",
}
ATOMIC = "django.db.transaction.atomic"
SIGNAL_CLASSES = {"django.dispatch.Signal", "django.dispatch.dispatcher.Signal"}
SLOT_CLASS = "waldur_core.core.slots.Slot"
PRE_SERIALIZER_FIELDS = "waldur_core.core.signals.pre_serializer_fields"

# What another app may import from the marketplace (#1495). A target counts
# as public when one of the parts after ``waldur_mastermind.marketplace`` is
# one of these; ``models`` is public but reported apart, as read-model access.
# An aggregate's ``*_checks`` module is its rules, which another app's
# serializer calls as the marketplace's own do (#1578).
PUBLIC_SURFACE = {
    "models",
    "enums",
    "services",
    "queries",
    "events",
    "plugins",
    "plugin_options",
    "secret_options",
    "processors",
    "api_extensions",
    "order_checks",
    "resource_checks",
    "offering_checks",
    "option_registry",
}

# Kernel modules that are public as a whole (#1495). Matched by their full
# dotted name, so a ``dependents`` part deeper in a context stays internal.
PUBLIC_KERNEL_MODULES = {f"{MP}.billing_mode", f"{MP}.dependents"}


def in_package(name: str, package: str) -> bool:
    """Whether the dotted ``name`` is ``package`` or inside it."""
    return name == package or name.startswith(package + ".")


def in_dir(path: Path, directory: Path) -> bool:
    return path == directory or directory in path.parents


# --------------------------------------------------------------------------
# Source files and name resolution


@dataclass
class SourceFile:
    path: Path
    module: str
    is_package: bool
    text: str
    tree: ast.Module = field(repr=False)

    @classmethod
    def from_text(cls, module: str, text: str, *, path: Path | None = None):
        is_package = path is not None and path.name == "__init__.py"
        if path is None:
            path = SRC / Path(*module.split(".")).with_suffix(".py")
        return cls(path, module, is_package, text, ast.parse(text))

    @property
    def rel(self) -> str:
        try:
            return str(self.path.relative_to(ROOT))
        except ValueError:
            return str(self.path)

    @property
    def lines(self) -> list[str]:
        return self.text.splitlines()

    def ignored_by_tach(self, lineno: int) -> bool:
        """Whether a ``tach-ignore`` directive covers the statement at ``lineno``.

        tach reads the directive on the statement's own line or on the line
        just above it.
        """
        lines = self.lines
        for index in (lineno - 1, lineno - 2):
            if 0 <= index < len(lines) and "tach-ignore" in lines[index]:
                return True
        return False


def module_name(path: Path) -> tuple[str, bool]:
    parts = path.relative_to(SRC).with_suffix("").parts
    if parts[-1] == "__init__":
        return ".".join(parts[:-1]), True
    return ".".join(parts), False


def production_files(base: Path = SRC) -> list[SourceFile]:
    files = []
    for path in sorted(base.rglob("*.py")):
        parts = path.relative_to(SRC).parts
        if "tests" in parts or "migrations" in parts:
            continue
        text = path.read_text()
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        module, is_package = module_name(path)
        files.append(SourceFile(path, module, is_package, text, tree))
    return files


def absolute_module(sf: SourceFile, level: int, name: str | None) -> str:
    """The absolute module a relative ``from`` import names."""
    if not level:
        return name or ""
    parts = sf.module.split(".")
    if not sf.is_package:
        parts = parts[:-1]
    if level > 1:
        parts = parts[: len(parts) - (level - 1)]
    base = ".".join(parts)
    return f"{base}.{name}" if name else base


@dataclass
class ImportTarget:
    """One imported name: ``from a.b import c`` targets ``a.b.c``."""

    target: str
    lineno: int


def import_targets(sf: SourceFile) -> Iterator[ImportTarget]:
    """Every name each import statement of the file brings in, as a dotted target."""
    for node in ast.walk(sf.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield ImportTarget(alias.name, node.lineno)
        elif isinstance(node, ast.ImportFrom):
            module = absolute_module(sf, node.level, node.module)
            for alias in node.names:
                if alias.name == "*":
                    yield ImportTarget(module, node.lineno)
                else:
                    yield ImportTarget(f"{module}.{alias.name}", node.lineno)


class Names:
    """Local names of a file, mapped to the dotted names its imports bind them to."""

    def __init__(self, sf: SourceFile):
        self.bindings: dict[str, str] = {}
        for node in ast.walk(sf.tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.asname:
                        self.bindings[alias.asname] = alias.name
                    else:
                        head = alias.name.split(".")[0]
                        self.bindings[head] = head
            elif isinstance(node, ast.ImportFrom):
                module = absolute_module(sf, node.level, node.module)
                for alias in node.names:
                    if alias.name != "*":
                        self.bindings[alias.asname or alias.name] = (
                            f"{module}.{alias.name}"
                        )
        for node in sf.tree.body:
            if isinstance(node, ast.ClassDef):
                self.bindings.setdefault(node.name, f"{sf.module}.{node.name}")

    def qualify(self, expr: ast.AST) -> str | None:
        """The dotted name ``expr`` (``a.b.C``) refers to, or None."""
        parts = []
        while isinstance(expr, ast.Attribute):
            parts.append(expr.attr)
            expr = expr.value
        if not isinstance(expr, ast.Name):
            return None
        head = self.bindings.get(expr.id)
        if head is None:
            return None
        return ".".join([head, *reversed(parts)])

    def model_of(self, expr: ast.AST) -> str | None:
        """``Order``, ``Resource`` or ``Offering`` when ``expr`` names that model."""
        qualified = self.qualify(expr)
        for model, names in MODEL_CLASSES.items():
            if qualified in names:
                return model
        return None

    def mentions_marketplace_models(self) -> bool:
        return any(
            target in MODEL_MODULES
            or any(target in names for names in MODEL_CLASSES.values())
            for target in self.bindings.values()
        )


@dataclass(frozen=True)
class Site:
    where: str
    text: str

    def __str__(self) -> str:
        return f"{self.where} {self.text}"


def site(sf: SourceFile, node: ast.AST, text: str) -> Site:
    return Site(f"{sf.rel}:{getattr(node, 'lineno', 0)}", text)


def is_marketplace(sf: SourceFile) -> bool:
    return in_package(sf.module, MP)


# --------------------------------------------------------------------------
# Result type


@dataclass
class Metric:
    id: str
    title: str
    target: str
    ratchet: dict[str, tuple[int, str]] = field(default_factory=dict)
    info: dict[str, int | str] = field(default_factory=dict)
    details: dict[str, list] = field(default_factory=dict)

    def lower(self, key: str, value: int) -> None:
        self.ratchet[key] = (value, LOWER)

    def higher(self, key: str, value: int) -> None:
        self.ratchet[key] = (value, HIGHER)


# --------------------------------------------------------------------------
# M1


ORDER_MANAGER_CREATES = {"create", "bulk_create", "get_or_create", "update_or_create"}


def m1_excluded(sf: SourceFile) -> bool:
    return (
        in_package(sf.module, "waldur_mastermind.demo_presets")
        or sf.module.endswith(".management.commands.import_marketplace_orders")
        or sf.module == "waldur_mastermind.invoices.billing_simulation"
        or in_package(sf.module, f"{MP}.orders.services")
    )


def order_constructions(files: Iterable[SourceFile]) -> list[Site]:
    """M1: places that build an ``Order`` outside ``orders/services/``.

    Counts calls of the marketplace ``Order`` class (``Order(...)``,
    ``orders_models.Order(...)``) and of ``Order.objects.create``,
    ``bulk_create``, ``get_or_create`` and ``update_or_create``, in every
    production module under ``src/``.

    Excludes ``orders/services/`` (the one place meant to build orders),
    ``demo_presets``, the ``import_marketplace_orders`` command and
    ``invoices/billing_simulation.py`` (which builds orders it rolls back).
    """
    sites = []
    for sf in files:
        if m1_excluded(sf):
            continue
        names = Names(sf)
        for node in ast.walk(sf.tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if names.model_of(func) == "Order":
                sites.append(site(sf, node, "Order(...)"))
            elif (
                isinstance(func, ast.Attribute)
                and func.attr in ORDER_MANAGER_CREATES
                and isinstance(func.value, ast.Attribute)
                and func.value.attr == "objects"
                and names.model_of(func.value.value) == "Order"
            ):
                sites.append(site(sf, node, f"Order.objects.{func.attr}(...)"))
    return sites


# --------------------------------------------------------------------------
# M2


def http_layer_kind(sf: SourceFile, composed_modules: set[str]) -> str | None:
    """``views`` or ``serializers`` for a marketplace module of the HTTP layer.

    Views are modules named ``views*.py`` plus the app shell's composed
    viewset modules, which the composition table of ``modularization.md``
    lists. Serializers are modules whose name starts or ends with
    ``serializers`` (``item_serializers.py``, ``agent_import_serializers.py``).
    """
    if not is_marketplace(sf):
        return None
    stem = sf.path.stem
    if stem.startswith("views") or sf.module in composed_modules:
        return "views"
    if stem.startswith("serializers") or stem.endswith("serializers"):
        return "serializers"
    return None


def http_transactions(
    files: Iterable[SourceFile], composed_modules: set[str]
) -> dict[str, list[Site]]:
    """M2: ``transaction.atomic`` in the marketplace's views and serializers.

    Counts every reference to ``django.db.transaction.atomic`` in those
    modules: a decorator, a ``with`` block or a call. Serializers count too,
    so moving a transaction from a view into its serializer does not improve
    the number; only moving it into a service does.
    """
    found: dict[str, list[Site]] = {"views": [], "serializers": []}
    for sf in files:
        kind = http_layer_kind(sf, composed_modules)
        if kind is None:
            continue
        names = Names(sf)
        for node in ast.walk(sf.tree):
            if isinstance(node, (ast.Attribute, ast.Name)) and (
                names.qualify(node) == ATOMIC
            ):
                found[kind].append(site(sf, node, "transaction.atomic"))
    return found


#: Calls that narrow a queryset; a ``delete()`` or ``update()`` at the end of
#: a chain holding one writes rows, whatever manager the chain started from.
QUERYSET_STEPS = {"filter", "exclude", "all"}


def manager_owner(expr: ast.AST) -> ast.AST | None:
    """The expression whose ``objects`` manager a queryset chain starts from."""
    while True:
        if isinstance(expr, ast.Attribute):
            if expr.attr == "objects":
                return expr.value
            expr = expr.value
        elif isinstance(expr, ast.Call):
            expr = expr.func
        else:
            return None


def _is_marketplace_model(qualified: str | None) -> bool:
    """Whether a dotted name is a class of a marketplace ``models`` module."""
    if qualified is None or not in_package(qualified, MP):
        return False
    return "models" in qualified.split(".")[:-1]


def _narrows_queryset(expr: ast.AST) -> bool:
    while isinstance(expr, (ast.Attribute, ast.Call)):
        if isinstance(expr, ast.Call):
            if isinstance(expr.func, ast.Attribute) and (
                expr.func.attr in QUERYSET_STEPS
            ):
                return True
            expr = expr.func
        else:
            expr = expr.value
    return False


def _is_serializer_name(identifier: str) -> bool:
    lowered = identifier.lower()
    return lowered in {"self", "ser"} or "serializer" in lowered


def http_model_writes(
    files: Iterable[SourceFile], composed_modules: set[str]
) -> dict[str, list[Site]]:
    """M2 sub-metric: model writes in the marketplace's views and serializers.

    The same modules as ``http_transactions``. Counts three shapes:

    - ``manager``: a chain from ``<Model>.objects`` ending in ``create``,
      ``update``, ``delete``, ``bulk_create``, ``bulk_update``,
      ``get_or_create`` or ``update_or_create`` (the set M6 counts), where
      ``<Model>`` is a class of a marketplace ``models`` module. Models of
      other apps do not count.
    - ``queryset``: ``delete()`` or ``update(...)`` at the end of a chain that
      calls ``filter``, ``exclude`` or ``all`` without starting at a manager,
      such as a related manager (``offering.endpoints.filter(...).delete()``).
    - ``instance``: ``x.save()`` or ``x.delete()`` with no positional
      argument, on a name or attribute. Excluded: ``self``, and any name that
      is a serializer (``serializer``, ``ser``, ``*_serializer``): a DRF
      ``serializer.save()`` hands the write to the serializer, whose own
      writes count where it does them. A ``save`` with positional arguments
      (``storage.save(name, content)``) is not a model's.

    A variable's type is not known statically, so ``queryset`` and
    ``instance`` are name and shape heuristics; ``manager`` is exact.
    """
    found: dict[str, list[Site]] = {"views": [], "serializers": []}
    for sf in files:
        kind = http_layer_kind(sf, composed_modules)
        if kind is None:
            continue
        names = Names(sf)
        for node in ast.walk(sf.tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            attr = node.func.attr
            receiver = node.func.value
            owner = manager_owner(receiver)
            if owner is not None:
                if attr in MANAGER_MUTATIONS and _is_marketplace_model(
                    names.qualify(owner)
                ):
                    model = names.qualify(owner) or ""
                    found[kind].append(
                        site(sf, node, f"{model.rsplit('.', 1)[1]}.objects…{attr}")
                    )
                continue
            if attr in {"delete", "update"} and _narrows_queryset(receiver):
                found[kind].append(site(sf, node, f"queryset….{attr}()"))
                continue
            if attr in INSTANCE_WRITES and not node.args:
                identifier = _instance_name(receiver)
                if identifier and not _is_serializer_name(identifier):
                    found[kind].append(site(sf, node, f"{identifier}.{attr}()"))
    return found


# --------------------------------------------------------------------------
# M3


DYNAMIC = object()


class LoopScope(ast.NodeVisitor):
    """Visits calls knowing what each loop variable iterates over.

    ``for model in (A, B):`` binds ``model`` to ``[A, B]``, as does a name
    assigned a tuple or list literal in the same function. Any other loop
    (``enumerate(get_models())``) binds its variables to ``DYNAMIC``.
    """

    def __init__(self, on_call: Callable[[ast.Call, Callable], None]) -> None:
        self.frames: list[dict[str, object]] = [{}]
        self.on_call = on_call

    def lookup(self, name: str):
        for frame in reversed(self.frames):
            if name in frame:
                return frame[name]
        return None

    def expand(self, expr: ast.AST) -> list[ast.AST] | None:
        """The expressions ``expr`` stands for; None when a loop makes it unknown."""
        if isinstance(expr, ast.Name):
            bound = self.lookup(expr.id)
            if bound is DYNAMIC:
                return None
            if isinstance(bound, list):
                return bound
        return [expr]

    def _literal(self, expr: ast.AST) -> list[ast.AST] | None:
        if isinstance(expr, (ast.Tuple, ast.List, ast.Set)):
            return list(expr.elts)
        if isinstance(expr, ast.Name):
            bound = self.lookup(expr.id)
            if isinstance(bound, list):
                return bound
        return None

    def _scope(self, node):
        self.frames.append({})
        self.generic_visit(node)
        self.frames.pop()

    visit_FunctionDef = _scope
    visit_AsyncFunctionDef = _scope

    def visit_Assign(self, node: ast.Assign):
        if len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            values = self._literal(node.value)
            if values is not None:
                self.frames[-1][node.targets[0].id] = values
        self.generic_visit(node)

    def _loop(self, node):
        self.visit(node.iter)
        values = self._literal(node.iter)
        frame: dict[str, object] = {}
        if isinstance(node.target, ast.Name):
            frame[node.target.id] = values if values is not None else DYNAMIC
        else:
            for name in ast.walk(node.target):
                if isinstance(name, ast.Name):
                    frame[name.id] = DYNAMIC
        self.frames.append(frame)
        for statement in node.body + node.orelse:
            self.visit(statement)
        self.frames.pop()

    visit_For = _loop
    visit_AsyncFor = _loop

    def visit_Call(self, node: ast.Call):
        self.on_call(node, self.expand)
        self.generic_visit(node)


@dataclass
class SignalRegistrations:
    by_model: dict[str, list[Site]]
    unresolved: list[Site]


def model_signal_registrations(files: Iterable[SourceFile]) -> SignalRegistrations:
    """M3: model-signal handlers on ``Resource``, ``Order`` and ``Offering``.

    Counts ``<signal>.connect(handler, sender=...)`` calls and
    ``@receiver(<signal>, sender=...)`` decorators in every production module
    under ``src/``, where the signal is ``pre_save``, ``post_save``,
    ``pre_delete``, ``post_delete`` or ``m2m_changed`` and the sender is one of
    the three models. A loop over a literal (``for model in (Resource,
    Offering):``, also of signals) counts once per element. A registration
    whose sender or signal comes from a loop over anything else cannot be
    resolved statically and is listed apart, not counted.
    """
    by_model: dict[str, list[Site]] = {model: [] for model in MODEL_CLASSES}
    unresolved: list[Site] = []

    for sf in files:
        names = Names(sf)

        def on_call(node: ast.Call, expand, sf=sf, names=names):
            func = node.func
            if isinstance(func, ast.Attribute) and func.attr == "connect":
                signal_expr = func.value
                sender = next(
                    (kw.value for kw in node.keywords if kw.arg == "sender"), None
                )
                if sender is None and len(node.args) > 1:
                    sender = node.args[1]
            elif names.qualify(func) in RECEIVER_DECORATORS and node.args:
                signal_expr = node.args[0]
                sender = next(
                    (kw.value for kw in node.keywords if kw.arg == "sender"), None
                )
            else:
                return
            if sender is None:
                return
            signals = (
                list(signal_expr.elts)
                if isinstance(signal_expr, (ast.List, ast.Tuple))
                else expand(signal_expr)
            )
            senders = expand(sender)
            if signals is None or senders is None:
                if signals is None or any(
                    names.qualify(signal) in MODEL_SIGNALS for signal in signals
                ):
                    unresolved.append(site(sf, node, "dynamic loop registration"))
                return
            for signal in signals:
                qualified = names.qualify(signal)
                if qualified not in MODEL_SIGNALS:
                    continue
                for each_sender in senders:
                    model = names.model_of(each_sender)
                    if model:
                        by_model[model].append(
                            site(sf, node, f"{qualified.rsplit('.', 1)[1]} {model}")
                        )

        LoopScope(on_call).visit(sf.tree)
    return SignalRegistrations(by_model, unresolved)


def record_signal_handlers(m: Metric, registrations: SignalRegistrations) -> None:
    """Ratchet the M3 handlers in total and for each model on its own.

    The total alone lets a handler move from one model to another, or one be
    added while another goes, unnoticed.
    """
    m.lower("signal_handlers", sum(map(len, registrations.by_model.values())))
    for model, sites in registrations.by_model.items():
        m.lower(f"signal_handlers_{model.lower()}", len(sites))


TRACKER_METHODS = {"has_changed", "previous", "changed"}


def tracker_calls(files: Iterable[SourceFile]) -> list[Site]:
    """M3 sub-metric: ``<obj>.tracker.has_changed/previous/changed(...)`` in the marketplace.

    Each one is a handler or a ``save()`` finding out after the fact what a
    change was; a command that knows what it changed needs none.
    """
    sites = []
    for sf in files:
        if not is_marketplace(sf):
            continue
        for node in ast.walk(sf.tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in TRACKER_METHODS
                and isinstance(node.func.value, ast.Attribute)
                and node.func.value.attr == "tracker"
            ):
                sites.append(site(sf, node, f"tracker.{node.func.attr}"))
    return sites


# --------------------------------------------------------------------------
# M4


def _top_level_functions(sf: SourceFile) -> set[str]:
    return {
        node.name
        for node in sf.tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


def _is_untyped_callable(annotation: ast.AST) -> bool:
    """Whether an annotation holds a ``Callable`` that takes ``...`` or names ``Any``."""
    for node in ast.walk(annotation):
        if (
            isinstance(node, ast.Subscript)
            and (
                (isinstance(node.value, ast.Name) and node.value.id == "Callable")
                or (
                    isinstance(node.value, ast.Attribute)
                    and node.value.attr == "Callable"
                )
            )
            and any(
                (isinstance(inner, ast.Constant) and inner.value is Ellipsis)
                or (isinstance(inner, ast.Name) and inner.id == "Any")
                or (isinstance(inner, ast.Attribute) and inner.attr == "Any")
                for inner in ast.walk(node.slice)
            )
        ):
            return True
    return False


def hook_slots(hooks: SourceFile) -> dict[str, bool]:
    """The provider slots of ``marketplace/hooks.py``, each mapped to whether it is untyped.

    A slot is a provider dataclass (a class whose body holds annotated
    callbacks), a module-level annotated variable holding a callable or
    provider, or a ``Slot(...)`` instance. It is untyped when any of its
    callbacks is a ``Callable`` that takes ``...`` or names ``Any``.
    """
    names = Names(hooks)
    slots: dict[str, bool] = {}
    for node in hooks.tree.body:
        if isinstance(node, ast.ClassDef):
            annotations = [
                item.annotation for item in node.body if isinstance(item, ast.AnnAssign)
            ]
            if any("Callable" in ast.unparse(annotation) for annotation in annotations):
                slots[node.name] = any(map(_is_untyped_callable, annotations))
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if "Callable" in ast.unparse(node.annotation):
                slots[node.target.id] = _is_untyped_callable(node.annotation)
        elif (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Call)
        ):
            func = node.value.func
            if isinstance(func, ast.Subscript):
                slot_type = func.value
                typed = func.slice
            else:
                slot_type, typed = func, None
            if names.qualify(slot_type) == SLOT_CLASS:
                slots[node.targets[0].id] = typed is not None and _is_untyped_callable(
                    typed
                )
    return slots


def extension_mechanisms(files: list[SourceFile]) -> dict[str, list[Site]]:
    """M4: the ways one marketplace domain, or another app, plugs into another.

    Each key is one mechanism, found by its signature in production code:

    - ``hook_slots``: provider slots in ``marketplace/hooks.py``;
    - ``protocol_ports``: marketplace modules that declare a ``Protocol`` and
      a top-level ``register`` function;
    - ``dependents``: calls of ``marketplace.dependents.register_*`` anywhere;
    - ``custom_signals``: ``django.dispatch.Signal()`` created in the marketplace;
    - ``serializer_field_injection``: ``pre_serializer_fields.connect`` in the
      marketplace;
    - ``detail_loaders``: calls of ``catalog.detail_loaders.register`` anywhere;
    - ``viewset_composition``: ``*ViewSet`` classes of the app shell (the
      marketplace's root modules) with a base class from a domain package.

    The metric is how many of them are in use; the target is three (port,
    event, composition).
    """
    found: dict[str, list[Site]] = collections.defaultdict(list)
    for sf in files:
        names = Names(sf)
        marketplace = is_marketplace(sf)
        if sf.module == f"{MP}.hooks":
            for slot in hook_slots(sf):
                found["hook_slots"].append(Site(sf.rel, slot))
        if marketplace:
            protocols = [
                node
                for node in sf.tree.body
                if isinstance(node, ast.ClassDef)
                and any(
                    names.qualify(base)
                    in {"typing.Protocol", "typing_extensions.Protocol"}
                    for base in node.bases
                )
            ]
            if protocols and "register" in _top_level_functions(sf):
                found["protocol_ports"].append(Site(sf.rel, sf.module))
        # The app shell: the marketplace's own root modules, where the
        # composed viewsets live. A domain package's class that subclasses
        # another domain's class is plain inheritance, not composition.
        in_app_shell = (
            marketplace
            and sf.module.count(".") == 2
            and not sf.is_package
            and not (MP_DIR / sf.module.split(".")[2]).is_dir()
        )
        own_domain = sf.module.split(".")[2] if in_app_shell else None
        for node in ast.walk(sf.tree):
            if isinstance(node, ast.Call):
                qualified = names.qualify(node.func) or ""
                if qualified.startswith(f"{MP}.dependents.register_"):
                    found["dependents"].append(
                        site(sf, node, qualified.rsplit(".", 1)[1])
                    )
                elif qualified == f"{MP}.catalog.detail_loaders.register":
                    found["detail_loaders"].append(site(sf, node, "register"))
                elif marketplace and qualified in SIGNAL_CLASSES:
                    found["custom_signals"].append(site(sf, node, "Signal()"))
                elif (
                    marketplace
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "connect"
                    and names.qualify(node.func.value) == PRE_SERIALIZER_FIELDS
                ):
                    found["serializer_field_injection"].append(
                        site(sf, node, "pre_serializer_fields.connect")
                    )
            elif (
                in_app_shell
                and isinstance(node, ast.ClassDef)
                and node.name.endswith("ViewSet")
            ):
                for base in node.bases:
                    qualified = names.qualify(base) or ""
                    if in_package(qualified, MP) and qualified.count(".") >= 3:
                        base_domain = qualified.split(".")[2]
                        if (
                            base_domain != own_domain
                            and base_domain not in KERNEL_PACKAGES
                            and (MP_DIR / base_domain).is_dir()
                        ):
                            found["viewset_composition"].append(
                                site(sf, node, node.name)
                            )
                            break
    return dict(found)


# --------------------------------------------------------------------------
# M5


def classify_marketplace_target(target: str) -> str:
    """``read_model``, ``public`` or ``bypass`` for an import target inside the marketplace."""
    parts = target[len(MP) + 1 :].split(".") if target != MP else []
    if "models" in parts:
        return "read_model"
    if any(part in PUBLIC_SURFACE for part in parts):
        return "public"
    if any(in_package(target, module) for module in PUBLIC_KERNEL_MODULES):
        return "public"
    return "bypass"


def external_imports(files: Iterable[SourceFile]) -> dict[str, list[Site]]:
    """M5: imports of the marketplace from the rest of ``src/``.

    Counts each imported name (``from x import a, b`` is two) of a module
    outside ``waldur_mastermind.marketplace`` whose target is inside it.
    ``bypass`` targets are outside the public surface (``PUBLIC_SURFACE``:
    models, enums, services, queries, events, plugins, processors,
    api_extensions, and the kernel modules in ``PUBLIC_KERNEL_MODULES``).
    ``read_model`` targets (``models``) are allowed and
    reported apart. Imports carrying a ``tach-ignore`` directive are skipped,
    as tach skips them.
    """
    found: dict[str, list[Site]] = {"bypass": [], "read_model": [], "public": []}
    for sf in files:
        if is_marketplace(sf):
            continue
        for imported in import_targets(sf):
            if not in_package(imported.target, MP):
                continue
            if sf.ignored_by_tach(imported.lineno):
                continue
            kind = classify_marketplace_target(imported.target)
            found[kind].append(Site(f"{sf.rel}:{imported.lineno}", imported.target))
    return found


# --------------------------------------------------------------------------
# M6


MANAGER_MUTATIONS = {
    "create",
    "update",
    "delete",
    "bulk_create",
    "bulk_update",
    "get_or_create",
    "update_or_create",
}
INSTANCE_WRITES = {"save", "delete"}


def manager_root_model(expr: ast.AST, names: Names) -> str | None:
    """The model whose ``objects`` manager a queryset chain starts from."""
    owner = manager_owner(expr)
    return names.model_of(owner) if owner is not None else None


def _instance_name(expr: ast.AST) -> str | None:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def _names_core_model(identifier: str) -> bool:
    lowered = identifier.lower()
    return any(
        lowered == model or lowered.endswith("_" + model)
        for model in ("order", "resource", "offering")
    )


def _snake_case(name: str) -> str:
    """``RequestedOffering`` as ``requested_offering``."""
    return "".join(
        f"_{char.lower()}" if char.isupper() and index else char.lower()
        for index, char in enumerate(name)
    )


def other_model_names(files: Iterable[SourceFile]) -> set[str]:
    """The snake-case names of the models whose class name ends in ``Order``,
    ``Resource`` or ``Offering`` without being one of those three, such as
    ``requested_offering`` for the proposal's ``RequestedOffering``.

    A model is a class at the top level of a module with a ``models`` part
    in its dotted name.
    """
    names = set()
    for sf in files:
        if "models" not in sf.module.split("."):
            continue
        for node in sf.tree.body:
            if (
                isinstance(node, ast.ClassDef)
                and node.name.endswith(tuple(MODEL_CLASSES))
                and node.name not in MODEL_CLASSES
            ):
                names.add(_snake_case(node.name))
    return names


def external_mutations(files: Iterable[SourceFile]) -> dict[str, list[Site]]:
    """M6: writes to ``Order``, ``Resource`` and ``Offering`` from outside the marketplace.

    ``manager``: a queryset chain that starts at ``<Model>.objects`` and ends
    in ``create``, ``update``, ``delete``, ``bulk_create``, ``bulk_update``,
    ``get_or_create`` or ``update_or_create``. Exact.

    ``instance``: ``x.save()`` or ``x.delete()`` where ``x`` is named
    ``order``, ``resource`` or ``offering`` or ends in ``_order``,
    ``_resource`` or ``_offering``, in a file that imports one of the three
    models or their modules. A variable named after another model whose name
    ends that way (``requested_offering`` for ``RequestedOffering``,
    ``other_model_names``) does not count. A variable's type is not known
    statically, so this half is a name heuristic; it is reported apart for
    that reason.

    Excludes ``demo_presets`` and ``invoices/billing_simulation.py``.
    """
    files = list(files)
    other_models = other_model_names(files)
    found: dict[str, list[Site]] = {"manager": [], "instance": []}
    for sf in files:
        if (
            is_marketplace(sf)
            or in_package(sf.module, "waldur_mastermind.demo_presets")
            or sf.module == "waldur_mastermind.invoices.billing_simulation"
        ):
            continue
        names = Names(sf)
        imports_models = names.mentions_marketplace_models()
        for node in ast.walk(sf.tree):
            if not isinstance(node, ast.Call) or not isinstance(
                node.func, ast.Attribute
            ):
                continue
            attr = node.func.attr
            if attr in MANAGER_MUTATIONS:
                model = manager_root_model(node.func.value, names)
                if model:
                    found["manager"].append(site(sf, node, f"{model}.objects…{attr}"))
                    continue
            if attr in INSTANCE_WRITES and imports_models:
                identifier = _instance_name(node.func.value)
                if (
                    identifier
                    and _names_core_model(identifier)
                    and identifier not in other_models
                ):
                    found["instance"].append(site(sf, node, f"{identifier}.{attr}()"))
    return found


# --------------------------------------------------------------------------
# M7


def markdown_table(text: str, first_header: str) -> list[list[str]]:
    """The body rows of the first table whose header row starts with ``first_header``."""
    rows: list[list[str]] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if inside:
                break
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not inside:
            if cells and cells[0] == first_header:
                inside = True
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    return rows


def code_spans(cell: str) -> list[str]:
    """The text inside each pair of backticks of a markdown cell."""
    return cell.split("`")[1::2]


@dataclass
class ContextMap:
    """The marketplace's contexts, read from the context table of ``modularization.md``."""

    # package -> (row, context name)
    contexts: dict[str, tuple[int, str]]
    leads: dict[str, str]  # context name -> lead package

    @classmethod
    def from_doc(cls, text: str) -> ContextMap:
        contexts: dict[str, tuple[int, str]] = {}
        leads: dict[str, str] = {}
        for cells in markdown_table(text, "#"):
            if len(cells) < 3 or not cells[0].isdigit():
                continue
            row, name, packages = int(cells[0]), cells[1], code_spans(cells[2])
            for package in packages:
                contexts[package] = (row, name)
            if packages:
                leads[name] = packages[0]
        if not contexts:
            raise SystemExit(
                f"No context table found in {MODULARIZATION_DOC.relative_to(ROOT)}"
            )
        return cls(contexts, leads)

    def context_of(self, module: str) -> tuple[int, str] | None:
        """The context of a marketplace module; None for the app shell and kernel."""
        if not in_package(module, MP) or module == MP:
            return None
        package = module.split(".")[2]
        if package in self.contexts:
            return self.contexts[package]
        if package in KERNEL_PACKAGES or not (MP_DIR / package).is_dir():
            return None
        # A domain package nobody put in the table: its own context, after
        # every listed one, so a dependency on it is never a back edge.
        return (10_000, package)

    def unmapped_packages(self) -> list[str]:
        return sorted(
            path.name
            for path in MP_DIR.iterdir()
            if path.is_dir()
            and (path / "__init__.py").exists()
            and path.name not in self.contexts
            and path.name not in KERNEL_PACKAGES
            and path.name not in {"management", "templatetags", "tests", "migrations"}
        )


def load_tach() -> dict[str, list[str]]:
    config = tomllib.loads((ROOT / "tach.toml").read_text())
    return {
        module["path"]: [
            dep if isinstance(dep, str) else dep["path"]
            for dep in module.get("depends_on", [])
        ]
        for module in config["modules"]
    }


def owner(dotted: str, module_paths: Iterable[str]) -> str | None:
    best = None
    for path in module_paths:
        if in_package(dotted, path) and (best is None or len(path) > len(best)):
            best = path
    return best


def strongly_connected(graph: dict[str, set[str]]) -> list[set[str]]:
    """Tarjan's strongly connected components of ``graph``."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[set[str]] = []
    counter = [0]

    def visit(node: str):
        index[node] = low[node] = counter[0]
        counter[0] += 1
        stack.append(node)
        on_stack.add(node)
        for succ in graph.get(node, ()):
            if succ not in index:
                visit(succ)
                low[node] = min(low[node], low[succ])
            elif succ in on_stack:
                low[node] = min(low[node], index[succ])
        if low[node] == index[node]:
            component = set()
            while True:
                member = stack.pop()
                on_stack.discard(member)
                component.add(member)
                if member == node:
                    break
            components.append(component)

    for node in sorted(graph):
        if node not in index:
            visit(node)
    return components


def cross_context_cycles(
    tach: dict[str, list[str]], context_map: ContextMap
) -> list[str]:
    """M7: marketplace modules whose context is in a cycle with another context.

    Builds the context graph from the ``depends_on`` of the marketplace's
    ``tach.toml`` modules: an edge from one context to another for every
    declared dependency between their modules. A cycle between modules of one
    context (``orders`` and ``resources``; ``accounts``, ``posix`` and
    ``resource_projects``) is not counted: a context is the unit of change. The
    app shell and the kernel belong to no context.
    """
    module_context = {
        module: context[1]
        for module in tach
        if (context := context_map.context_of(module)) is not None
    }
    graph: dict[str, set[str]] = collections.defaultdict(set)
    for module, deps in tach.items():
        source = module_context.get(module)
        if source is None:
            continue
        graph.setdefault(source, set())
        for dep in deps:
            target = module_context.get(dep)
            if target is not None and target != source:
                graph[source].add(target)
    cyclic = set().union(
        *(component for component in strongly_connected(graph) if len(component) > 1)
    )
    return sorted(
        module for module, context in module_context.items() if context in cyclic
    )


def back_edge_imports(
    files: Iterable[SourceFile], module_paths: list[str], context_map: ContextMap
) -> list[Site]:
    """M7 sub-metric: marketplace imports that run against the order of the contexts.

    A dependency between contexts may only run from a later row of the
    context table to an earlier one. Counts each imported name in a
    marketplace module whose target module's context has a later row than
    the importer's. Imports under a ``tach-ignore`` directive are skipped.
    """
    sites = []
    for sf in files:
        if not is_marketplace(sf):
            continue
        source = context_map.context_of(owner(sf.module, module_paths) or "")
        if source is None:
            continue
        for imported in import_targets(sf):
            if not in_package(imported.target, MP):
                continue
            target = context_map.context_of(owner(imported.target, module_paths) or "")
            if target is None or target[1] == source[1] or target[0] <= source[0]:
                continue
            if sf.ignored_by_tach(imported.lineno):
                continue
            sites.append(
                Site(
                    f"{sf.rel}:{imported.lineno}",
                    f"{source[1]} -> {target[1]}: {imported.target}",
                )
            )
    return sites


# --------------------------------------------------------------------------
# M8


def upward_orm_reaches() -> tuple[list[tuple[str, str]], list[Site]]:
    """M8: hidden ORM reaches into a higher tach layer, across ``src/``.

    ``orm_coupling_report.find_hidden`` finds every reach of the ORM into a
    module that ``tach.toml`` does not declare (a lookup, a reverse accessor,
    a serializer ``source``, ``apps.get_model``, a foreign key). Counted here:
    the ``(source, target)`` pairs among them whose target is in a higher
    layer, and their reaches. Needs Django.
    """
    sys.path.insert(0, str(ROOT / "scripts"))
    import orm_coupling_report

    hidden, layers = orm_coupling_report.find_hidden()
    pairs = sorted(
        pair for pair in hidden if orm_coupling_report.is_upward(layers, *pair)
    )
    reaches = [
        Site(where, f"{source} -> {target} {kind}: {text}")
        for source, target in pairs
        for where, kind, text in hidden[(source, target)]
    ]
    return pairs, reaches


# --------------------------------------------------------------------------
# M9


def oversized_files(files: Iterable[SourceFile]) -> dict[int, list[Site]]:
    """M9: marketplace production files longer than 2 000 and 1 500 lines (physical lines)."""
    found: dict[int, list[Site]] = {2000: [], 1500: []}
    for sf in files:
        if not is_marketplace(sf):
            continue
        length = len(sf.lines)
        for limit in found:
            if length > limit:
                found[limit].append(Site(sf.rel, f"{length} lines"))
    return found


# --------------------------------------------------------------------------
# M10


COMPLEXITY_LIMIT = 25
#: The lower bar the ratchet also holds; its target is set in #1497.
COMPLEXITY_WATCH = 15


def _complexity(statements: list[ast.stmt]) -> int:
    """McCabe decision points of a block, counted the way ruff's C901 counts them.

    ``if``/``elif``, ``for``, ``while``, each ``except``, a ``try``'s ``else``,
    each ``match`` case (an irrefutable last case does not count) and each
    nested function add one; ``with`` and class bodies only pass through.
    Boolean operators, comprehensions and conditional expressions add
    nothing, as in ruff.
    """
    total = 0
    for node in statements:
        if isinstance(node, ast.If):
            total += 1 + _complexity(node.body) + _complexity(node.orelse)
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.While)):
            total += 1 + _complexity(node.body) + _complexity(node.orelse)
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            total += _complexity(node.body)
        elif isinstance(node, ast.Match):
            for case in node.cases:
                total += 1 + _complexity(case.body)
            last = node.cases[-1] if node.cases else None
            if (
                last is not None
                and last.guard is None
                and (
                    isinstance(last.pattern, ast.MatchAs)
                    and last.pattern.pattern is None
                )
            ):
                total -= 1
        elif isinstance(node, (ast.Try, ast.TryStar)):
            total += _complexity(node.body)
            if node.orelse:
                total += 1
            total += _complexity(node.orelse) + _complexity(node.finalbody)
            for handler in node.handlers:
                total += 1 + _complexity(handler.body)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            total += 1 + _complexity(node.body)
        elif isinstance(node, ast.ClassDef):
            total += _complexity(node.body)
    return total


def complexity_hotspots(
    files: Iterable[SourceFile], limit: int = COMPLEXITY_LIMIT
) -> list[Site]:
    """M10: marketplace functions and methods with McCabe complexity of 25 or more.

    A function's complexity is one plus the decision points of its body
    (see ``_complexity``), which is the number ruff's C901 reports; a nested
    function counts on its own and inside the function around it, as in ruff.
    """
    sites = []
    for sf in files:
        if not is_marketplace(sf):
            continue
        for node in ast.walk(sf.tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                complexity = 1 + _complexity(node.body)
                if complexity >= limit:
                    sites.append(site(sf, node, f"{node.name} ({complexity})"))
    return sorted(sites, key=lambda s: s.where)


# --------------------------------------------------------------------------
# M11


class _CILoader(yaml.SafeLoader):
    pass


def _reference(loader: yaml.SafeLoader, node: yaml.SequenceNode) -> list:
    """GitLab's ``!reference [job, key]``, read as the plain list it is written as."""
    return loader.construct_sequence(node)


_CILoader.add_constructor("!reference", _reference)


def _scripts(value) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, list):
        for item in value:
            yield from _scripts(item)
    elif isinstance(value, dict):
        for item in value.values():
            yield from _scripts(item)


def type_checked_files(ci_text: str, root: Path = ROOT) -> list[str]:
    """M11: marketplace production files that a ``ty check`` command in CI covers.

    Reads every ``script`` string of ``.gitlab-ci.yml``. In a command that
    runs ``ty check``, each argument that is not an option is a path; a path
    inside ``src/waldur_mastermind/marketplace/`` counts with every
    production ``.py`` file it names or contains.
    """
    config = yaml.load(ci_text, Loader=_CILoader) or {}
    marketplace = root / "src" / "waldur_mastermind" / "marketplace"
    covered: set[str] = set()
    for job in config.values() if isinstance(config, dict) else ():
        if not isinstance(job, dict):
            continue
        for key in ("before_script", "script", "after_script"):
            for command in _scripts(job.get(key)):
                if "ty check" not in command:
                    continue
                tokens = shlex.split(command.replace("\\\n", " "))
                if "ty" not in tokens:
                    continue
                # Skips ``ty`` and its ``check`` subcommand.
                for token in tokens[tokens.index("ty") + 2 :]:
                    if token.startswith("-"):
                        continue
                    path = (root / token).resolve()
                    if not in_dir(path, marketplace):
                        continue
                    candidates = [path] if path.is_file() else path.rglob("*.py")
                    for candidate in candidates:
                        parts = candidate.relative_to(root).parts
                        if "tests" in parts or "migrations" in parts:
                            continue
                        covered.add(str(candidate.relative_to(root)))
    return sorted(covered)


# --------------------------------------------------------------------------
# M12


def resolve_symbol(dotted: str) -> bool:
    """Whether ``dotted`` names a marketplace module, or a top-level name in one.

    ``dotted`` is relative to the marketplace (``orders.services.place_order``)
    or absolute. A ``Class.attribute`` after the module is checked in the
    class body.
    """
    parts = dotted.removeprefix(MP + ".").split(".")
    for split in range(len(parts), 0, -1):
        base = MP_DIR.joinpath(*parts[:split])
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                rest = parts[split:]
                if not rest:
                    return True
                scope: list[ast.stmt] = ast.parse(candidate.read_text()).body
                for name in rest:
                    found = None
                    for node in scope:
                        if (
                            isinstance(
                                node,
                                (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                            )
                            and node.name == name
                        ):
                            found = node
                        elif isinstance(node, ast.Assign) and any(
                            isinstance(t, ast.Name) and t.id == name
                            for t in node.targets
                        ):
                            found = node
                        elif (
                            isinstance(node, ast.AnnAssign)
                            and isinstance(node.target, ast.Name)
                            and node.target.id == name
                        ):
                            found = node
                    if found is None:
                        return False
                    scope = getattr(found, "body", [])
                return True
    return False


def _looks_like_symbol(span: str) -> bool:
    parts = span.split(".")
    return len(parts) > 1 and all(part.isidentifier() for part in parts)


def context_documents(context_map: ContextMap) -> dict[str, list[str]]:
    """M12: contexts whose ``CONTEXT.md`` exists and names only code that exists.

    A context's file is ``<lead package>/CONTEXT.md``, the lead package being
    the first one its row of the context table lists (plus Pricing, which has
    no row). Every inline code span in it that is a dotted name starting with
    a marketplace package or module (``orders.services.place_order``) must
    resolve to a module or a top-level name in one. Returns the problems of
    each context; a context with none passes.
    """
    leads = {**context_map.leads, **EXTRA_CONTEXT_LEADS}
    packages = {path.stem for path in MP_DIR.iterdir()}
    problems: dict[str, list[str]] = {}
    for context, lead in sorted(leads.items()):
        document = MP_DIR / lead / "CONTEXT.md"
        if not document.is_file():
            problems[context] = [f"no {document.relative_to(ROOT)}"]
            continue
        missing = []
        for span in code_spans(document.read_text()):
            if not _looks_like_symbol(span):
                continue
            head = span.removeprefix(MP + ".").split(".")[0]
            if span.startswith(MP + ".") or head in packages:
                if not resolve_symbol(span):
                    missing.append(f"`{span}` does not resolve")
        problems[context] = missing
    return problems


# --------------------------------------------------------------------------
# M13


# Entry points beside the app shell's modules: a management command or a
# template tag uses a context's code the way its urls do.
ENTRY_POINT_PACKAGES = {"management", "templatetags"}


@dataclass(frozen=True, order=True)
class Symbol:
    """A top-level name of a module; ``name`` None stands for the module's own statements."""

    module: str
    name: str | None


def is_http_module(sf: SourceFile, context_map: ContextMap) -> bool:
    """Whether a module is the HTTP layer of a marketplace context.

    Views (``views*.py``), serializers (a name that starts or ends with
    ``serializers``) and filters (``filters*.py``) inside a context's
    package. The app shell's composed viewsets belong to no context.
    """
    if context_map.context_of(sf.module) is None:
        return False
    stem = sf.path.stem
    return stem.startswith(("views", "serializers", "filters")) or stem.endswith(
        "serializers"
    )


def _defined_names(statement: ast.stmt) -> list[str]:
    if isinstance(statement, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
        return [statement.name]
    if isinstance(statement, ast.Assign):
        return [
            target.id for target in statement.targets if isinstance(target, ast.Name)
        ]
    if isinstance(statement, ast.AnnAssign) and isinstance(statement.target, ast.Name):
        return [statement.target.id]
    return []


@dataclass
class SymbolGraph:
    """Every top-level symbol of ``src/`` and who references it.

    ``consumers[s]`` holds the symbols whose definition mentions ``s``: by a
    name or an attribute chain the file's imports bind to it, through any
    re-export (``from a import X`` in ``b`` makes ``b.X`` mean ``a.X``), or by
    a string that spells its dotted path. A module's statements that define
    nothing (``router.register(...)``, ``signal.connect(...)``) are the
    module's own node, ``Symbol(module, None)``.
    """

    definitions: dict[Symbol, tuple[SourceFile, ast.stmt]]
    consumers: dict[Symbol, set[Symbol]]

    @classmethod
    def build(cls, files: list[SourceFile]) -> SymbolGraph:
        modules = {sf.module for sf in files}
        definitions: dict[Symbol, tuple[SourceFile, ast.stmt]] = {}
        aliases: dict[tuple[str, str], str] = {}
        for sf in files:
            for statement in sf.tree.body:
                for name in _defined_names(statement):
                    definitions[Symbol(sf.module, name)] = (sf, statement)
                if isinstance(statement, ast.ImportFrom):
                    base = absolute_module(sf, statement.level, statement.module)
                    for alias in statement.names:
                        if alias.name != "*":
                            aliases[(sf.module, alias.asname or alias.name)] = (
                                f"{base}.{alias.name}"
                            )
                elif isinstance(statement, ast.Import):
                    for alias in statement.names:
                        if alias.asname:
                            aliases[(sf.module, alias.asname)] = alias.name

        def resolve(dotted: str, depth: int = 0) -> Symbol | None:
            parts = dotted.split(".")
            for split in range(len(parts) - 1, 0, -1):
                module = ".".join(parts[:split])
                if module not in modules:
                    continue
                name, rest = parts[split], parts[split + 1 :]
                if Symbol(module, name) in definitions:
                    return Symbol(module, name)
                target = aliases.get((module, name))
                if target is not None and depth < 10:
                    return resolve(".".join([target, *rest]), depth + 1)
                return None
            return None

        consumers: dict[Symbol, set[Symbol]] = collections.defaultdict(set)
        for sf in files:
            names = Names(sf)
            bindings = names.bindings
            for statement in sf.tree.body:
                for name in _defined_names(statement):
                    bindings[name] = f"{sf.module}.{name}"
            for statement in sf.tree.body:
                if isinstance(statement, (ast.Import, ast.ImportFrom)):
                    continue
                defined = _defined_names(statement)
                sources = [Symbol(sf.module, name) for name in defined] or [
                    Symbol(sf.module, None)
                ]
                for node in ast.walk(statement):
                    if isinstance(node, (ast.Name, ast.Attribute)):
                        dotted = names.qualify(node)
                    elif (
                        isinstance(node, ast.Constant)
                        and isinstance(node.value, str)
                        and "." in node.value
                        and all(part.isidentifier() for part in node.value.split("."))
                    ):
                        dotted = node.value
                    else:
                        continue
                    if not dotted:
                        continue
                    target = resolve(dotted)
                    if target is None:
                        continue
                    for each in sources:
                        if each != target:
                            consumers[target].add(each)
        return cls(definitions, consumers)


@dataclass
class Cohesion:
    dead: list[Site]
    misplaced: dict[str, list[Site]]  # target context -> symbols


# The composition root and URLconfs: a symbol they reach is served from where
# it is defined, unlike one another app imports.
WIRING_PACKAGES = ("waldur_core.server",)


def is_wiring(module: str) -> bool:
    return module.rsplit(".", 1)[-1] == "urls" or any(
        in_package(module, package) for package in WIRING_PACKAGES
    )


def http_cohesion(files: list[SourceFile], context_map: ContextMap) -> Cohesion:
    """M13: HTTP-layer symbols of a context that the context itself never uses.

    For every top-level symbol of a context's views, serializers and filters,
    walks its consumers transitively through the same context's HTTP layer.
    It is used at home when the walk reaches anything else of that context
    (its ``urls``, ``tasks``, ``handlers``, models, a module-level statement
    such as ``pre_serializer_fields.connect``), the app shell (composed
    viewsets, ``apps.py``, management commands), the kernel, or wiring
    outside the marketplace (a URLconf, ``waldur_core.server``). Otherwise it
    is:

    - dead, when nothing in production reaches it at all (tests do not
      count);
    - misplaced, when other contexts reach it: it belongs in the one context
      that uses it, or in ``shared`` when several do. An app outside the
      marketplace that uses it too does not keep it here, since the app can
      import it from where it belongs;
    - published API, and left alone, when only apps outside the marketplace
      use it.

    A symbol that is subclassed or reused downstream but also used at home
    is neither. The walk is exact over the AST: no names are guessed.
    """
    graph = SymbolGraph.build(files)
    http_modules = {
        sf.module: context_map.context_of(sf.module)
        for sf in files
        if is_http_module(sf, context_map)
    }
    dead: list[Site] = []
    misplaced: dict[str, list[Site]] = collections.defaultdict(list)
    for symbol, (sf, statement) in sorted(graph.definitions.items()):
        home_context = http_modules.get(symbol.module)
        if home_context is None:
            continue
        home = False
        external = False
        foreign: set[str] = set()
        seen = {symbol}
        stack = [symbol]
        while stack and not home:
            for consumer in graph.consumers.get(stack.pop(), ()):
                if not in_package(consumer.module, MP):
                    if is_wiring(consumer.module):
                        home = True  # routed or configured: it is served
                        break
                    # Keeps the symbol alive, but says nothing about which
                    # context it belongs to: an app outside the marketplace
                    # can import it from wherever it lives.
                    external = True
                    continue
                context = context_map.context_of(consumer.module)
                if context is None or context[1] in ENTRY_POINT_PACKAGES:
                    home = True
                    break
                if context[1] != home_context[1]:
                    foreign.add(context[1])
                    continue
                if consumer.name is None or consumer.module not in http_modules:
                    home = True
                    break
                if consumer not in seen:
                    seen.add(consumer)
                    stack.append(consumer)
        if home or (external and not foreign):
            continue
        where = f"{sf.rel}:{statement.lineno}"
        if not foreign:
            dead.append(Site(where, symbol.name or ""))
        else:
            target = foreign.pop() if len(foreign) == 1 else "shared"
            misplaced[target].append(
                Site(where, f"{symbol.name} ({home_context[1]} -> {target})")
            )
    return Cohesion(dead, dict(misplaced))


# --------------------------------------------------------------------------
# Collection


def collect(*, with_django: bool = True) -> list[Metric]:
    files = production_files()
    doc_text = MODULARIZATION_DOC.read_text()
    context_map = ContextMap.from_doc(doc_text)
    composed_modules = {
        f"{MP}.{span}"
        for cells in markdown_table(doc_text, "Route")
        if len(cells) > 1
        for span in code_spans(cells[1])
    }
    tach = load_tach()
    module_paths = list(tach)
    metrics = []

    m = Metric("M1", "Order built outside orders/services/", "0")
    sites = order_constructions(files)
    m.lower("order_constructions", len(sites))
    m.details["order_constructions"] = sites
    metrics.append(m)

    m = Metric(
        "M2",
        "transaction.atomic and model writes in marketplace views and serializers",
        "<= 6 and 0",
    )
    found = http_transactions(files, composed_modules)
    m.lower("http_transactions", sum(map(len, found.values())))
    m.info.update({kind: len(sites) for kind, sites in found.items()})
    m.details.update(found)
    writes = http_model_writes(files, composed_modules)
    m.lower("http_model_writes", sum(map(len, writes.values())))
    m.info.update({f"writes_in_{kind}": len(sites) for kind, sites in writes.items()})
    m.details.update({f"writes_in_{kind}": sites for kind, sites in writes.items()})
    metrics.append(m)

    m = Metric("M3", "Model-signal handlers on Resource, Order and Offering", "<= 20")
    registrations = model_signal_registrations(files)
    record_signal_handlers(m, registrations)
    trackers = tracker_calls(files)
    m.lower("tracker_calls", len(trackers))
    m.info["unresolved_dynamic_registrations"] = len(registrations.unresolved)
    m.details.update(registrations.by_model)
    m.details["unresolved"] = registrations.unresolved
    m.details["tracker_calls"] = trackers
    metrics.append(m)

    m = Metric("M4", "Extension mechanisms in use, and untyped hook slots", "3 and 0")
    mechanisms = extension_mechanisms(files)
    m.lower("mechanisms_in_use", sum(1 for sites in mechanisms.values() if sites))
    hooks_file = next(sf for sf in files if sf.module == f"{MP}.hooks")
    slots = hook_slots(hooks_file)
    m.lower("untyped_hook_slots", sum(slots.values()))
    m.info.update({name: len(sites) for name, sites in sorted(mechanisms.items())})
    m.info["hook_slots_total"] = len(slots)
    m.details.update(mechanisms)
    m.details["untyped_hook_slots"] = [
        Site(hooks_file.rel, name) for name, untyped in slots.items() if untyped
    ]
    metrics.append(m)

    m = Metric("M5", "Imports of marketplace internals from other apps", "0 unignored")
    found = external_imports(files)
    m.lower("bypass_imports", len(found["bypass"]))
    m.info["read_model_imports"] = len(found["read_model"])
    m.info["public_imports"] = len(found["public"])
    by_app = collections.Counter(
        ".".join(Path(s.where.split(":")[0]).relative_to("src").parts[:2])
        for s in found["bypass"]
    )
    m.details["bypass"] = found["bypass"]
    m.details["bypass_by_app"] = [
        Site(app, str(count)) for app, count in by_app.most_common()
    ]
    metrics.append(m)

    m = Metric("M6", "Writes to Order, Resource, Offering from other apps", "0")
    found = external_mutations(files)
    m.lower("manager_mutations", len(found["manager"]))
    m.lower("instance_writes", len(found["instance"]))
    m.details.update(found)
    metrics.append(m)

    m = Metric("M7", "Marketplace modules in a cycle between contexts", "0")
    cyclic = cross_context_cycles(tach, context_map)
    back_edges = back_edge_imports(files, module_paths, context_map)
    m.lower("modules_in_cross_context_cycles", len(cyclic))
    m.lower("back_edge_imports", len(back_edges))
    unmapped = context_map.unmapped_packages()
    if unmapped:
        m.info["packages_missing_from_context_table"] = ", ".join(unmapped)
    m.details["modules"] = [Site(module, "") for module in cyclic]
    m.details["back_edges"] = back_edges
    metrics.append(m)

    m = Metric("M8", "Hidden ORM reaches into a higher layer", "0")
    if with_django:
        pairs, reaches = upward_orm_reaches()
        m.lower("upward_pairs", len(pairs))
        m.lower("upward_reaches", len(reaches))
        m.details["pairs"] = [Site(f"{s} -> {t}", "") for s, t in pairs]
        m.details["reaches"] = reaches
    metrics.append(m)

    m = Metric(
        "M9", "Marketplace files longer than 1 500 / 2 000 lines", "0 over 1 500"
    )
    found = oversized_files(files)
    m.lower("files_over_2000_lines", len(found[2000]))
    m.lower("files_over_1500_lines", len(found[1500]))
    m.details["over_1500"] = found[1500]
    metrics.append(m)

    m = Metric(
        "M10",
        f"Functions with complexity >= {COMPLEXITY_LIMIT} (>= {COMPLEXITY_WATCH})",
        "<= 5 (<= 10)",
    )
    sites = complexity_hotspots(files)
    m.lower("complex_functions", len(sites))
    # Ratcheted too: with nothing left at 25, a function can grow to 24
    # unnoticed, and the next split of a hotspot has nowhere to start from.
    watched = complexity_hotspots(files, COMPLEXITY_WATCH)
    m.lower("complex_functions_15", len(watched))
    m.details["complex_functions"] = sites
    m.details["complex_functions_15"] = watched
    metrics.append(m)

    m = Metric(
        "M11", "Marketplace files ty checks in CI", "all services, events, pricing"
    )
    covered = type_checked_files(CI_FILE.read_text())
    m.higher("type_checked_files", len(covered))
    m.details["files"] = [Site(path, "") for path in covered]
    metrics.append(m)

    m = Metric("M12", "Contexts with a verified CONTEXT.md", "every context")
    problems = context_documents(context_map)
    m.higher("verified_contexts", sum(1 for issues in problems.values() if not issues))
    m.info["contexts"] = len(problems)
    m.details["problems"] = [
        Site(context, "; ".join(issues))
        for context, issues in problems.items()
        if issues
    ]
    metrics.append(m)

    m = Metric("M13", "HTTP-layer symbols their own context never uses", "0 and 0")
    cohesion = http_cohesion(files, context_map)
    misplaced = [s for sites in cohesion.misplaced.values() for s in sites]
    m.lower("dead_http_symbols", len(cohesion.dead))
    m.lower("misplaced_http_symbols", len(misplaced))
    m.info.update(
        {
            f"to {target}": len(sites)
            for target, sites in sorted(cohesion.misplaced.items())
        }
    )
    m.details["dead"] = cohesion.dead
    m.details["misplaced"] = misplaced
    metrics.append(m)

    return metrics


# --------------------------------------------------------------------------
# Baseline and ratchet


def to_json(metrics: list[Metric]) -> dict:
    return {
        "about": (
            "Architecture metrics of waldur_mastermind.marketplace, epic #1486. "
            "Written by scripts/marketplace_metrics.py --write; CI runs --check."
        ),
        "metrics": {
            m.id: {
                "title": m.title,
                "target": m.target,
                "ratchet": {
                    key: {"value": value, "better": better}
                    for key, (value, better) in m.ratchet.items()
                },
                "info": dict(m.info),
            }
            for m in metrics
        },
    }


@dataclass
class Comparison:
    worse: list[str] = field(default_factory=list)
    better: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.worse and not self.better


def compare(baseline: dict, current: dict) -> Comparison:
    """Compare every ratcheted number of ``current`` with ``baseline``.

    A number is worse when it moved against its ``better`` direction, and
    better when it moved with it. A number the baseline does not hold yet
    counts as better: the baseline has to be written to include it.
    """
    result = Comparison()
    old_metrics = baseline.get("metrics", {})
    for metric_id, metric in current["metrics"].items():
        old_ratchet = old_metrics.get(metric_id, {}).get("ratchet", {})
        for key, entry in metric["ratchet"].items():
            label = f"{metric_id}.{key}"
            if key not in old_ratchet:
                result.better.append(f"{label}: new, {entry['value']}")
                continue
            old, new = old_ratchet[key]["value"], entry["value"]
            if new == old:
                continue
            improved = new < old if entry["better"] == LOWER else new > old
            (result.better if improved else result.worse).append(
                f"{label}: {old} -> {new}"
            )
    return result


def _site_order(each: Site) -> tuple[str, int, str]:
    path, _, line = each.where.rpartition(":")
    if line.isdigit():
        return path, int(line), each.text
    return each.where, 0, each.text


def print_summary(metrics: list[Metric], details: bool) -> None:
    for m in metrics:
        values = ", ".join(f"{key} {value}" for key, (value, _) in m.ratchet.items())
        print(f"{m.id:4} {m.title}: {values or 'skipped'} (target {m.target})")
        if m.info:
            info = ", ".join(f"{key} {value}" for key, value in m.info.items())
            print(f"     {info}")
        if details:
            for key, sites in m.details.items():
                if not sites:
                    continue
                print(f"     {key}:")
                for each in sorted(sites, key=_site_order):
                    print(f"       - {each}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Compare with the baseline")
    mode.add_argument("--write", action="store_true", help="Rewrite the baseline")
    mode.add_argument("--json", action="store_true", help="Print the metrics as JSON")
    parser.add_argument(
        "--details", action="store_true", help="List every counted site"
    )
    args = parser.parse_args(argv)

    metrics = collect()
    current = to_json(metrics)

    if args.json:
        print(json.dumps(current, indent=2))
        return 0
    print_summary(metrics, args.details)

    if args.write:
        BASELINE.parent.mkdir(parents=True, exist_ok=True)
        BASELINE.write_text(json.dumps(current, indent=2) + "\n")
        print(f"\nWrote {BASELINE.relative_to(ROOT)}")
        return 0

    if args.check:
        if not BASELINE.exists():
            print(f"\n{BASELINE.relative_to(ROOT)} is missing: run --write.")
            return 1
        comparison = compare(json.loads(BASELINE.read_text()), current)
        if comparison.worse:
            print("\nWorse than the baseline:")
            for line in comparison.worse:
                print(f"  - {line}")
        if comparison.better:
            print("\nBetter than the baseline, which still holds the old numbers:")
            for line in comparison.better:
                print(f"  - {line}")
        if not comparison.ok:
            print(
                "\nFix what got worse (run with --details to see every site). "
                "If the changes are intended improvements, record them: "
                "uv run python scripts/marketplace_metrics.py --write, and "
                "commit docs/architecture/marketplace-metrics.json."
            )
            return 1
        print("\nEvery metric matches the baseline.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
