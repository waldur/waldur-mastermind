import inspect

from django.conf import settings
from django.core.checks import Error, Warning, register
from django.urls import get_resolver
from pydantic.v1 import ValidationError
from rest_framework import serializers

from waldur_core.core.metadata import WaldurConfiguration
from waldur_core.core.serializers import DRF_META_OPTIONS, META_OPTIONS


@register()
def settings_are_valid(app_configs, **kwargs):
    errors = []
    try:
        WaldurConfiguration(**settings._wrapped.__dict__)
    except ValidationError as e:
        errors.append(
            Error(
                "Settings are invalid",
                hint=e.json(),
                id="waldur.E001",
            )
        )
    return errors


def serializer_classes():
    stack = list(serializers.BaseSerializer.__subclasses__())
    seen = set()
    while stack:
        cls = stack.pop()
        if cls in seen:
            continue
        seen.add(cls)
        stack.extend(cls.__subclasses__())
        # Serializers that tests define to exercise this check.
        if ".tests." not in cls.__module__:
            yield cls


def _reads_before_drf(serializer_class, readers):
    """Whether one of ``readers`` comes before DRF's classes in the MRO.

    DRF's ``get_fields()``, ``validate()`` and ``build_field()`` do not call
    ``super()``, so a reader listed after them never runs.
    """
    mro = serializer_class.__mro__
    first_drf = next(
        index
        for index, cls in enumerate(mro)
        if cls.__module__.startswith("rest_framework.")
    )
    return any(reader in mro[:first_drf] for reader in readers)


def meta_option_warnings(serializer_classes):
    errors = []
    for serializer_class in serializer_classes:
        name = f"{serializer_class.__module__}.{serializer_class.__qualname__}"
        own_meta = serializer_class.__dict__.get("Meta")
        for option, value in vars(own_meta or object).items():
            if (
                option.startswith("_")
                or option in DRF_META_OPTIONS
                or option in META_OPTIONS
                # An import into the Meta body, not an option.
                or inspect.isclass(value)
                or inspect.ismodule(value)
            ):
                continue
            errors.append(
                Warning(
                    f"{name}.Meta.{option} is read by nothing.",
                    hint=(
                        "A misspelled option, or one DRF no longer supports? "
                        "Otherwise register it with register_meta_option() "
                        "next to the class that reads it."
                    ),
                    obj=serializer_class,
                    id="waldur.serializers.W001",
                )
            )
        meta = getattr(serializer_class, "Meta", None)
        if meta is None:
            continue
        for option, spec in META_OPTIONS.items():
            if not spec.readers or not hasattr(meta, option):
                continue
            if spec.applies is not None and not spec.applies(serializer_class):
                continue
            if _reads_before_drf(serializer_class, spec.readers):
                continue
            readers = " or ".join(reader.__name__ for reader in spec.readers)
            errors.append(
                Warning(
                    f"{name}.Meta.{option} is set, but {readers} does not come "
                    "before DRF's classes in its bases, so nothing reads it.",
                    hint=f"List {readers} first in the bases of {name}.",
                    obj=serializer_class,
                    id="waldur.serializers.W002",
                )
            )
    return errors


@register()
def serializer_meta_options(app_configs, **kwargs):
    """Every serializer Meta option is one that something reads.

    DRF ignores what it does not know, so ``read_ony_fields``, DRF 2's
    ``write_only_fields`` or ``protected_fields`` on a serializer that lacks
    the mixin reading it would otherwise change nothing, without a word.

    Warnings, not errors: Django runs the checks before ``migrate`` too, and a
    stray option must not stop a deployment. ``test_serializer_meta_options``
    fails the unit suite on any of them.
    """
    # Load every app's serializers, through the views the URLconf imports.
    get_resolver().url_patterns
    return meta_option_warnings(serializer_classes())
