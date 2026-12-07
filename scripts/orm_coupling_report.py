#!/usr/bin/env python
"""Report the dependencies between modules that the ORM creates and tach does not see.

``tach check`` reads imports. A module that imports only its own models still
reaches other modules' models through the ORM: a lookup such as
``filter(resource__offering__customer=...)``, a reverse accessor such as
``plan.resource_set``, a serializer ``source="resource.offering.name"``, or a
foreign key declared by name (``ForeignKey("OfferingTemplate")``). None of
these is an import, so none of them needs a ``depends_on`` entry.

This script finds them and compares each with ``tach.toml``. A reach from
module A into a model of module B is *hidden* when A does not declare B in its
``depends_on`` (directly; utility modules count as declared). Hidden reaches
are what the report lists: dependencies the module graph does not show. A
reach into a higher layer is marked *upward*: ``tach check`` would refuse it
as an import.

How a reach is found, per production file under ``src/`` (tests and
migrations are skipped):

* **Lookups**: keyword names of ``filter``, ``exclude``, ``get``, ``Q`` and
  the other queryset methods, and the string arguments of ``values``,
  ``order_by``, ``select_related``, ``prefetch_related``, ``F``, ``OuterRef``,
  ``Count`` and similar. A lookup's model is not known statically, so it is
  resolved on every model of the file's module and of the modules it depends
  on; it is reported only when *every* model it resolves on reaches a module
  that is not declared. That keeps false positives out at the cost of missing
  some lookups. A lookup that ends on a relation (``filter(offering=x)``,
  ``values("resource")``) compares the foreign key's column and joins nothing,
  so the model at its end is not counted, except in ``select_related`` and
  ``prefetch_related``, which load it.
* **Reverse accessors**: an attribute named after a reverse relation
  (``resource_set``, a ``related_name``) of one of the module's own models,
  whose declaring model is in an undeclared module. Only names with an
  underscore count: a one-word accessor (``actions``, ``projects``) is too
  likely to be some other object's attribute.
* **Model lookups by name**: ``apps.get_model("app_label", "Model")``.
* **Serializer sources**: ``source="a.b.c"``, resolved like a lookup.
* **Foreign keys**: a model whose relation points to a model of a module it
  does not declare.

Usage::

    DJANGO_SETTINGS_MODULE=waldur_core.server.base_settings \\
        uv run python scripts/orm_coupling_report.py [--scope waldur_mastermind.marketplace] [--details]

``--scope`` limits the report to reaches whose source and target modules are
both the given module or inside it. Without ``--details`` it prints the matrix only.
"""

import argparse
import ast
import collections
import os
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = ROOT / "src"

# Queryset and expression calls whose keyword names are lookups.
KWARG_LOOKUP_CALLS = {
    "filter",
    "exclude",
    "get",
    "get_or_create",
    "update_or_create",
    "Q",
}
# Calls whose string positional arguments are lookups.
ARG_LOOKUP_CALLS = {
    "values",
    "values_list",
    "order_by",
    "select_related",
    "prefetch_related",
    "only",
    "defer",
    "distinct",
    "F",
    "OuterRef",
    "Count",
    "Sum",
    "Max",
    "Min",
    "Avg",
    "Prefetch",
    "ArrayAgg",
    "StringAgg",
}
# Of those, the calls that load the related model, not only its key.
LOADING_CALLS = {"select_related", "prefetch_related", "Prefetch"}


def load_tach():
    config = tomllib.loads((ROOT / "tach.toml").read_text())
    modules = {}
    utility = set()
    layer_rank = {name: rank for rank, name in enumerate(config.get("layers", []))}
    layers = {}
    for module in config["modules"]:
        if "layer" in module:
            # Layers are listed top first: a lower rank is a higher layer.
            layers[module["path"]] = layer_rank.get(module["layer"])
        path = module["path"]
        modules[path] = {
            dep if isinstance(dep, str) else dep["path"]
            for dep in module.get("depends_on", [])
        }
        if module.get("utility"):
            utility.add(path)
    return modules, utility, layers


def owner(dotted, module_paths):
    """The tach module that owns the dotted name: the longest matching path."""
    best = None
    for path in module_paths:
        if dotted == path or dotted.startswith(path + "."):
            if best is None or len(path) > len(best):
                best = path
    return best


def setup_django():
    sys.path.insert(0, str(SRC))
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "waldur_core.server.base_settings")
    import django

    django.setup()
    from django.apps import apps

    return apps


