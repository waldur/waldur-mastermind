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

Static type checkers (``pyright``) check callers against the dataclass directly,
:meth:`PluginOptions.of` reads an offering's JSON defensively with defaults, and
:func:`serializer_from_options` derives the matching DRF ``Serializer`` class for
request validation and ``drf-spectacular`` OpenAPI generation.
"""

from __future__ import annotations

import dataclasses
import types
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
)

if TYPE_CHECKING:
    from rest_framework import serializers as drf_serializers

_UNSET: Any = object()
_OPTION_META_KEY = "plugin_option"


@dataclasses.dataclass(frozen=True)
class _OptionSpec:
    api_default: Any = _UNSET
    help_text: Any = ""
    min_value: int | None = None
    max_value: int | None = None
    allow_blank: bool = False
    allow_null: bool = False
    allow_empty: bool | None = None
    validators: tuple[Callable[..., Any], ...] = ()
    item_validators: tuple[Callable[..., Any], ...] = ()
    choices: tuple[Any, ...] | None = None


def option(
    *,
    default: Any = None,
    default_factory: Callable[[], Any] | None = None,
    api_default: Any = _UNSET,
    help_text: Any = "",
    min_value: int | None = None,
    max_value: int | None = None,
    allow_blank: bool = False,
    allow_null: bool = False,
    allow_empty: bool | None = None,
    validators: Sequence[Callable[..., Any]] = (),
    item_validators: Sequence[Callable[..., Any]] = (),
    choices: Sequence[Any] | None = None,
) -> Any:
    """Declare one ``plugin_options`` field on a :class:`PluginOptions` dataclass.

    ``default`` / ``default_factory`` is the read-time Value Object default used
    when the key is absent from ``offering.plugin_options``. ``api_default`` is
    kept separate so adding a read default never changes DRF ``PATCH`` semantics
    or OpenAPI ``default`` annotations unless explicitly requested.
    """
    spec = _OptionSpec(
        api_default=api_default,
        help_text=help_text,
        min_value=min_value,
        max_value=max_value,
        allow_blank=allow_blank,
        allow_null=allow_null,
        allow_empty=allow_empty,
        validators=tuple(validators),
        item_validators=tuple(item_validators),
        choices=tuple(choices) if choices is not None else None,
    )
    meta = {_OPTION_META_KEY: spec}
    if default_factory is not None:
        return dataclasses.field(default_factory=default_factory, metadata=meta)
    return dataclasses.field(default=default, metadata=meta)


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


def _coerce_enum_or_literal(hint: Any, value: Any) -> tuple[Any, bool]:
    """Coerce ``value`` to a ``Literal``, ``Enum``/``TextChoices``, or union thereof."""
    origin = get_origin(hint)
    if origin is Literal:
        allowed = get_args(hint)
        # Distinguish bool from int (True == 1 in Python).
        for item in allowed:
            if type(item) is type(value) and item == value:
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


def _coerce_value(hint: Any, value: Any) -> tuple[Any, bool]:
    """Defensively coerce a stored JSON value to match ``hint``."""
    inner, allows_none = _unwrap_optional(hint)
    if value is None:
        if allows_none:
            return None, True
        # Literal[None, ...] explicitly lists None.
        if get_origin(inner) is Literal and None in get_args(inner):
            return None, True
        return None, False

    if _extract_choices(inner) is not None:
        return _coerce_enum_or_literal(inner, value)

    if inner is bool:
        return (value, True) if isinstance(value, bool) else (None, False)
    if inner is int:
        if isinstance(value, int) and not isinstance(value, bool):
            return value, True
        return None, False
    if inner is str:
        return (value, True) if isinstance(value, str) else (None, False)

    origin = get_origin(inner)
    if origin is tuple:
        if not isinstance(value, list | tuple):
            return None, False
        elem_args = get_args(inner)
        elem_type = elem_args[0] if elem_args else Any
        items = []
        for item in value:
            if elem_type is Any:
                items.append(item)
            else:
                coerced_item, ok = _coerce_value(elem_type, item)
                if ok:
                    items.append(coerced_item)
        return tuple(items), True

    if origin is dict:
        if not isinstance(value, Mapping):
            return None, False
        key_type, val_type = get_args(inner) or (Any, Any)
        result = {}
        for k, v in value.items():
            if key_type is not Any:
                k, k_ok = _coerce_value(key_type, k)
                if not k_ok:
                    continue
            if val_type is not Any:
                v, v_ok = _coerce_value(val_type, v)
                if not v_ok:
                    continue
            result[k] = v
        return result, True

    return value, True


@dataclasses.dataclass(frozen=True)
class PluginOptions:
    """Base class for typed, immutable offering ``plugin_options`` Value Objects."""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> Self:
        """Build an instance from a raw ``plugin_options`` dict (or ``None``).

        Missing keys and values that do not match the declared type fall back
        to the field's default, so legacy rows never break reads.
        """
        if not isinstance(raw, Mapping):
            return cls()
        hints = get_type_hints(cls)
        kwargs: dict[str, Any] = {}
        for f in dataclasses.fields(cls):
            if f.name not in raw:
                continue
            hint = hints.get(f.name, Any)
            coerced, ok = _coerce_value(hint, raw[f.name])
            if ok:
                kwargs[f.name] = coerced
        return cls(**kwargs)

    @classmethod
    def of(cls, offering: Any) -> Self:
        """Read this plugin's options from ``offering.plugin_options``."""
        raw = getattr(offering, "plugin_options", None)
        return cls.from_dict(raw if isinstance(raw, Mapping) else None)


