"""Reading the values of an imported offering document.

Each value is converted to the type of its model field, and refused with the
path it has in the document: a bad file is a 400 that names the field, not a
database error. ``catalog.services.importing`` decides what to do with them.
"""

from typing import Any
from uuid import UUID

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import DecimalField
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions

from waldur_core.core.serializers import HTMLCleanField


def _import_error(path, message):
    return rf_exceptions.ValidationError({path: [message]})


def _import_mapping(value, path):
    """Return an imported mapping; a missing or null one is empty."""
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise _import_error(path, "Expected a mapping.")
    return value


def _import_list(data, key, path=None):
    """Return the list of mappings stored under key.

    A null section is treated as an absent one: it imports nothing, the same
    way a null value is treated as an absent value everywhere else here.
    """
    path = path or key
    items = data.get(key)
    if items is None:
        return []
    if not isinstance(items, list):
        raise _import_error(path, "Expected a list.")
    for index, item in enumerate(items):
        _import_mapping(item, f"{path}[{index}]")
    return [item or {} for item in items]


def _is_decimal(field) -> bool:
    return isinstance(field, DecimalField)


def _import_value(field: Any, value, path):
    """Convert one imported value to the Python type of a model field.

    Raises a 400 naming the field instead of letting the database reject it.
    """
    if isinstance(value, dict | list):
        raise _import_error(path, "Expected a single value.")
    if _is_decimal(field) and isinstance(value, float):
        # The export writes decimals as numbers, so 0.05 arrives as a float.
        # Parsed as a float it would keep its binary digits (0.05000...0277)
        # and fail the digit checks; its shortest repr is the value meant.
        value = repr(value)
    try:
        value = field.to_python(value)
        if value not in field.empty_values:
            if field.choices and value not in {
                choice for choice, _label in field.flatchoices
            }:
                raise DjangoValidationError(
                    f"'{value}' is not a valid choice.", code="invalid_choice"
                )
            field.run_validators(value)
    except DjangoValidationError as e:
        raise rf_exceptions.ValidationError({path: e.messages})
    except OverflowError:
        # YAML's .inf, for a whole number.
        raise _import_error(path, "Expected a finite number.") from None
    return value


def _import_fields(model, data, field_names, path):
    """Return the imported values of field_names that should be written.

    A missing key, or null for a column that cannot hold null, is left out, so
    the object keeps its current value on update and its model default on
    create. A nullable column takes null as a value.
    """
    values = {}
    for name in field_names:
        if name not in data:
            continue
        field = model._meta.get_field(name)
        value = data[name]
        if value is None:
            if field.null:
                values[name] = None
            continue
        values[name] = _import_value(field, value, f"{path}.{name}")
    return values


def _clean_html_values(model, values, field_names, path, stored=None):
    """Clean the HTML among ``values``, as the API's serializers clean it.

    What ``stored`` holds already is no change and stays as it is: text from
    before the API cleaned it would otherwise differ from its own export.
    """
    for name in field_names:
        if not values.get(name) or (stored and getattr(stored, name) == values[name]):
            continue
        field = HTMLCleanField(
            allow_blank=True, max_length=model._meta.get_field(name).max_length
        )
        try:
            values[name] = field.run_validation(values[name])
        except rf_exceptions.ValidationError as error:
            raise rf_exceptions.ValidationError({f"{path}.{name}": error.detail})


def _import_lookup(model, data, key, path):
    """Return the required, non-empty value that identifies an imported object."""
    value = data.get(key)
    if value is None or value == "":
        raise _import_error(f"{path}.{key}", "This field is required.")
    return _import_value(model._meta.get_field(key), value, f"{path}.{key}")


def _pinned_uuid(model, data, path, pin_uuids: bool) -> dict[str, UUID]:
    """The uuid a component or plan the import creates gets: the document's,
    for a deployment's catalog (``pin_uuids``), so what a preset or resource
    names by uuid finds it; another import gets a new one."""
    value = data.get("uuid")
    if not pin_uuids or value is None:
        return {}
    try:
        pinned = UUID(str(value))
    except ValueError:
        raise _import_error(f"{path}.uuid", _("Give 32 hexadecimal digits."))
    if model.objects.filter(uuid=pinned).exists():
        raise _import_error(
            f"{path}.uuid",
            _("Another %(kind)s has the uuid %(uuid)s.")
            % {"kind": model._meta.verbose_name, "uuid": pinned.hex},
        )
    return {"uuid": pinned}