def relation_step(model, name):
    """The model reached from ``model`` through the relation ``name``, or None
    when ``name`` is not a relation of the model (a plain field, a transform
    such as ``in`` or ``year``, or not a field at all)."""
    from django.core.exceptions import FieldDoesNotExist

    try:
        field = model._meta.get_field(name)
    except FieldDoesNotExist:
        # A reverse relation is reached by its query name, which
        # get_field only knows when it equals the accessor's name.
        for field in model._meta.get_fields():
            if (
                field.is_relation
                and field.auto_created
                and not field.concrete
                and field.field.related_query_name() == name
            ):
                return field.related_model
        return None
    if not field.is_relation or isinstance(field.related_model, str):
        return None
    return field.related_model


def walk(model, segments, loads=False):
    """The models a path of relation names passes through after ``model``,
    or None when its first segment is not a relation or a field of ``model``.
    A path that ends on a relation only compares its key, so the last model is
    left out unless ``loads``."""
    from django.core.exceptions import FieldDoesNotExist

    first = segments[0]
    try:
        model._meta.get_field(first)
    except FieldDoesNotExist:
        if relation_step(model, first) is None:
            return None
    reached = []
    current = model
    for segment in segments:
        nxt = relation_step(current, segment)
        if nxt is None:
            break
        reached.append(nxt)
        current = nxt
    if reached and len(reached) == len(segments) and not loads:
        reached.pop()
    return reached


class FileScanner(ast.NodeVisitor):
    def __init__(self):
        self.lookups = []  # (lineno, kind, text)
        self.attributes = []  # (lineno, name)
        self.model_names = []  # (lineno, app_label, model_name)

    def visit_Call(self, node):
        func = node.func
        name = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else None
        )
        if name in KWARG_LOOKUP_CALLS:
            for keyword in node.keywords:
                if keyword.arg:
                    self.lookups.append((node.lineno, "lookup", keyword.arg))
        if name in ARG_LOOKUP_CALLS:
            for arg in node.args:
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    kind = "load" if name in LOADING_CALLS else "lookup"
                    self.lookups.append((node.lineno, kind, arg.value.lstrip("-?")))
        if (
            name == "get_model"
            and len(node.args) == 2
            and all(
                isinstance(arg, ast.Constant) and isinstance(arg.value, str)
                for arg in node.args
            )
        ):
            self.model_names.append(
                (node.lineno, node.args[0].value, node.args[1].value)
            )
        for keyword in node.keywords:
            if (
                keyword.arg == "source"
                and isinstance(keyword.value, ast.Constant)
                and isinstance(keyword.value.value, str)
                and "." in keyword.value.value
            ):
                self.lookups.append((node.lineno, "source", keyword.value.value))
        self.generic_visit(node)

    def visit_Attribute(self, node):
        self.attributes.append((node.lineno, node.attr))
        self.generic_visit(node)


def production_files():
    for path in sorted(SRC.rglob("*.py")):
        parts = path.relative_to(SRC).parts
        if "tests" in parts or "migrations" in parts:
            continue
        yield path


def is_upward(layers, source, target):
    """Whether ``target`` is in a higher tach layer than ``source``."""
    source_rank, target_rank = layers.get(source), layers.get(target)
    return (
        source_rank is not None
        and target_rank is not None
        and target_rank < source_rank
    )


