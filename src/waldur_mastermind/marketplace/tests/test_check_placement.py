"""Domain checks live in their aggregate's ``*_checks`` module, and only check.

See "Where code goes" in docs/guides/modularization.md. A rule of an
aggregate is ``<aggregate>_checks.py`` (``orders/order_checks.py``,
``resources/resource_checks.py``, ``catalog/offering_checks.py``); HTTP
adapters, ``utils``, ``permissions`` and the commands call it rather than
define it. A ``*_checks`` module checks and cleans: it never saves a row,
calls a state transition, publishes an event or registers an ``on_commit``
callback.
"""

from __future__ import annotations

import ast
from pathlib import Path

from django.apps import apps
from django.test import SimpleTestCase

MP_DIR = Path(__file__).resolve().parents[1]
CONTEXT_PACKAGES = ("orders", "resources", "catalog")

# Where a module-level function with one of these prefixes is a rule out of place.
CHECK_PREFIXES = ("check_", "validate_", "ensure_")
# serializers.py may hold check_ helpers of its own request shape, and
# permissions.py check_*_permission predicates; only a module-level validate_
# there is a domain rule.
VALIDATE_ONLY_PREFIXES = ("validate_",)

# A check that saves on purpose, inside a transaction it always rolls back:
# the processor's own serializer is the quota check.
ROLLED_BACK = {
    ("orders/order_checks.py", "check_quotas"),
}

WRITE_CALLS = frozenset(
    {
        "save",
        "delete",
        "bulk_create",
        "bulk_update",
        "update_or_create",
        "get_or_create",
        "on_commit",
        "publish",
    }
)


def _rel(path: Path) -> str:
    return path.relative_to(MP_DIR).as_posix()


def _adapter_modules():
    for package in CONTEXT_PACKAGES:
        root = MP_DIR / package
        for name in (
            "views.py",
            "utils.py",
            "services.py",
            "serializers.py",
            "permissions.py",
        ):
            if (root / name).exists():
                yield root / name
        for sub in ("services", "views", "serializers"):
            if (root / sub).is_dir():
                yield from sorted((root / sub).glob("*.py"))


def rule_sites() -> set[tuple[str, str]]:
    """Module-level rules defined outside a ``*_checks`` module."""
    sites = set()
    for path in _adapter_modules():
        validate_only = path.name in (
            "serializers.py",
            "permissions.py",
        ) or path.parent.name == ("serializers")
        prefixes = VALIDATE_ONLY_PREFIXES if validate_only else CHECK_PREFIXES
        for node in ast.parse(path.read_text()).body:
            if isinstance(node, ast.FunctionDef) and node.name.startswith(prefixes):
                sites.add((_rel(path), node.name))
    return sites


def _transition_names() -> set[str]:
    names = set()
    for model in apps.get_app_config("marketplace").get_models():
        for cls in model.__mro__:
            for name, attr in vars(cls).items():
                if hasattr(attr, "_django_fsm"):
                    names.add(name)
    return names


def write_sites() -> set[tuple[str, str]]:
    """Functions of a ``*_checks`` module that write, transition or publish."""
    forbidden = WRITE_CALLS | _transition_names()
    sites = set()
    for path in sorted(MP_DIR.glob("*/*_checks.py")):
        for node in ast.parse(path.read_text()).body:
            if not isinstance(node, ast.FunctionDef):
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call) or not isinstance(
                    call.func, ast.Attribute
                ):
                    continue
                attr = call.func.attr
                creates = attr == "create" and (
                    isinstance(call.func.value, ast.Attribute)
                    and call.func.value.attr == "objects"
                )
                if attr in forbidden or creates:
                    sites.add((_rel(path), node.name))
                    break
    return sites


class CheckPlacementTest(SimpleTestCase):
    def test_rules_live_in_a_checks_module(self):
        found = sorted(rule_sites())
        self.assertEqual(
            found,
            [],
            "Move these rules to their aggregate's *_checks module and name "
            "them check_*/clean_* (docs/guides/modularization.md):\n"
            + "\n".join(f"  {path}: {name}" for path, name in found),
        )

    def test_checks_modules_do_not_write(self):
        found = sorted(write_sites() - ROLLED_BACK)
        self.assertEqual(
            found,
            [],
            "A *_checks module only checks; move the write, transition or "
            "event of these functions to the command that calls them:\n"
            + "\n".join(f"  {path}: {name}" for path, name in found),
        )

    def test_rolled_back_checks_still_write(self):
        stale = sorted(ROLLED_BACK - write_sites())
        self.assertEqual(
            stale, [], "These checks no longer write; drop them from ROLLED_BACK."
        )
