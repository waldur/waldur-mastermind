"""Typed frozen Value Objects for offering ``plugin_options`` and DRF serializer derivation.

A plugin declares its ``plugin_options`` keys once as a ``@dataclass(frozen=True)``
subclass of :class:`PluginOptions` using :func:`option`, without importing DRF:

.. code-block:: python

    @dataclass(frozen=True)
    class OpenStackPluginOptions(PluginOptions):
        storage_mode: Literal["fixed", "dynamic"] = option(
            default="fixed",
            help_text="Storage mode for OpenStack offering",
        )

Static type checkers (``ty``) check callers against the dataclass directly,
:meth:`PluginOptions.of` reads an offering's JSON defensively with defaults, and
:func:`serializer_from_options` derives the matching DRF ``Serializer`` class for
request validation and ``drf-spectacular`` OpenAPI generation.
"""

from __future__ import annotations

import dataclasses
import logging
import types
import weakref
from collections.abc import Callable, Mapping, Sequence
from enum import Enum
from typing import (
    TYPE_CHECKING,
    Any,
    Literal,
    Self,
    Union,
    get_args,
    get_origin,
    get_type_hints,
    overload,
)

if TYPE_CHECKING:
    from rest_framework import serializers as drf_serializers

logger = logging.getLogger(__name__)

_UNSET: Any = object()
_OPTION_META_KEY = "plugin_option"
EMPTY_MAPPING: Mapping[str, Any] = types.MappingProxyType({})

_FIELD_META_CACHE: weakref.WeakKeyDictionary[
    type[Any], tuple[tuple[dataclasses.Field[Any], Any, _OptionSpec], ...]
] = weakref.WeakKeyDictionary()
_SERIALIZER_CACHE: weakref.WeakKeyDictionary[
    type[Any], dict[tuple[str, str], type[drf_serializers.Serializer]]
] = weakref.WeakKeyDictionary()


@dataclasses.dataclass(frozen=True)
class _OptionSpec:
    api_default: Any = _UNSET
    help_text: Any = ""
    label: Any = None
    required: bool = False
    min_value: int | None = None
    max_value: int | None = None
    max_length: int | None = None
    allow_blank: bool = False
    allow_null: bool = False
    allow_empty: bool | None = None
    validators: tuple[Callable[..., Any], ...] = ()
    item_validators: tuple[Callable[..., Any], ...] = ()
    item_format: Literal["email"] | None = None
    choices: tuple[Any, ...] | None = None
    redact_in_repr: bool = False


@overload
def option[T](
    *,
    default: T,
    api_default: Any = ...,
    help_text: Any = ...,
    label: Any = ...,
    required: bool = ...,
    min_value: int | None = ...,
    max_value: int | None = ...,
    max_length: int | None = ...,
    allow_blank: bool = ...,
    allow_null: bool = ...,
    allow_empty: bool | None = ...,
    validators: Sequence[Callable[..., Any]] = ...,
    item_validators: Sequence[Callable[..., Any]] = ...,
    item_format: Literal["email"] | None = ...,
    choices: Sequence[Any] | None = ...,
    redact_in_repr: bool = ...,
) -> T: ...


@overload
def option[T](
    *,
    default_factory: Callable[[], T],
    api_default: Any = ...,
    help_text: Any = ...,
    label: Any = ...,
    required: bool = ...,
    min_value: int | None = ...,
    max_value: int | None = ...,
    max_length: int | None = ...,
    allow_blank: bool = ...,
    allow_null: bool = ...,
    allow_empty: bool | None = ...,
    validators: Sequence[Callable[..., Any]] = ...,
    item_validators: Sequence[Callable[..., Any]] = ...,
    item_format: Literal["email"] | None = ...,
    choices: Sequence[Any] | None = ...,
    redact_in_repr: bool = ...,
) -> T: ...


@overload
def option(
    *,
    required: Literal[True],
    api_default: Any = ...,
    help_text: Any = ...,
    label: Any = ...,
    min_value: int | None = ...,
    max_value: int | None = ...,
    max_length: int | None = ...,
    allow_blank: bool = ...,
    allow_null: bool = ...,
    allow_empty: bool | None = ...,
    validators: Sequence[Callable[..., Any]] = ...,
    item_validators: Sequence[Callable[..., Any]] = ...,
    item_format: Literal["email"] | None = ...,
    choices: Sequence[Any] | None = ...,
    redact_in_repr: bool = ...,
) -> Any: ...


