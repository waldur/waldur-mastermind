"""When ty's baseline may change, and when it may not."""

import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_ty_baseline as checker  # noqa: E402


def record(**files):
    entries = {
        name: [{"rule": rule} for rule in rules] for name, rules in files.items()
    }
    return checker.counts(json.dumps({"version": 0, "files": entries}))


@pytest.mark.parametrize(
    "after",
    [
        pytest.param(record(a=["x", "y"]), id="unchanged"),
        pytest.param(record(a=["x"]), id="fixed"),
        pytest.param(record(b=["x", "y"]), id="moved to another file"),
    ],
)
def test_a_record_that_does_not_grow_passes(after):
    allowed, _ = checker.verdict(record(a=["x", "y"]), after, lock_changed=False)
    assert allowed


def test_a_record_that_grows_fails_and_names_what_was_added():
    allowed, message = checker.verdict(
        record(a=["x"]), record(a=["x", "x"], b=["y"]), lock_changed=False
    )
    assert not allowed
    assert "a: x (+1)" in message
    assert "b: y (+1)" in message


def test_a_record_may_grow_with_the_lock_file():
    allowed, _ = checker.verdict(record(), record(a=["x"]), lock_changed=True)
    assert allowed