def _build_drf_field(hint: Any, spec: _OptionSpec) -> drf_serializers.Field:
    from rest_framework import serializers

    inner, _ = _unwrap_optional(hint)

    common: dict[str, Any] = {"required": False}
    if spec.help_text:
        common["help_text"] = spec.help_text
    if spec.api_default is not _UNSET:
        common["default"] = spec.api_default
    if spec.allow_null:
        common["allow_null"] = True
    if spec.validators:
        common["validators"] = list(spec.validators)

    origin = get_origin(inner)

    if origin is tuple:
        elem_args = get_args(inner)
        elem_type = elem_args[0] if elem_args else str
        elem_choices = (
            list(spec.choices)
            if spec.choices is not None
            else _extract_choices(elem_type)
        )
        if elem_choices is not None:
            child: serializers.Field = serializers.ChoiceField(choices=elem_choices)
        elif elem_type is int:
            child = serializers.IntegerField(validators=list(spec.item_validators))
        elif elem_type is str:
            child = serializers.CharField(validators=list(spec.item_validators))
        else:
            raise TypeError(
                f"Unsupported tuple element type {elem_type!r} in PluginOptions."
            )
        list_kwargs = dict(common)
        if spec.allow_empty is not None:
            list_kwargs["allow_empty"] = spec.allow_empty
        return serializers.ListField(child=child, **list_kwargs)

    if origin is dict:
        val_args = get_args(inner)
        val_type = val_args[1] if len(val_args) == 2 else str
        if val_type is str:
            dict_child: serializers.Field = serializers.CharField()
        elif val_type is int:
            dict_child = serializers.IntegerField()
        elif val_type is bool:
            dict_child = serializers.BooleanField()
        else:
            raise TypeError(
                f"Unsupported dict value type {val_type!r} in PluginOptions."
            )
        return serializers.DictField(child=dict_child, **common)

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
        return serializers.CharField(**str_kwargs)

    raise TypeError(f"Unsupported field type {hint!r} in PluginOptions.")


def serializer_from_options(
    options_cls: type[PluginOptions],
    name: str | None = None,
    *,
    module: str | None = None,
) -> type[drf_serializers.Serializer]:
    """Derive a DRF ``Serializer`` subclass from a :class:`PluginOptions` dataclass."""
    from rest_framework import serializers

    if not (
        isinstance(options_cls, type)
        and dataclasses.is_dataclass(options_cls)
        and issubclass(options_cls, PluginOptions)
    ):
        raise TypeError(
            f"serializer_from_options() requires a PluginOptions dataclass, not {options_cls!r}."
        )

    hints = get_type_hints(options_cls)
    attrs: dict[str, Any] = {
        "__module__": module or options_cls.__module__,
        "__doc__": options_cls.__doc__ or "",
    }
    for f in dataclasses.fields(options_cls):
        spec = f.metadata.get(_OPTION_META_KEY)
        if not isinstance(spec, _OptionSpec):
            spec = _OptionSpec()
        attrs[f.name] = _build_drf_field(hints[f.name], spec)

    serializer_name = name or f"{options_cls.__name__}Serializer"
    return type(serializer_name, (serializers.Serializer,), attrs)
