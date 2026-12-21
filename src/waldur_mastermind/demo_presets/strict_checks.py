"""What ``import_structure --strict`` refuses before it writes anything: a section
no importer reads, a date none can parse, a reference to an object that is neither
in the file nor in Waldur. The importers drop such a value and carry on, which for
a role's expiry or a consent's revocation changes who has access."""

from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from django.apps import apps
from django.core.exceptions import FieldDoesNotExist

METADATA = "_metadata"
DATE_SUFFIXES = ("_date", "_at", "_time")
DATE_KEYS = {
    "billing_period",
    "created",
    "date",
    "date_joined",
    "last_login",
    "modified",
}
# A period's; in a nested row they are the ends of an address range.
PERIOD_KEYS = {"start", "end"}
AMOUNT_KEYS = {"cost", "default_tax_percent", "latitude", "longitude", "usage"}
# References whose key doesn't end in _uuid.
REFERENCE_KEYS = {"plan_period"}


def _hex(value):
    try:
        return UUID(str(value)).hex
    except ValueError:
        return None


def _fields(rows, path):
    """(path, key, value) of every field of ``rows`` and of the rows nested in them.
    A dict in a row is free-form data (an event's context, an offering's options),
    where nothing reads a uuid or a date."""
    for index, row in enumerate(rows):
        if not isinstance(row, dict):
            continue
        for key, value in row.items():
            where = f"{path}[{index}].{key}"
            if isinstance(value, list) and key.endswith("_uuids"):
                for item in value:
                    yield where, "_uuid", item
            elif isinstance(value, list):
                yield from _fields(value, where)
            elif not isinstance(value, dict) and value not in (None, ""):
                # An event's scopes name objects by a plain uuid.
                in_scope = key == "uuid" and path.endswith(".scopes")
                yield where, "_uuid" if in_scope else key, value


def _is_date(value):
    try:
        datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return False
    return True


def _is_amount(value):
    try:
        return Decimal(str(value)).is_finite()
    except InvalidOperation:
        return False


def _in_waldur(uuids):
    """Those of ``uuids`` some object has."""
    missing = set(uuids)
    for model in apps.get_models():
        if not missing:
            break
        try:
            field = model._meta.get_field("uuid")
        except FieldDoesNotExist:
            continue
        if model._meta.proxy or not model._meta.managed or not field.concrete:
            continue
        found = model._base_manager.filter(uuid__in=missing)
        missing -= {_hex(uuid) for uuid in found.values_list("uuid", flat=True)}
    return set(uuids) - missing


def find_problems(data, sections):
    """One line per problem; ``sections`` are the names the importers read."""
    problems = [
        f"{section}: no such section"
        for section in data
        if section not in sections and section != METADATA
    ]
    own, references = set(), {}
    for section, rows in data.items():
        if section == METADATA or not isinstance(rows, list):
            continue
        for where, key, value in _fields(rows, section):
            if key == "uuid":
                own.add(_hex(value))
            elif key.endswith("_uuid") or key in REFERENCE_KEYS:
                references[where] = value
            elif (
                key.endswith(DATE_SUFFIXES)
                or key in DATE_KEYS
                or (key in PERIOD_KEYS and where.count(".") == 1)
            ):
                if isinstance(value, str) and not _is_date(value):
                    problems.append(f"{where}: {value!r} is no ISO date")
            elif key in AMOUNT_KEYS and not _is_amount(value):
                problems.append(f"{where}: {value!r} is no number")
    outside = {where: _hex(v) for where, v in references.items() if _hex(v) not in own}
    known = _in_waldur({uuid for uuid in outside.values() if uuid})
    problems += [
        f"{where}: {references[where]!r} is neither in the file nor in Waldur"
        for where, uuid in outside.items()
        if uuid not in known
    ]
    return problems
