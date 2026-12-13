"""Read-only value object around an offering's option definitions.

``Offering.options`` and ``Offering.resource_options`` are stored in JSONB as
``{"order": [...], "options": {name: definition}}`` (or empty / ``None``).
``OptionSchema`` replaces repeated ``(offering.options or {}).get("options") or {}``
dict traversal with one defensive, non-mutating wrapper.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class OptionSchema:
    """Immutable view over an offering's order-form or resource option definitions."""

    options: dict[str, dict[str, Any]]
    order: tuple[str, ...] = ()

    @classmethod
    def from_raw(cls, raw: Any) -> OptionSchema:
        """Build an ``OptionSchema`` from a raw JSON dict (or ``None``)."""
        if not isinstance(raw, Mapping):
            return cls(options={}, order=())
        raw_options = raw.get("options")
        options: dict[str, dict[str, Any]] = (
            {
                name: option if isinstance(option, dict) else {}
                for name, option in raw_options.items()
                if isinstance(name, str)
            }
            if isinstance(raw_options, Mapping)
            else {}
        )
        raw_order = raw.get("order")
        order = (
            tuple(name for name in raw_order if isinstance(name, str))
            if isinstance(raw_order, list | tuple)
            else ()
        )
        return cls(options=options, order=order)

    @classmethod
    def of_order(cls, offering: Any) -> OptionSchema:
        """The order-form options (``offering.options``)."""
        return cls.from_raw(getattr(offering, "options", None))

    @classmethod
    def of_resource(cls, offering: Any) -> OptionSchema:
        """The resource options (``offering.resource_options``)."""
        return cls.from_raw(getattr(offering, "resource_options", None))

    def __bool__(self) -> bool:
        return bool(self.options)

    def __len__(self) -> int:
        return len(self.options)

    def __contains__(self, name: object) -> bool:
        return name in self.options

    def __iter__(self) -> Iterator[str]:
        return iter(self.options)

    def get(
        self, name: str, default: dict[str, Any] | None = None
    ) -> dict[str, Any] | None:
        return self.options.get(name, default)

    def items(self):
        return self.options.items()

    def of_type(self, option_type: str) -> dict[str, dict[str, Any]]:
        """Options whose ``type`` equals ``option_type``."""
        return {
            name: option
            for name, option in self.options.items()
            if option.get("type") == option_type
        }

    def matching(
        self, predicate: Callable[[dict[str, Any]], bool]
    ) -> dict[str, dict[str, Any]]:
        """Options for which ``predicate(option)`` holds."""
        return {
            name: option for name, option in self.options.items() if predicate(option)
        }

    def with_options(self, updated: Mapping[str, dict[str, Any]]) -> OptionSchema:
        """Return a new schema carrying ``updated`` options without mutating ``self``."""
        return OptionSchema(options=dict(updated), order=self.order)

    def to_dict(self) -> dict[str, Any]:
        """Serialize back to the ``{"order": [...], "options": {...}}`` JSON shape."""
        return {
            "order": list(self.order),
            "options": dict(self.options),
        }