@overload
def option(
    *,
    api_default: Any = ...,
    help_text: Any = ...,
    label: Any = ...,
    required: Literal[False] = ...,
    min_value: int | None = ...,
    max_value: int | None = ...,
    max_length: int | None = ...,
    allow_blank: bool = ...,
    allow_null: bool = ...,
    allow_empty: bool | None = ...,
    validators: Sequence[Callable[..., Any]] = ...,
    item_validators: Sequence[Callable[..., Any]] = ...,
    item_format: Literal["email"] | None = ...,
    choices: Sequence[Any] | None = ...,
    redact_in_repr: bool = ...,
) -> None: ...


def option(
    *,
    default: Any = _UNSET,
    default_factory: Callable[[], Any] | None = None,
    api_default: Any = _UNSET,
    help_text: Any = "",
    label: Any = None,
    required: bool = False,
    min_value: int | None = None,
    max_value: int | None = None,
    max_length: int | None = None,
    allow_blank: bool = False,
    allow_null: bool = False,
    allow_empty: bool | None = None,
    validators: Sequence[Callable[..., Any]] = (),
    item_validators: Sequence[Callable[..., Any]] = (),
    item_format: Literal["email"] | None = None,
    choices: Sequence[Any] | None = None,
    redact_in_repr: bool = False,
) -> Any:
    """Declare one option field on a :class:`PluginOptions` or ``SecretOptions`` dataclass.

    ``default`` / ``default_factory`` is the read-time Value Object default used
    when the key is absent from the offering's JSON field. ``api_default`` is
    kept separate so adding a read default never changes DRF ``PATCH`` semantics
    or OpenAPI ``default`` annotations unless explicitly requested.

    ``redact_in_repr`` controls only :meth:`SecretOptions.__repr__` and warning
    log redaction; at-rest database encryption of ``Offering.secret_options`` is
    governed solely by ``secret_options.is_sensitive_key``.
    """
    spec = _OptionSpec(
        api_default=api_default,
        help_text=help_text,
        label=label,
        required=required,
        min_value=min_value,
        max_value=max_value,
        max_length=max_length,
        allow_blank=allow_blank,
        allow_null=allow_null,
        allow_empty=allow_empty,
        validators=tuple(validators),
        item_validators=tuple(item_validators),
        item_format=item_format,
        choices=tuple(choices) if choices is not None else None,
        redact_in_repr=redact_in_repr,
    )
    meta = {_OPTION_META_KEY: spec}
    if default_factory is not None:
        return dataclasses.field(default_factory=default_factory, metadata=meta)
    if required and default is _UNSET:
        return dataclasses.field(metadata=meta)
    return dataclasses.field(
        default=None if default is _UNSET else default, metadata=meta
    )


def is_field_redacted_in_repr(field: dataclasses.Field[Any]) -> bool:
    """Return whether a dataclass field was explicitly marked ``redact_in_repr=True``."""
    spec = field.metadata.get(_OPTION_META_KEY)
    return bool(isinstance(spec, _OptionSpec) and spec.redact_in_repr)


def _get_field_metadata(
    cls: type[Any],
) -> tuple[tuple[dataclasses.Field[Any], Any, _OptionSpec], ...]:
    """Return cached ``(field, resolved_type_hint, option_spec)`` tuples for ``cls``."""
    cached = _FIELD_META_CACHE.get(cls)
    if cached is not None:
        return cached
    hints = get_type_hints(cls)
    items: list[tuple[dataclasses.Field[Any], Any, _OptionSpec]] = []
    for f in dataclasses.fields(cls):
        spec = f.metadata.get(_OPTION_META_KEY)
        if not isinstance(spec, _OptionSpec):
            spec = _OptionSpec()
        items.append((f, hints.get(f.name, Any), spec))
    result = tuple(items)
    _FIELD_META_CACHE[cls] = result
    return result


def option_drf_kwargs(options_cls: type[Any], field_name: str) -> dict[str, Any]:
    """Return DRF field kwargs declared for ``field_name`` on ``options_cls``.

    Lets a subclass serializer swap in a custom DRF field class (such as
    ``ExpirationRemindersField``) without duplicating ``help_text``,
    ``max_length``, or ``allow_empty``.
    """
    for f, _hint, spec in _get_field_metadata(options_cls):
        if f.name == field_name:
            kwargs = _common_drf_kwargs(spec)
            if spec.allow_blank:
                kwargs["allow_blank"] = True
            if spec.allow_empty is not None:
                kwargs["allow_empty"] = spec.allow_empty
            if spec.max_length is not None:
                kwargs["max_length"] = spec.max_length
            if spec.min_value is not None:
                kwargs["min_value"] = spec.min_value
            if spec.max_value is not None:
                kwargs["max_value"] = spec.max_value
            return kwargs
    raise KeyError(f"{options_cls.__name__} has no option field {field_name!r}.")