def find_hidden(scope=""):
    """Find the hidden ORM reaches.

    Returns ``(hidden, layers)``: ``hidden`` maps a ``(source, target)`` module
    pair to its reaches, each a ``(where, kind, text)`` tuple; ``layers`` maps
    a module to its layer rank (lower is higher), for :func:`is_upward`.
    ``scope`` limits the search as ``--scope`` does.
    """
    modules, utility, layers = load_tach()
    module_paths = list(modules)
    apps = setup_django()

    models_by_module = collections.defaultdict(list)
    model_module = {}
    for model in apps.get_models():
        module = owner(model.__module__, module_paths)
        if module:
            models_by_module[module].append(model)
            model_module[model] = module

    def declared(source, target):
        return (
            target == source or target in modules.get(source, ()) or target in utility
        )

    def within(name):
        return not scope or name == scope or name.startswith(scope + ".")

    def in_scope(source, target):
        return within(source) and within(target)

    hidden = collections.defaultdict(list)  # (source, target) -> [(where, kind, text)]

    # Foreign keys to undeclared modules.
    for model, source in model_module.items():
        for field in model._meta.get_fields():
            if not field.is_relation or field.auto_created:
                continue
            target_model = field.related_model
            if target_model is None or isinstance(target_model, str):
                continue
            target = model_module.get(target_model)
            if target and not declared(source, target) and in_scope(source, target):
                hidden[(source, target)].append(
                    (
                        f"{model.__module__}.{model.__name__}",
                        "foreign key",
                        f"{field.name} -> {target_model.__name__}",
                    )
                )

    for path in production_files():
        dotted = ".".join(path.relative_to(SRC).with_suffix("").parts)
        dotted = dotted.removesuffix(".__init__")
        source = owner(dotted, module_paths)
        if source is None:
            continue
        candidates = list(models_by_module.get(source, ()))
        for dep in modules.get(source, ()):
            candidates.extend(models_by_module.get(dep, ()))
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        scanner = FileScanner()
        scanner.visit(tree)
        where_prefix = str(path.relative_to(ROOT))

        for lineno, app_label, model_name in scanner.model_names:
            try:
                model = apps.get_model(app_label, model_name)
            except LookupError:
                continue
            target = model_module.get(model)
            if target and not declared(source, target) and in_scope(source, target):
                hidden[(source, target)].append(
                    (
                        f"{where_prefix}:{lineno}",
                        "get_model",
                        f"{app_label}.{model_name}",
                    )
                )

        seen = set()
        for lineno, kind, text in scanner.lookups:
            segments = text.replace(".", "__").split("__")
            outcomes = []
            for model in candidates:
                reached = walk(model, segments, loads=kind == "load")
                if reached is None:
                    continue
                undeclared = {
                    model_module[m]
                    for m in reached
                    if m in model_module and not declared(source, model_module[m])
                }
                outcomes.append(undeclared)
            if not outcomes or any(not outcome for outcome in outcomes):
                continue
            for target in set.intersection(*outcomes):
                if in_scope(source, target) and (lineno, text, target) not in seen:
                    seen.add((lineno, text, target))
                    hidden[(source, target)].append(
                        (f"{where_prefix}:{lineno}", kind, text)
                    )

        # Reverse accessors of the module's own models.
        accessors = {}
        for model in models_by_module.get(source, ()):
            for field in model._meta.get_fields():
                if field.is_relation and field.auto_created and not field.concrete:
                    name = field.get_accessor_name()
                    target = model_module.get(field.related_model)
                    if name and "_" in name and target and not declared(source, target):
                        accessors[name] = target
        for lineno, name in scanner.attributes:
            target = accessors.get(name)
            if target and in_scope(source, target) and (lineno, name) not in seen:
                seen.add((lineno, name))
                hidden[(source, target)].append(
                    (f"{where_prefix}:{lineno}", "reverse accessor", name)
                )

    return hidden, layers


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument(
        "--scope",
        default="",
        help="Only reaches whose source and target modules are inside this module",
    )
    parser.add_argument(
        "--details", action="store_true", help="List every reach, not only counts"
    )
    args = parser.parse_args()

    hidden, layers = find_hidden(args.scope)

    def short(name):
        return name.removeprefix(args.scope).lstrip(".") or name

    if not hidden:
        print("No hidden ORM dependencies.")
        return

    total = sum(len(rows) for rows in hidden.values())
    print(
        f"# Hidden ORM dependencies\n\n{total} reaches over {len(hidden)} "
        "module pairs not declared in tach.toml.\n"
    )

    def upward(source, target):
        return is_upward(layers, source, target)

    upward_pairs = [pair for pair in hidden if upward(*pair)]
    if upward_pairs:
        print(
            f"{len(upward_pairs)} of the pairs reach a higher layer, which "
            "`tach check` would refuse as an import.\n"
        )
    print("| From | To | Upward | Reaches | Kinds |")
    print("|------|----|--------|---------|-------|")
    for (source, target), rows in sorted(
        hidden.items(), key=lambda item: (not upward(*item[0]), -len(item[1]))
    ):
        kinds = collections.Counter(kind for _, kind, _ in rows)
        kinds_text = ", ".join(f"{kind} {count}" for kind, count in kinds.most_common())
        mark = "yes" if upward(source, target) else ""
        print(
            f"| `{short(source)}` | `{short(target)}` | {mark} | {len(rows)} | {kinds_text} |"
        )
    if args.details:
        for (source, target), rows in sorted(hidden.items()):
            print(f"\n## `{short(source)}` → `{short(target)}`\n")
            for where, kind, text in sorted(rows):
                print(f"- `{where}` {kind}: `{text}`")


if __name__ == "__main__":
    main()
