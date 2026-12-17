"""RPO and RTO as durations: written as "30m", "4h", "2d" or a number of
seconds, kept as seconds, and shown in the largest unit that divides them."""

import re

UNITS = (("d", 86400), ("h", 3600), ("m", 60), ("s", 1))
SECONDS = dict(UNITS)
PATTERN = re.compile(r"^\s*(\d+)\s*([smhd])\s*$")
# No objective is longer than this; it also keeps the seconds inside the
# database's integer column.
MAX_SECONDS = 10 * 365 * 86400


def parse(value) -> int:
    """Seconds of ``value``; ValueError for anything that is not a positive
    duration of at most ten years."""
    if isinstance(value, bool):
        raise ValueError(value)
    if isinstance(value, int):
        seconds = value
    else:
        text = str(value).strip()
        if text.isdigit():
            seconds = int(text)
        else:
            match = PATTERN.match(text.lower())
            if not match:
                raise ValueError(value)
            seconds = int(match.group(1)) * SECONDS[match.group(2)]
    if not 0 < seconds <= MAX_SECONDS:
        raise ValueError(value)
    return seconds


def normalize(seconds: int | None) -> str:
    """``seconds`` in the largest unit that divides them: 14400 is "4h"."""
    if not seconds:
        return ""
    for unit, size in UNITS:
        if seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"