def _unwrap_optional(hint: Any) -> tuple[Any, bool]:
    """Split ``T | None`` into ``(T, True)``; keep ``Literal[None, ...]`` intact."""
    origin = get_origin(hint)
    if origin in (Union, types.UnionType):
        args = get_args(hint)
        non_none = [arg for arg in args if arg is not type(None)]
        if len(non_none) != len(args):
            if len(non_none) == 1:
                return non_none[0], True
            return Union[tuple(non_none)], True  # noqa: UP007
    return hint, False


def _extract_choices(hint: Any) -> list[Any] | None:
    """Return DRF ``choices`` if ``hint`` is a ``Literal``, ``Enum``/``TextChoices``,
    or a union of them; otherwise ``None``."""
    origin = get_origin(hint)
    if origin is Literal:
        return list(get_args(hint))
    if isinstance(hint, type) and issubclass(hint, Enum):
        choices = getattr(hint, "choices", None)
        if choices is not None:
            return list(choices)
        return [member.value for member in hint]
    if origin in (Union, types.UnionType):
        combined: list[Any] = []
        for arm in get_args(hint):
            arm_choices = _extract_choices(arm)
            if arm_choices is None:
                return None
            combined.extend(arm_choices)
        return combined
    return None


def _extract_choice_values(choices: Sequence[Any]) -> tuple[Any, ...]:
    """Normalize DRF/Django ``choices`` (flat values or ``(value, label)`` pairs)."""
    values: list[Any] = []
    for entry in choices:
        if isinstance(entry, tuple | list) and len(entry) == 2:
            values.append(entry[0])
        else:
            values.append(entry)
    return tuple(values)


def _match_choice_value(allowed: Sequence[Any], value: Any) -> bool:
    """Match ``value`` against ``allowed`` while distinguishing ``bool`` from ``int``."""
    return any(type(item) is type(value) and item == value for item in allowed)


def _plain_value(value: Any) -> Any:
    """An enum member as the JSON value it is stored as.

    Options assigned in Python hold members until the offering is read back.
    """
    return value.value if isinstance(value, Enum) else value


def _coerce_enum_or_literal(hint: Any, value: Any) -> tuple[Any, bool]:
    """Coerce ``value`` to a ``Literal``, ``Enum``/``TextChoices``, or union thereof."""
    origin = get_origin(hint)
    if origin is Literal:
        allowed = get_args(hint)
        value = _plain_value(value)
        if _match_choice_value(allowed, value):
            return value, True
        return None, False
    if isinstance(hint, type) and issubclass(hint, Enum):
        if isinstance(value, hint):
            return value, True
        try:
            return hint(value), True
        except ValueError:
            return None, False
    if origin in (Union, types.UnionType):
        for arm in get_args(hint):
            coerced, ok = _coerce_enum_or_literal(arm, value)
            if ok:
                return coerced, True
        return None, False
    return None, False


def _coerce_tuple(
    inner: Any,
    value: Any,
    *,
    item_choices: tuple[Any, ...] | None = None,
    field_label: str | None = None,
    redact: bool = False,
) -> tuple[Any, bool]:
    if not isinstance(value, list | tuple):
        return None, False
    elem_args = get_args(inner)
    elem_type = elem_args[0] if elem_args else Any
    items = []
    dropped = 0
    for item in value:
        if elem_type is Any and item_choices is None:
            items.append(item)
            continue
        coerced_item, ok = _coerce_value(
            elem_type,
            item,
            choices=item_choices,
            redact=redact,
        )
        if ok:
            items.append(coerced_item)
        else:
            dropped += 1
    if dropped and field_label is not None:
        logger.warning(
            "Dropped %d invalid element(s) while reading %s.", dropped, field_label
        )
    return tuple(items), True


def _coerce_dict(
    inner: Any,
    value: Any,
    *,
    field_label: str | None = None,
    redact: bool = False,
) -> tuple[Any, bool]:
    if not isinstance(value, Mapping):
        return None, False
    key_type, val_type = get_args(inner) or (Any, Any)
    result = {}
    dropped = 0
    for k, v in value.items():
        if key_type is not Any:
            k, k_ok = _coerce_value(key_type, k, redact=redact)
            if not k_ok:
                dropped += 1
                continue
        if val_type is not Any:
            v, v_ok = _coerce_value(val_type, v, redact=redact)
            if not v_ok:
                dropped += 1
                continue
        result[k] = v
    if dropped and field_label is not None:
        logger.warning(
            "Dropped %d invalid mapping entry/entries while reading %s.",
            dropped,
            field_label,
        )
    return types.MappingProxyType(result), True


