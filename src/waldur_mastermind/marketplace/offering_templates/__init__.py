"""Offering templates domain module within ``waldur_mastermind.marketplace``."""

from pathlib import Path

PRESETS_DIRECTORY = Path(__file__).resolve().parent / "presets"


def __getattr__(name: str):
    if name in ("filters", "models", "serializers", "urls", "views", "engine"):
        import importlib

        return importlib.import_module(f".{name}", __name__)
    from . import engine

    if hasattr(engine, name):
        return getattr(engine, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
