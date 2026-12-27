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
        pytest.param(record(**{"src/a/tests/test_a.py": ["x", "y"]}), id="unchanged"),
        pytest.param(record(**{"src/a/tests/test_a.py": ["x"]}), id="fixed"),
        pytest.param(
            record(**{"src/b/tests/test_b.py": ["x", "y"]}),
            id="moved to another test file",
        ),
    ],
)
def test_a_record_that_does_not_grow_passes(after):
    allowed, _ = checker.verdict(
        record(**{"src/a/tests/test_a.py": ["x", "y"]}), after, lock_changed=False
    )
    assert allowed


def test_a_record_that_grows_fails_and_names_what_was_added():
    allowed, message = checker.verdict(
        record(**{"src/a/tests/test_a.py": ["x"]}),
        record(**{"src/a/tests/test_a.py": ["x", "x"], "src/b/tests/test_b.py": ["y"]}),
        lock_changed=False,
    )
    assert not allowed
    assert "src/a/tests/test_a.py: x (+1)" in message
    assert "src/b/tests/test_b.py: y (+1)" in message


def test_dropping_test_errors_cannot_mask_new_production_errors():
    before = record(**{"src/a/tests/test_a.py": ["x", "x", "x"]})
    after = record(**{"src/a/models.py": ["y"]})
    allowed, message = checker.verdict(before, after, lock_changed=False)
    assert not allowed
    assert "src/a/models.py: y (+1)" in message


def test_a_record_may_grow_in_untouched_files_with_the_lock_file():
    allowed, _ = checker.verdict(
        record(),
        record(**{"src/a/models.py": ["x"]}),
        lock_changed=True,
        modified_files={"src/b/views.py"},
    )
    assert allowed


def test_a_record_may_not_grow_in_modified_files_even_when_lock_changed():
    allowed, message = checker.verdict(
        record(),
        record(**{"src/a/models.py": ["x"]}),
        lock_changed=True,
        modified_files={"src/a/models.py"},
    )
    assert not allowed
    assert "src/a/models.py: x (+1)" in message
