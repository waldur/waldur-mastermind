"""Typed groups of settings, declared by the app that owns them.

.. code-block:: python

    @dataclass(frozen=True)
    class PatSettings(
        SettingsGroup,
        slug="personal-access-tokens",
        fieldset="Personal Access Tokens",
        prefix="PAT_",
    ):
        max_lifetime_days: int = setting(default=365, help_text="...")

``PatSettings.load().max_lifetime_days`` reads ``PAT_MAX_LIFETIME_DAYS``. The
settings store is the same as for ``config.<KEY>``: a group only says which keys
exist and what type each of them has.

A field is a ``bool``, an ``int``, a ``str``, a ``tuple[str, ...]``, a
``tuple[int, ...]``, a ``Mapping[str, Any]``, a ``Mapping[str, str]`` or a
``tuple[Mapping[str, Any], ...]``.

Groups live in ``settings_groups.py`` of their app. ``base_settings`` imports
these modules while Django settings load, so they must not import models.
"""

from __future__ import annotations

import copy
import dataclasses
import logging
import types
from collections.abc import Callable, Iterable, Mapping, Sequence
from typing import Any, ClassVar, Self

from django.core.exceptions import ImproperlyConfigured

from waldur_core.configuration import _setting_model, registry
from waldur_core.configuration.rules import SettingKind, SettingRule
from waldur_core.core.typed_options import get_field_metadata, option

logger = logging.getLogger(__name__)

_SETTING_META_KEY = "setting"
# The field type of each supported type; None is told from the default.
_FIELD_TYPES: dict[Any, str | None] = {
    bool: None,
    int: None,
    str: None,
    tuple[str, ...]: registry.LIST_FIELD_TYPE,
    tuple[int, ...]: registry.LIST_FIELD_TYPE,
    Mapping[str, Any]: registry.DICT_FIELD_TYPE,
    Mapping[str, str]: registry.DICT_FIELD_TYPE,
    tuple[Mapping[str, Any], ...]: registry.JSON_LIST_FIELD_TYPE,
}

# What a kind describes, if it is not a text.
_KIND_TYPES: dict[SettingKind, type] = {
    SettingKind.COUNTRY_LIST: tuple,
    SettingKind.MULTILINGUAL_IMAGE: Mapping,
}

# Keys whose stored value has been reported as unusable by this process: a group
# may be read on every request.
_reported_keys: set[str] = set()


@dataclasses.dataclass(frozen=True)
class _SettingSpec:
    secret: bool
    public: bool
    kind: SettingKind | None
    validator: Callable[[Any], Any] | None
    fieldset: str | None
    key: str | None
    empty_allows_all: bool


def _snapshot_default(default):
    """A copy of a list or dictionary default, as a snapshot holds it."""
    if isinstance(default, Mapping):
        return types.MappingProxyType(copy.deepcopy(dict(default)))
    return tuple(
        _snapshot_default(item) if isinstance(item, Mapping) else item
        for item in default
    )


def setting[T](
    *,
    default: T,
    help_text: str,
    secret: bool = False,
    public: bool = False,
    choices: Sequence[tuple[str, Any]] | None = None,
    kind: SettingKind | None = None,
    min_value: int | None = None,
    max_value: int | None = None,
    validator: Callable[[Any], Any] | None = None,
    fieldset: str | None = None,
    key: str | None = None,
    empty_allows_all: bool = False,
) -> T:
    """Declare one setting of a group.

    ``choices`` makes a text a selection of one value, and a list of texts a
    selection of several. ``kind`` says what a text holds, such as a URL.
    ``min_value`` and ``max_value`` limit a whole number. The type and all of these
    apply to every new value, whoever writes it. A value that was stored before a
    limit was added keeps working. For a check that none of these can express,
    ``validator`` is called with a new value and raises Django's
    ``ValidationError``.

    ``secret`` encrypts the stored value and keeps it out of API responses and of
    the group's ``repr()``. ``public`` serves it to everyone in
    ``/api/configuration/``. ``fieldset`` is the title of the section that shows
    the setting, if it is not the one of the group. ``key`` is the key of a setting
    that does not start with the prefix of its group.

    ``empty_allows_all`` marks a list that restricts nothing when it is empty. If no
    item of its stored value is usable, it reads as the default, not as empty.
    """
    if secret and public:
        raise TypeError("A secret setting cannot be public.")
    if secret and choices is not None:
        raise TypeError("A secret setting cannot have choices.")
    if secret and not isinstance(default, str):
        raise TypeError("Only a text can be secret.")
    if choices is not None and not isinstance(default, str | tuple):
        raise TypeError("Only a text or a list of texts can have choices.")
    if secret and validator is not None:
        raise TypeError(
            "A secret setting cannot have a validator: its message may quote the value."
        )
    if kind is not None:
        if secret or choices is not None:
            raise TypeError("A setting with a kind cannot be secret or have choices.")
        if not isinstance(default, _KIND_TYPES.get(kind, str)):
            raise TypeError(f"The default does not fit the kind {kind.name}.")
    if (min_value, max_value) != (None, None) and type(default) is not int:
        raise TypeError("Only a whole number can have limits.")
    for bound_name, bound in (("min_value", min_value), ("max_value", max_value)):
        if bound is not None and type(bound) is not int:
            raise TypeError(f"{bound_name} must be a whole number.")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError("min_value cannot exceed max_value.")
    if empty_allows_all and not (isinstance(default, tuple) and default):
        raise TypeError("Only a list with a default can allow everything when empty.")
    # A list or dictionary default is copied into each snapshot.
    declared_default: dict[str, Any] = {"default": default}
    if isinstance(default, tuple | Mapping):
        declared_default = {"default_factory": lambda: _snapshot_default(default)}
    field: Any = option(
        **declared_default,
        help_text=help_text,
        choices=choices,
        min_value=min_value,
        max_value=max_value,
        redact_in_repr=secret,
    )
    field.repr = not secret
    field.metadata = types.MappingProxyType(
        {
            **field.metadata,
            _SETTING_META_KEY: _SettingSpec(
                secret,
                public,
                kind,
                validator,
                fieldset,
                key,
                empty_allows_all,
            ),
        }
    )
    return field


