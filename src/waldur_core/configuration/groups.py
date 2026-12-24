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

Groups live in ``settings_groups.py`` of their app. ``base_settings`` imports
these modules while Django settings load, so they must not import models.
"""

from __future__ import annotations

import dataclasses
import logging
import types
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, ClassVar, Self

from django.core.exceptions import ImproperlyConfigured

from waldur_core.configuration import _setting_model, registry
from waldur_core.configuration.rules import SettingRule
from waldur_core.core.typed_options import coerce_value, get_field_metadata, option

logger = logging.getLogger(__name__)

_SETTING_META_KEY = "setting"
_SUPPORTED_TYPES = (bool, int, str)

# Keys whose stored value has been reported as unusable by this process: a group
# may be read on every request.
_reported_keys: set[str] = set()


@dataclasses.dataclass(frozen=True)
class _SettingSpec:
    secret: bool
    public: bool


def setting[T](
    *,
    default: T,
    help_text: str,
    secret: bool = False,
    public: bool = False,
    choices: Sequence[tuple[str, str]] | None = None,
    min_value: int | None = None,
    max_value: int | None = None,
) -> T:
    """Declare one setting of a group.

    ``min_value`` and ``max_value`` limit a whole number. The type, the choices
    and the limits apply to every new value, whoever writes it. A value that was
    stored before a limit was added keeps working.

    ``secret`` encrypts the stored value and keeps it out of API responses and of
    the group's ``repr()``. ``public`` serves it to everyone in
    ``/api/configuration/``.
    """
    if secret and public:
        raise TypeError("A secret setting cannot be public.")
    if secret and choices is not None:
        raise TypeError("A secret setting cannot have choices.")
    if (min_value, max_value) != (None, None) and type(default) is not int:
        raise TypeError("Only a whole number can have limits.")
    for bound_name, bound in (("min_value", min_value), ("max_value", max_value)):
        if bound is not None and type(bound) is not int:
            raise TypeError(f"{bound_name} must be a whole number.")
    if min_value is not None and max_value is not None and min_value > max_value:
        raise ValueError("min_value cannot exceed max_value.")
    field: Any = option(
        default=default,
        help_text=help_text,
        choices=choices,
        min_value=min_value,
        max_value=max_value,
        redact_in_repr=secret,
    )
    field.repr = not secret
    field.metadata = types.MappingProxyType(
        {**field.metadata, _SETTING_META_KEY: _SettingSpec(secret, public)}
    )
    return field


@dataclasses.dataclass(frozen=True)
class SettingsGroup:
    """Base class of settings groups; an instance is a snapshot of the values.

    ``slug`` identifies the group. ``fieldset`` is the title of the section that
    shows its settings, which other groups may share; HomePort looks sections up
    by title. ``prefix`` turns a field name into the key of its setting.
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
        return {
            field.name: f"{cls.prefix}{field.name.upper()}"
            for field in dataclasses.fields(cls)
        }

    @classmethod
    def load(cls) -> Self:
        """The current values, read in one query.

        A stored value that does not have the declared type reads as the default.
        """
        keys = cls.keys()
        stored = _setting_model().objects.get_values(*keys.values())
        values = {}
        for field, hint, spec in get_field_metadata(cls):
            key = keys[field.name]
            value, ok = coerce_value(hint, stored[key], choices=spec.choices)
            if not ok:
                value = field.default
                if key not in _reported_keys:
                    _reported_keys.add(key)
                    logger.warning(
                        "The value of setting %s does not have the declared type; "
                        "using the default.",
                        key,
                    )
            values[field.name] = value
        return cls(**values)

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
    """``(key, entry, rule, public)`` of each setting of ``group``, where
    ``entry`` is its ``CONSTANCE_CONFIG`` tuple."""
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
        if hint not in _SUPPORTED_TYPES:
            raise ImproperlyConfigured(
                f"Setting {keys[field.name]} has unsupported type {hint!r}."
            )
        meta: _SettingSpec = field.metadata[_SETTING_META_KEY]
        entry: tuple[Any, ...] = (field.default, spec.help_text)
        if meta.secret:
            entry += (registry.SECRET_FIELD_TYPE,)
        elif spec.choices is not None:
            entry += (registry.CHOICE_FIELD_TYPE,)
        rule = SettingRule(hint, spec.choices, spec.min_value, spec.max_value)
        errors = rule.errors(field.default)
        if errors:
            raise ImproperlyConfigured(
                f"The default of setting {keys[field.name]} breaks its own rule: "
                f"{errors[0]}"
            )
        yield keys[field.name], entry, rule, meta.public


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
        for key, entry, rule, is_public in _declarations(group):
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
            fieldsets[group.fieldset] = (*fieldsets.get(group.fieldset, ()), key)
    return {
        "CONFIGURATION_RULES": rules,
        "CONSTANCE_CONFIG": config,
        "CONSTANCE_CONFIG_CHOICES": choices,
        "CONSTANCE_CONFIG_FIELDSETS": fieldsets,
        "PUBLIC_CONSTANCE_SETTINGS": tuple(public),
    }
