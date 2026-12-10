"""Domain checks live in their aggregate's ``*_checks`` module, and only check.

See "Where code goes" in docs/guides/modularization.md. A rule of an
aggregate is ``<aggregate>_checks.py`` (``orders/order_checks.py``,
``catalog/offering_checks.py``); HTTP adapters, ``utils`` and the commands
call it rather than define it. A ``*_checks`` module checks and cleans: it
never saves a row, calls a state transition, publishes an event or registers
an ``on_commit`` callback.

Each list of sites not yet moved shrinks as the move goes on and is never
added to.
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
# serializers.py may hold check_ helpers of its own request shape; only a
# module-level validate_ there is a domain rule.
SERIALIZER_PREFIXES = ("validate_",)

# Rules still to move: to resources/resource_checks.py, a Resource's rules;
# to orders/order_checks.py, an Order's.
NOT_YET_MOVED = {
    # Checks a resource's backend id against its offering's format.
    ("catalog/utils.py", "validate_backend_id_format"),
    ("orders/services/execution.py", "check_creation_end_date_not_reached"),
    ("orders/services/placement.py", "check_availability"),
    ("orders/services/placement.py", "check_new_order"),
    ("orders/services/placement.py", "check_order"),
    ("orders/services/placement.py", "check_pending_order_edit"),
    ("orders/services/placement.py", "check_quotas"),
    ("orders/services/placement.py", "validate_prepaid_duration_against_component"),
    ("orders/utils.py", "check_pending_order_exists"),
    ("orders/utils.py", "validate_order"),
    ("orders/utils.py", "validate_unique_order_values"),
    ("resources/services.py", "check_pending_termination"),
    ("resources/services.py", "ensure_operations_allowed"),
    ("resources/utils.py", "validate_backend_id"),
    ("resources/utils.py", "validate_backend_id_uniqueness"),
    ("resources/utils.py", "validate_end_date"),
    ("resources/utils.py", "validate_end_date_for_resource"),
    ("resources/utils.py", "validate_reallocation"),
    ("resources/utils.py", "validate_requested_limit_increase_only"),
    ("resources/utils.py", "validate_source_component"),
    ("resources/utils.py", "validate_source_resource"),
    ("resources/utils.py", "validate_target_allocation"),
    ("resources/utils.py", "validate_unique_option_changes"),
    ("resources/views.py", "check_end_date_change_for_prepaid"),
    ("resources/views.py", "check_order_creation_permission_for_limit_change_request"),
    ("resources/views.py", "check_prepaid_resource"),
}

# Writes still in a *_checks module, to move to the commands that settle
# an order (orders.services.execution) or record a consent.
WRITES_NOT_YET_MOVED = {
    ("orders/order_checks.py", "_apply_limit_change"),
    ("orders/order_checks.py", "_apply_plan_switch"),
    ("orders/order_checks.py", "apply_provider_approval_attributes"),
    ("orders/order_checks.py", "confirm_offering_consent"),
    ("orders/order_checks.py", "resource_erred_on_backend"),
    ("orders/order_checks.py", "resource_recovered_on_backend"),
    ("orders/order_checks.py", "settle_failed_resource_state"),
}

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
        for name in ("views.py", "utils.py", "services.py", "serializers.py"):
            if (root / name).exists():
                yield root / name
        for sub in ("services", "views", "serializers"):
            if (root / sub).is_dir():
                yield from sorted((root / sub).glob("*.py"))


def rule_sites() -> set[tuple[str, str]]:
    """Module-level rules defined outside a ``*_checks`` module."""
    sites = set()
    for path in _adapter_modules():
        is_serializers = path.name == "serializers.py" or path.parent.name == (
            "serializers"
        )
        prefixes = SERIALIZER_PREFIXES if is_serializers else CHECK_PREFIXES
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
        new = sorted(rule_sites() - NOT_YET_MOVED)
        self.assertEqual(
            new,
            [],
            "Move these rules to their aggregate's *_checks module and name "
            "them check_*/clean_* (docs/guides/modularization.md):\n"
            + "\n".join(f"  {path}: {name}" for path, name in new),
        )

    def test_moved_rules_leave_the_list(self):
        stale = sorted(NOT_YET_MOVED - rule_sites())
        self.assertEqual(
            stale, [], "These sites are gone; drop them from NOT_YET_MOVED."
        )

    def test_checks_modules_do_not_write(self):
        new = sorted(write_sites() - WRITES_NOT_YET_MOVED - ROLLED_BACK)
        self.assertEqual(
            new,
            [],
            "A *_checks module only checks; move the write, transition or "
            "event of these functions to the command that calls them:\n"
            + "\n".join(f"  {path}: {name}" for path, name in new),
        )

    def test_moved_writes_leave_the_list(self):
        stale = sorted(WRITES_NOT_YET_MOVED - write_sites())
        self.assertEqual(
            stale, [], "These sites are gone; drop them from WRITES_NOT_YET_MOVED."
        )
