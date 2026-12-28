"""Unit tests for tests/split_tests.py — how CI spreads the suite over its jobs.

Run with:
    pytest tests/test_split_tests.py -v
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent))

from split_tests import (  # noqa: E402
    Durations,
    assign_groups,
    class_key,
    durations_from_report,
)

pytest_plugins = ["pytester"]

NO_HISTORY = Durations(default=1.0, classes={})


def ids(class_name: str, count: int) -> list[str]:
    return [f"src/app/tests/test_x.py::{class_name}::test_{i}" for i in range(count)]


@pytest.mark.parametrize(
    ("nodeid", "key"),
    [
        ("src/app/tests/test_x.py::FooTest::test_a", "src.app.tests.test_x.FooTest"),
        ("src/app/tests/test_x.py::test_a", "src.app.tests.test_x"),
        ("src/app/tests/test_x.py::test_a[b::c/d.py]", "src.app.tests.test_x"),
    ],
)
def test_class_key_is_the_classname_of_the_junit_report(nodeid, key):
    assert class_key(nodeid) == key


def test_every_test_runs_in_exactly_one_group():
    nodeids = [*ids("ATest", 7), *ids("BTest", 3), *ids("CTest", 1), *ids("DTest", 5)]
    groups = assign_groups(nodeids, 3, NO_HISTORY)
    assert set(groups) == set(nodeids)
    assert set(groups.values()) == {1, 2, 3}


def test_a_class_is_never_split():
    nodeids = [nodeid for name in "ABCDEFG" for nodeid in ids(f"{name}Test", 9)]
    groups = assign_groups(nodeids, 4, NO_HISTORY)
    for name in "ABCDEFG":
        assert len({groups[nodeid] for nodeid in ids(f"{name}Test", 9)}) == 1


def test_groups_are_balanced_by_recorded_time_not_by_test_count():
    durations = Durations(default=1.0, classes={"src.app.tests.test_x.SlowTest": 10.0})
    nodeids = [*ids("SlowTest", 2), *ids("ATest", 10), *ids("BTest", 10)]
    groups = assign_groups(nodeids, 2, durations)
    slow = groups[ids("SlowTest", 1)[0]]
    assert groups[ids("ATest", 1)[0]] != slow
    assert groups[ids("BTest", 1)[0]] != slow


def test_every_job_computes_the_same_groups_whatever_the_order():
    nodeids = [nodeid for name in "ABCDEFG" for nodeid in ids(f"{name}Test", 3)]
    assert assign_groups(nodeids, 3, NO_HISTORY) == assign_groups(
        nodeids[::-1], 3, NO_HISTORY
    )


def test_durations_keep_the_slow_classes_and_average_the_rest():
    def case(classname, seconds):
        return {"classname": classname, "execution_time": seconds}

    report = {
        "test_suites": [
            {"test_cases": [case("a.SlowTest", 6.0), case("a.SlowTest", 8.0)]},
            {"test_cases": [case("a.QuickTest", 0.2), case("b.QuickTest", 0.4)]},
        ]
    }
    durations = durations_from_report(report)
    assert durations.classes == {"a.SlowTest": 7.0}
    assert durations.default == pytest.approx(0.3)


def test_a_report_without_tests_is_refused():
    # The parent pipeline has one: its unit tests run in the child pipeline.
    with pytest.raises(ValueError, match="no tests"):
        durations_from_report({"test_suites": []})


def test_plugin_runs_each_test_in_one_group_and_keeps_classes_whole(
    pytester, monkeypatch
):
    pytester.makepyfile(
        test_sample="""
        import unittest

        class ATest(unittest.TestCase):
            def test_1(self): pass
            def test_2(self): pass

        class BTest(unittest.TestCase):
            def test_1(self): pass
            def test_2(self): pass
        """
    )
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parent))
    monkeypatch.delenv("DJANGO_SETTINGS_MODULE", raising=False)
    ran: Counter[str] = Counter()
    for group in (1, 2):
        result = pytester.runpytest_subprocess(
            "-p",
            "split_tests",
            "-p",
            "no:django",
            "-p",
            "no:tach",
            "--split-count=2",
            f"--split-group={group}",
            "-v",
        )
        result.assert_outcomes(passed=2, deselected=2)
        classes = {line.split("::")[1] for line in result.outlines if " PASSED" in line}
        assert len(classes) == 1
        ran.update(classes)
    assert ran == {"ATest": 1, "BTest": 1}
