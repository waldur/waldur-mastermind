"""Offering merge domain module within ``waldur_mastermind.marketplace``."""

_ENGINE_EXPORTS = frozenset(
    {
        "CROSS_TYPE_MERGEABLE_TYPES",
        "PLAN_REFERENCES",
        "OfferingMergeError",
        "build_preview",
        "execute",
        "logger",
        "preview",
        "preview_selection",
        "suggest_mapping",
        "undo",
        "undo_blockers",
    }
)

__all__ = sorted(_ENGINE_EXPORTS)


def __getattr__(name: str):
    if name in _ENGINE_EXPORTS:
        from . import engine

        return getattr(engine, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