def _default(field: dataclasses.Field[Any]) -> Any:
    if field.default_factory is not dataclasses.MISSING:
        return field.default_factory()
    return field.default


def _rule(field: dataclasses.Field[Any], hint: Any, spec: Any) -> SettingRule:
    meta: _SettingSpec = field.metadata[_SETTING_META_KEY]
    return SettingRule(
        hint,
        spec.choices,
        spec.min_value,
        spec.max_value,
        meta.kind,
        meta.validator,
    )


@dataclasses.dataclass(frozen=True)
class SettingsGroup:
    """Base class of settings groups; an instance is a snapshot of the values.

    ``slug`` identifies the group. ``fieldset`` is the title of the section that
    shows its settings, unless a setting names another one. Groups may share a
    section; HomePort looks sections up by title. ``prefix`` turns a field name into
    the key of its setting, unless the setting names its key.
    """

    slug: ClassVar[str]
    fieldset: ClassVar[str]
    prefix: ClassVar[str]

    def __init_subclass__(cls, *, slug: str, fieldset: str, prefix: str) -> None:
        super().__init_subclass__()
        cls.slug, cls.fieldset, cls.prefix = slug, fieldset, prefix

    @classmethod
    def keys(cls) -> dict[str, str]:
        """The key of each field's setting."""
        keys = {}
        for field in dataclasses.fields(cls):
            # A field without setting() is refused at startup, by its key.
            meta: _SettingSpec | None = field.metadata.get(_SETTING_META_KEY)
            named = meta.key if meta else None
            keys[field.name] = named or f"{cls.prefix}{field.name.upper()}"
        return keys

    @classmethod
    def load(cls) -> Self:
        """The current values, read in one query.

        A stored value that does not have the declared type reads as the default,
        and an item of a list or a dictionary that does not have it is left out.
        A list that would lift a restriction by losing all its items reads as the
        default too.
        """
        keys = cls.keys()
        stored = _setting_model().objects.get_values(*keys.values())
        values = {}
        for field, hint, spec in get_field_metadata(cls):
            key = keys[field.name]
            value, ok, left_out = _rule(field, hint, spec).coerce(stored[key])
            meta: _SettingSpec = field.metadata[_SETTING_META_KEY]
            if left_out and not value and meta.empty_allows_all:
                ok = False
            if not ok:
                value = _default(field)
            if not ok or left_out:
                cls._report(key, "using the default" if not ok else "leaving out items")
            values[field.name] = value
        return cls(**values)

    @staticmethod
    def _report(key: str, consequence: str) -> None:
        if key not in _reported_keys:
            _reported_keys.add(key)
            logger.warning(
                "The value of setting %s does not fit its declaration; %s.",
                key,
                consequence,
            )

    @classmethod
    def change(
        cls,
        changes: Mapping[str, Any],
        *,
        source: str,
        source_detail: str = "",
        user: Any = None,
    ) -> None:
        """Store ``changes``, given by field name: all of them, or none.

        None resets a setting to its default. Raises ``SettingRefused`` if a
        value breaks the rule of its setting, and ``SettingLocked`` if a person
        changes a setting that the deployment manages.
        """
        keys = cls.keys()
        unknown = sorted(changes.keys() - keys.keys())
        if unknown:
            raise TypeError(f"{cls.__name__} has no settings {', '.join(unknown)}.")
        _setting_model().objects.set_many(
            {keys[name]: value for name, value in changes.items()},
            source=source,
            source_detail=source_detail,
            user=user,
        )


