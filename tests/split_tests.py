"""Pytest plugin that spreads the unit tests over parallel CI jobs.

``tests/waldur-test`` loads it with ``-p split_tests``. A test class goes to one
job as a whole: a class spread over several jobs builds its ``setUpTestData``
again in each of them. The jobs are balanced by how long the classes took
before, which ``test_durations.json`` records. The file may be out of date: a
class it does not know counts as average, so only the balance suffers.

Refresh it from a finished pipeline of the unit tests (the child pipeline of
"Run tests dynamically"), preferably one that ran the whole suite::

    glab api projects/waldur%2Fwaldur-mastermind/pipelines/<id>/test_report |
        python tests/split_tests.py
"""

from __future__ import annotations

import json
import sys
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

DURATIONS_FILE = Path(__file__).with_name("test_durations.json")

# Classes quicker than this in total are not worth a line in the file.
MIN_RECORDED_SECONDS = 5


@dataclass(frozen=True)
class Durations:
    """Average seconds per test, by class."""

    default: float
    classes: Mapping[str, float]

    def of(self, key: str) -> float:
        return self.classes.get(key, self.default)


def load_durations(path: Path = DURATIONS_FILE) -> Durations:
    data = json.loads(path.read_text())
    return Durations(default=data["default"], classes=data["classes"])


def class_key(nodeid: str) -> str:
    """The class of a test, or its module, as the JUnit report names it."""
    owner = nodeid.partition("[")[0].rpartition("::")[0]
    path, _, name = owner.partition("::")
    module = path.removesuffix(".py").replace("/", ".")
    return f"{module}.{name.replace('::', '.')}" if name else module


def assign_groups(
    nodeids: Iterable[str], group_count: int, durations: Durations
) -> dict[str, int]:
    """The group, counted from 1, of each test.

    Each job works this out for itself, so the result may depend on nothing but
    the set of tests: the longest class first, each to the emptiest group.
    """
    classes: defaultdict[str, list[str]] = defaultdict(list)
    for nodeid in nodeids:
        classes[class_key(nodeid)].append(nodeid)
    seconds = {key: durations.of(key) * len(tests) for key, tests in classes.items()}
    load = [0.0] * group_count
    groups = {}
    for key in sorted(classes, key=lambda key: (-seconds[key], key)):
        group = load.index(min(load))
        load[group] += seconds[key]
        groups.update(dict.fromkeys(classes[key], group + 1))
    return groups


def durations_from_report(report: Mapping[str, Any]) -> Durations:
    """Durations of a GitLab pipeline test report."""
    total: Counter[str] = Counter()
    count: Counter[str] = Counter()
    for suite in report["test_suites"]:
        for case in suite["test_cases"]:
            total[case["classname"]] += case["execution_time"]
            count[case["classname"]] += 1
    if not count:
        raise ValueError("The report has no tests. Is it of the child pipeline?")
    slow = {key for key in total if total[key] >= MIN_RECORDED_SECONDS}
    quick = total.keys() - slow
    quick_count = sum(count[key] for key in quick)
    return Durations(
        default=round(sum(total[key] for key in quick) / max(quick_count, 1), 3),
        classes={key: round(total[key] / count[key], 2) for key in sorted(slow)},
    )


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("split the tests over parallel jobs")
    group.addoption("--split-count", type=int, help="Number of jobs.")
    group.addoption("--split-group", type=int, help="The job to run, from 1.")


@pytest.hookimpl(wrapper=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> Iterator[None]:
    # After the other plugins, so that tests -m deselects do not count.
    yield
    group_count = config.getoption("--split-count")
    if not group_count:
        return
    group = config.getoption("--split-group")
    groups = assign_groups(
        (item.nodeid for item in items), group_count, load_durations()
    )
    config.hook.pytest_deselected(
        items=[item for item in items if groups[item.nodeid] != group]
    )
    items[:] = [item for item in items if groups[item.nodeid] == group]


def main() -> None:
    durations = durations_from_report(json.load(sys.stdin))
    DURATIONS_FILE.write_text(
        json.dumps(
            {"default": durations.default, "classes": durations.classes}, indent=1
        )
        + "\n"
    )
    print(f"{DURATIONS_FILE.name}: {len(durations.classes)} classes")


if __name__ == "__main__":
    main()
