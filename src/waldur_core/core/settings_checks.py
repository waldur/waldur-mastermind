"""Startup warnings about values in static settings that nothing reads.

A deployment changes the ``WALDUR_*`` dictionaries in ``override.conf.py``, which
is plain Python: a misspelled key is stored next to the real one, and assigning a
whole dictionary drops the keys it leaves out. The checks compare the dictionaries
with ``DECLARED_SETTINGS``, the copy ``base_settings`` takes before any deployment
file runs.

Warnings, not errors, so that an upgrade does not stop a deployment that starts
today. A message names sections, keys and types and never a value, as many of the
values are secrets. The content of a nested dictionary is not checked: in most of
them the keys are the deployment's own.
"""

from collections.abc import Mapping
from difflib import get_close_matches

from django.conf import settings
from django.core.checks import Warning, register

from waldur_core.configuration import registry
from waldur_core.core.metadata import WaldurConfiguration


def _closest_key(key, declared):
    """The declared key that ``key`` looks like a misspelling of, or None."""
    by_upper_name = {name.upper(): name for name in declared}
    matches = get_close_matches(str(key).upper(), by_upper_name, n=1, cutoff=0.7)
    return by_upper_name[matches[0]] if matches else None


def _has_declared_type(value, default):
    """Whether ``value`` can stand in for ``default``, the only declaration of
    a type that an extension's dictionary has."""
    if default is None:
        # Says nothing about the type of a value.
        return True
    if isinstance(value, bool) or isinstance(default, bool):
        # bool is a subclass of int, but True is not a number of days.
        return isinstance(value, bool) and isinstance(default, bool)
    if isinstance(default, float):
        return isinstance(value, int | float)
    if isinstance(default, list | tuple):
        return isinstance(value, list | tuple)
    if isinstance(default, Mapping):
        return isinstance(value, Mapping)
    return isinstance(value, type(default))


def _unknown_key(section, key, declared):
    name = f"{section}[{key!r}]"
    if registry.has(key):
        return Warning(
            f"{name} has no effect: {key} is a runtime setting.",
            hint=(
                f"Remove it from the deployment's settings file and set {key} in "
                "the administration settings, or in a file applied with "
                "`waldur override_settings`."
            ),
            id="waldur.settings.W002",
        )
    closest = _closest_key(key, declared)
    return Warning(
        f"{name} has no effect: {section} has no such key.",
        hint=(
            f"Did you mean {closest!r}?"
            if closest
            else "Remove it from the deployment's settings file."
        ),
        id="waldur.settings.W001",
    )


def _wrong_type(name, value, default):
    return Warning(
        f"{name} must be of type {type(default).__name__}, not {type(value).__name__}.",
        id="waldur.settings.W004",
    )


def section_warnings(section, current, declared, check_types):
    """Compare one dictionary with its declaration.

    ``check_types`` is off for the sections of ``metadata.py``, whose types the
    check ``waldur.E001`` validates.
    """
    if not isinstance(current, Mapping):
        return [_wrong_type(section, current, declared)] if check_types else []

    warnings = [
        _unknown_key(section, key, declared) for key in current if key not in declared
    ]
    lost = [key for key in declared if key not in current]
    if lost:
        warnings.append(
            Warning(
                f"{section} has lost declared keys: {', '.join(lost)}.",
                hint=(
                    "Assigning a whole dictionary drops the keys it leaves out. "
                    f"Change one key at a time: {section}[{lost[0]!r}] = ..."
                ),
                id="waldur.settings.W003",
            )
        )
    if check_types:
        warnings.extend(
            _wrong_type(f"{section}[{key!r}]", current[key], default)
            for key, default in declared.items()
            if key in current and not _has_declared_type(current[key], default)
        )
    return warnings


@register()
def static_settings_are_declared(app_configs, **kwargs):
    """Report the keys of the ``WALDUR_*`` dictionaries that nothing declares,
    the declared ones that are gone and, for extensions, values of a wrong type."""
    warnings = []
    for section, declared in settings.DECLARED_SETTINGS.items():
        warnings.extend(
            section_warnings(
                section,
                getattr(settings, section, None),
                declared,
                check_types=section not in WaldurConfiguration.__fields__,
            )
        )
    return warnings
