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
from waldur_core.core.typed_options import coerce_value, get_field_metadata, option

logger = logging.getLogger(__name__)

_SETTING_META_KEY = "setting"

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
) -> T:
    """Declare one setting of a group.

    ``secret`` encrypts the stored value and keeps it out of API responses and of
    the group's ``repr()``. ``public`` serves it to everyone in
    ``/api/configuration/``.
    """
    if secret and public:
        raise TypeError("A secret setting cannot be public.")
    if secret and choices is not None:
        raise TypeError("A secret setting cannot have choices.")
    field: Any = option(
        default=default, help_text=help_text, choices=choices, redact_in_repr=secret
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

        None resets a setting to its default. Raises ``SettingLocked`` if a person
        changes a setting that the deployment manages.
        """
        keys = cls.keys()
        unknown = sorted(changes.keys() - keys.keys())
        if unknown:
            raise TypeError(f"{cls.__name__} has no settings {', '.join(unknown)}.")
        for field, hint, spec in get_field_metadata(cls):
            value = changes.get(field.name)
            if value is None:
                continue
            _, ok = coerce_value(hint, value, choices=spec.choices)
            if not ok:
                raise TypeError(
                    f"{cls.__name__}.{field.name} cannot hold a value of type "
                    f"{type(value).__name__}."
                )
        _setting_model().objects.set_many(
            {keys[name]: value for name, value in changes.items()},
            source=source,
            source_detail=source_detail,
            user=user,
        )


def _declarations(group: type[SettingsGroup]):
    """``(key, entry, choices, public)`` of each setting of ``group``, where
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
    for field, _hint, spec in get_field_metadata(group):
        meta: _SettingSpec = field.metadata[_SETTING_META_KEY]
        entry: tuple[Any, ...] = (field.default, spec.help_text)
        if meta.secret:
            entry += (registry.SECRET_FIELD_TYPE,)
        elif spec.choices is not None:
            entry += (registry.CHOICE_FIELD_TYPE,)
        yield keys[field.name], entry, spec.choices, meta.public


def assemble(
    groups: Iterable[type[SettingsGroup]],
    *,
    config: Mapping[str, tuple[Any, ...]],
    choices: Mapping[str, Sequence[Any]],
    fieldsets: Mapping[str, Sequence[str]],
    public: Sequence[str],
) -> dict[str, Any]:
    """The ``CONSTANCE_*`` Django settings: the given declarations, which are not
    changed, and those of ``groups``.

    A section keeps its place in ``fieldsets``; one that is not there goes last.
    """
    config, choices, public = dict(config), dict(choices), list(public)
    fieldsets = {title: tuple(keys) for title, keys in fieldsets.items()}
    owners = dict.fromkeys(config, "constance_settings.py")
    slugs: dict[str, str] = {}
    for group in groups:
        name = f"{group.__module__}.{group.__qualname__}"
        if group.slug in slugs:
            raise ImproperlyConfigured(
                f"Settings groups {slugs[group.slug]} and {name} share the slug "
                f"{group.slug}."
            )
        slugs[group.slug] = name
        for key, entry, key_choices, is_public in _declarations(group):
            if key in owners:
                raise ImproperlyConfigured(
                    f"Setting {key} is declared twice: in {owners[key]} and in {name}."
                )
            owners[key] = name
            config[key] = entry
            if key_choices is not None:
                choices[key] = key_choices
            if is_public:
                public.append(key)
            fieldsets[group.fieldset] = (*fieldsets.get(group.fieldset, ()), key)
    return {
        "CONSTANCE_CONFIG": config,
        "CONSTANCE_CONFIG_CHOICES": choices,
        "CONSTANCE_CONFIG_FIELDSETS": fieldsets,
        "PUBLIC_CONSTANCE_SETTINGS": tuple(public),
    }
