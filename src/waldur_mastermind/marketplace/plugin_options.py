"""Typed frozen Value Objects for offering ``plugin_options``.

A plugin declares its ``plugin_options`` keys once as a ``@dataclass(frozen=True)``
subclass of :class:`PluginOptions` using ``waldur_core.core.typed_options.option``:

.. code-block:: python

    @dataclass(frozen=True)
    class OpenStackPluginOptions(PluginOptions):
        storage_mode: Literal["fixed", "dynamic"] = option(
            default="fixed",
            help_text="Storage mode for OpenStack offering",
        )

Static type checkers (``ty``) check callers against the dataclass directly,
:meth:`PluginOptions.of` reads an offering's JSON defensively with defaults, and
``serializer_from_options`` of the same module derives the DRF ``Serializer`` class.
"""

from __future__ import annotations

import dataclasses
import logging
from collections.abc import Mapping
from typing import Any, Self

from waldur_core.core.typed_options import (
    coerce_value,
    get_field_metadata,
    is_field_redacted_in_repr,
)

logger = logging.getLogger(__name__)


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
        for f, hint, spec in get_field_metadata(cls):
            if f.name not in raw:
                continue
            raw_val = raw[f.name]
            redact = cls._should_redact_field(f)
            field_label = f"{cls.__name__}.{f.name}"
            coerced, ok = coerce_value(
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
