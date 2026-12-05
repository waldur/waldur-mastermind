"""The configuration of a micro-app: values for the settings the app
declares in its package.json (``waldur.settings``), which the operator sets
and the app reads at startup.

The app's own defaults apply to every setting left out, so a config holds
only what the operator changed.
"""

from django.utils.translation import gettext as _

# A setting's type, as the app declares it, and the values it takes. The
# list types differ only in how the admin page offers their values.
LIST_TYPES = ("string_list", "offering_list", "offering_type_list")
TYPES = ("boolean", "string", "number", *LIST_TYPES)
MAX_LIST_LENGTH = 200
MAX_STRING_LENGTH = 500


def _value_error(kind: str, value) -> str | None:
    if kind == "boolean":
        return None if isinstance(value, bool) else _("Expected true or false.")
    if kind == "number":
        ok = isinstance(value, int | float) and not isinstance(value, bool)
        return None if ok else _("Expected a number.")
    if kind == "string":
        if not isinstance(value, str):
            return _("Expected text.")
        if len(value) > MAX_STRING_LENGTH:
            return _("Expected at most %d characters.") % MAX_STRING_LENGTH
        return None
    if kind in LIST_TYPES:
        if not isinstance(value, list) or not all(
            isinstance(item, str) and len(item) <= MAX_STRING_LENGTH for item in value
        ):
            return _("Expected a list of text values.")
        if len(value) > MAX_LIST_LENGTH:
            return _("Expected at most %d values.") % MAX_LIST_LENGTH
        return None
    return _("Expected a value of a known type.")


def _guess_kind(value) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int | float):
        return "number"
    if isinstance(value, list):
        return "string_list"
    return "string"


def config_errors(config, declared: list[dict] | None) -> dict[str, str]:
    """What is wrong with ``config``, by key. Against the settings the app
    declares when they are known: a key it does not declare is refused, and
    each value must be of the declared type. While they are unknown, only
    the shape of the values is checked."""
    if not isinstance(config, dict):
        return {"": _("Expected an object of setting values.")}
    kinds = None
    if declared is not None:
        kinds = {item["key"]: item.get("type") for item in declared}
    errors = {}
    for key, value in config.items():
        if kinds is None:
            kind = _guess_kind(value)
        elif key not in kinds:
            errors[key] = _("The app has no setting named %s.") % key
            continue
        else:
            kind = kinds[key]
        error = _value_error(kind, value)
        if error:
            errors[key] = error
    return errors