def _coerce_dataclass(inner: type[Any], value: Any) -> tuple[Any, bool]:
    if isinstance(value, inner):
        return value, True
    if not isinstance(value, Mapping):
        return None, False
    kwargs: dict[str, Any] = {}
    for f, hint, spec in _get_field_metadata(inner):
        has_default = (
            f.default is not dataclasses.MISSING
            or f.default_factory is not dataclasses.MISSING
        )
        if f.name not in value:
            if not has_default:
                return None, False
            continue
        coerced, ok = _coerce_value(hint, value[f.name], choices=spec.choices)
        if ok:
            kwargs[f.name] = coerced
        elif not has_default:
            return None, False
    return inner(**kwargs), True


def _coerce_value(
    hint: Any,
    value: Any,
    *,
    choices: tuple[Any, ...] | None = None,
    field_label: str | None = None,
    redact: bool = False,
) -> tuple[Any, bool]:
    """Defensively coerce a stored JSON value to match ``hint``."""
    inner, allows_none = _unwrap_optional(hint)
    if value is None:
        if allows_none or (get_origin(inner) is Literal and None in get_args(inner)):
            return None, True
        return None, False

    origin = get_origin(inner)
    if origin is tuple:
        return _coerce_tuple(
            inner,
            value,
            item_choices=choices,
            field_label=field_label,
            redact=redact,
        )
    if origin in (dict, Mapping):
        return _coerce_dict(inner, value, field_label=field_label, redact=redact)

    if choices is not None:
        if isinstance(inner, type) and issubclass(inner, Enum):
            coerced, ok = _coerce_enum_or_literal(inner, value)
            if ok:
                return coerced, True
        value = _plain_value(value)
        allowed_values = _extract_choice_values(choices)
        if _match_choice_value(allowed_values, value):
            return value, True
        return None, False

    if _extract_choices(inner) is not None:
        return _coerce_enum_or_literal(inner, value)

    if inner is bool:
        return (value, True) if isinstance(value, bool) else (None, False)
    if inner is int:
        is_int = isinstance(value, int) and not isinstance(value, bool)
        return (value, True) if is_int else (None, False)
    if inner is str:
        return (value, True) if isinstance(value, str) else (None, False)

    if isinstance(inner, type) and dataclasses.is_dataclass(inner):
        return _coerce_dataclass(inner, value)

    return value, True


@dataclasses.dataclass(frozen=True)
class PluginOptions:
    """Base class for typed, immutable offering ``plugin_options`` Value Objects."""

    @classmethod
    def _should_redact_field(cls, field: dataclasses.Field[Any]) -> bool:
        return is_field_redacted_in_repr(field)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Self:
        """Build an instance from a raw ``plugin_options`` dict (or ``None``).

        Missing keys and values that do not match the declared type fall back
        to the field's default, so legacy rows never break reads.
        """
        if not isinstance(raw, Mapping):
            return cls()
        kwargs: dict[str, Any] = {}
        for f, hint, spec in _get_field_metadata(cls):
            if f.name not in raw:
                continue
            raw_val = raw[f.name]
            redact = cls._should_redact_field(f)
            field_label = f"{cls.__name__}.{f.name}"
            coerced, ok = _coerce_value(
                hint,
                raw_val,
                choices=spec.choices,
                field_label=field_label,
                redact=redact,
            )
            if ok:
                kwargs[f.name] = coerced
            elif raw_val is not None and not (spec.allow_blank and raw_val == ""):
                rendered = "'***'" if redact else repr(raw_val)
                logger.warning(
                    "Ignoring invalid %s value (%s); falling back to default.",
                    field_label,
                    rendered,
                )
        return cls(**kwargs)

    @classmethod
    def of(cls, offering: Any) -> Self:
        """Read this plugin's options from ``offering.plugin_options``."""
        raw = getattr(offering, "plugin_options", None)
        return cls.from_dict(raw if isinstance(raw, Mapping) else None)


def _common_drf_kwargs(spec: _OptionSpec) -> dict[str, Any]:
    common: dict[str, Any] = {"required": spec.required}
    if spec.help_text:
        common["help_text"] = spec.help_text
    if spec.label is not None:
        common["label"] = spec.label
    if spec.api_default is not _UNSET:
        common["default"] = spec.api_default
    if spec.allow_null:
        common["allow_null"] = True
    if spec.validators:
        common["validators"] = list(spec.validators)
    return common