def _declarations(group: type[SettingsGroup]):
    """``(key, entry, rule, public, fieldset)`` of each setting of ``group``,
    where ``entry`` is its ``CONSTANCE_CONFIG`` tuple."""
    if "__dataclass_fields__" not in vars(group):
        raise ImproperlyConfigured(
            f"{group.__name__} must be decorated with @dataclass(frozen=True)."
        )
    keys = group.keys()
    for field in dataclasses.fields(group):
        if _SETTING_META_KEY not in field.metadata:
            raise ImproperlyConfigured(
                f"{group.__name__}.{field.name} must be declared with setting()."
            )
    for field, hint, spec in get_field_metadata(group):
        if hint not in _FIELD_TYPES:
            raise ImproperlyConfigured(
                f"Setting {keys[field.name]} has unsupported type {hint!r}."
            )
        meta: _SettingSpec = field.metadata[_SETTING_META_KEY]
        rule = _rule(field, hint, spec)
        default = rule.normalize(_default(field))
        field_type = meta.kind.value if meta.kind else _FIELD_TYPES[hint]
        if meta.secret:
            field_type = registry.SECRET_FIELD_TYPE
        elif spec.choices is not None:
            field_type = (
                registry.MULTIPLE_CHOICE_FIELD_TYPE
                if rule.is_container
                else registry.CHOICE_FIELD_TYPE
            )
        entry: tuple[Any, ...] = (default, spec.help_text)
        if field_type is not None:
            entry += (field_type,)
        errors = rule.errors(default)
        if errors:
            raise ImproperlyConfigured(
                f"The default of setting {keys[field.name]} breaks its own rule: "
                f"{errors[0]}"
            )
        yield (
            keys[field.name],
            entry,
            rule,
            meta.public,
            meta.fieldset or group.fieldset,
        )


def declared_in(*modules: types.ModuleType) -> list[type[SettingsGroup]]:
    """The groups that ``modules`` declare, in the order of their declaration."""
    return [
        group
        for module in modules
        for group in vars(module).values()
        if isinstance(group, type)
        and issubclass(group, SettingsGroup)
        and group.__module__ == module.__name__
    ]


def assemble(
    groups: Iterable[type[SettingsGroup]],
    *,
    config: Mapping[str, tuple[Any, ...]],
    choices: Mapping[str, Sequence[Any]],
    fieldsets: Mapping[str, Sequence[str]],
    public: Sequence[str],
) -> dict[str, Any]:
    """The ``CONSTANCE_*`` Django settings: the given declarations, which are not
    changed, and those of ``groups``. Only settings of groups have rules.

    A section keeps its place in ``fieldsets``; one that is not there goes last.
    """
    config, choices, public = dict(config), dict(choices), list(public)
    fieldsets = {title: tuple(keys) for title, keys in fieldsets.items()}
    owners = dict.fromkeys(config, "constance_settings.py")
    slugs: dict[str, str] = {}
    rules: dict[str, SettingRule] = {}
    for group in groups:
        name = f"{group.__module__}.{group.__qualname__}"
        if group.slug in slugs:
            raise ImproperlyConfigured(
                f"Settings groups {slugs[group.slug]} and {name} share the slug "
                f"{group.slug}."
            )
        slugs[group.slug] = name
        for key, entry, rule, is_public, fieldset in _declarations(group):
            if key in owners:
                raise ImproperlyConfigured(
                    f"Setting {key} is declared twice: in {owners[key]} and in {name}."
                )
            owners[key] = name
            config[key] = entry
            rules[key] = rule
            if rule.choices is not None:
                choices[key] = rule.choices
            if is_public:
                public.append(key)
            fieldsets[fieldset] = (*fieldsets.get(fieldset, ()), key)
    return {
        "CONFIGURATION_RULES": rules,
        "CONSTANCE_CONFIG": config,
        "CONSTANCE_CONFIG_CHOICES": choices,
        "CONSTANCE_CONFIG_FIELDSETS": fieldsets,
        "PUBLIC_CONSTANCE_SETTINGS": tuple(public),
    }