def _build_tuple_field(
    inner: Any, spec: _OptionSpec, common: dict[str, Any]
) -> drf_serializers.Field:
    from rest_framework import serializers

    elem_args = get_args(inner)
    elem_type = elem_args[0] if elem_args else str
    if isinstance(elem_type, type) and dataclasses.is_dataclass(elem_type):
        return serializer_from_options(elem_type)(many=True, **common)

    elem_choices = (
        list(spec.choices) if spec.choices is not None else _extract_choices(elem_type)
    )
    if elem_choices is not None:
        child: serializers.Field = serializers.ChoiceField(choices=elem_choices)
    elif elem_type is int:
        child = serializers.IntegerField(validators=list(spec.item_validators))
    elif elem_type is str:
        field_cls = (
            serializers.EmailField
            if spec.item_format == "email"
            else serializers.CharField
        )
        child = field_cls(validators=list(spec.item_validators))
    else:
        raise TypeError(
            f"Unsupported tuple element type {elem_type!r} in PluginOptions."
        )

    list_kwargs = dict(common)
    if spec.allow_empty is not None:
        list_kwargs["allow_empty"] = spec.allow_empty
    if spec.max_length is not None:
        list_kwargs["max_length"] = spec.max_length
    return serializers.ListField(child=child, **list_kwargs)


def _build_dict_field(inner: Any, common: dict[str, Any]) -> drf_serializers.Field:
    from rest_framework import serializers

    val_args = get_args(inner)
    val_type = val_args[1] if len(val_args) == 2 else str
    child_cls = {
        str: serializers.CharField,
        int: serializers.IntegerField,
        bool: serializers.BooleanField,
    }.get(val_type)
    if child_cls is None:
        raise TypeError(f"Unsupported dict value type {val_type!r} in PluginOptions.")
    return serializers.DictField(child=child_cls(), **common)


def _build_drf_field(hint: Any, spec: _OptionSpec) -> drf_serializers.Field:
    from rest_framework import serializers

    inner, _ = _unwrap_optional(hint)
    common = _common_drf_kwargs(spec)
    origin = get_origin(inner)

    if origin is tuple:
        return _build_tuple_field(inner, spec, common)
    if origin in (dict, Mapping):
        return _build_dict_field(inner, common)

    choices = (
        list(spec.choices) if spec.choices is not None else _extract_choices(inner)
    )
    if choices is not None:
        choice_kwargs = dict(common)
        if spec.allow_blank:
            choice_kwargs["allow_blank"] = True
        return serializers.ChoiceField(choices=choices, **choice_kwargs)

    if inner is bool:
        return serializers.BooleanField(**common)

    if inner is int:
        int_kwargs = dict(common)
        if spec.min_value is not None:
            int_kwargs["min_value"] = spec.min_value
        if spec.max_value is not None:
            int_kwargs["max_value"] = spec.max_value
        return serializers.IntegerField(**int_kwargs)

    if inner is str:
        str_kwargs = dict(common)
        if spec.allow_blank:
            str_kwargs["allow_blank"] = True
        if spec.max_length is not None:
            str_kwargs["max_length"] = spec.max_length
        return serializers.CharField(**str_kwargs)

    raise TypeError(f"Unsupported field type {hint!r} in PluginOptions.")


def serializer_from_options(
    options_cls: type[Any],
    name: str | None = None,
    *,
    module: str | None = None,
) -> type[drf_serializers.Serializer]:
    """Derive a DRF ``Serializer`` subclass from an options dataclass."""
    from rest_framework import serializers

    if not (isinstance(options_cls, type) and dataclasses.is_dataclass(options_cls)):
        raise TypeError(
            f"serializer_from_options() requires an options dataclass, not {options_cls!r}."
        )

    validate_cls = getattr(options_cls, "_validate_options_class", None)
    if callable(validate_cls):
        validate_cls()

    serializer_name = name or f"{options_cls.__name__}Serializer"
    target_module = module or options_cls.__module__
    class_cache = _SERIALIZER_CACHE.setdefault(options_cls, {})
    cache_key = (serializer_name, target_module)
    if cache_key in class_cache:
        return class_cache[cache_key]

    doc = options_cls.__doc__ or ""
    if doc.startswith(f"{options_cls.__name__}("):
        # Ignore the signature docstring synthesized by @dataclass when no docstring is written.
        doc = ""
    attrs: dict[str, Any] = {
        "__module__": target_module,
        "__doc__": doc,
    }
    for f, hint, spec in _get_field_metadata(options_cls):
        attrs[f.name] = _build_drf_field(hint, spec)

    serializer_cls = type(serializer_name, (serializers.Serializer,), attrs)
    class_cache[cache_key] = serializer_cls
    return serializer_cls
