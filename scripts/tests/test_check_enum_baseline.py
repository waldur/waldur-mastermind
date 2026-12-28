"""How violations of the enum rules are named, and compared with the baseline."""

import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_enum_baseline as check  # noqa: E402

SOURCE = textwrap.dedent(
    """\
    class Order(models.Model):
        class States:
            NEW = 1
            CHOICES = ((NEW, "New"),)

        kind = models.CharField(
            choices=[("a", "A")],
        )

        @extend_schema(filters=ChoiceField(choices=["a"]))
        def list(self): ...


    LEVEL = ChoiceField(choices=["a"])
    register(ChoiceField(choices=["a"]))
    """
)
A = check.Violation("src/a.py", 3, "plain-choices-class", "A")
B = check.Violation("src/b.py", 9, "literal-choices", "B.kind")
BASELINE = {
    "plain-choices-class": {"src/a.py": ["A"]},
    "literal-choices": {"src/b.py": ["B.kind"]},
}


@pytest.mark.parametrize(
    ("rule", "start", "end", "name"),
    [
        ("plain-choices-class", 2, 4, "Order.States"),
        ("literal-choices", 6, 8, "Order.kind"),
        ("literal-choices", 10, 10, "Order.list"),
        ("literal-choices", 14, 14, "LEVEL"),
        ("literal-choices", 15, 15, "<module>"),
    ],
)
def test_a_violation_is_named_after_its_place(rule, start, end, name):
    assert check.name_of(SOURCE, rule, start, end) == name


def test_a_violation_that_cannot_be_named_is_an_error():
    with pytest.raises(LookupError):
        check.name_of(SOURCE, "plain-choices-class", 6, 8)


def test_semgrep_results_become_violations(tmp_path):
    (tmp_path / "order.py").write_text(SOURCE)
    result = {
        "check_id": "semgrep.plain-choices-class",
        "path": "order.py",
        "start": {"line": 2},
        "end": {"line": 4},
    }
    assert check.violations_of({"results": [result]}, tmp_path) == [
        check.Violation("order.py", 2, "plain-choices-class", "Order.States")
    ]


def test_a_file_semgrep_gave_up_on_is_reported():
    timeout = {"type": "Timeout", "path": "src/a.py"}
    warning = {"type": "PartialParsing", "path": "src/b.py"}
    report = {"results": [], "errors": [timeout, timeout, warning]}
    assert check.unscanned(report) == ["src/a.py"]


def test_recorded_violations_pass():
    result = check.compare([A, B], BASELINE, ["src"])
    assert (result.new, result.fixed) == ([], [])


def test_an_unrecorded_violation_is_new():
    other = check.Violation("src/a.py", 20, "plain-choices-class", "Other")
    assert check.compare([A, B, other], BASELINE, ["src"]).new == [other]


def test_a_second_violation_of_a_recorded_name_is_new():
    again = check.Violation("src/a.py", 30, "plain-choices-class", "A")
    assert check.compare([A, again, B], BASELINE, ["src"]).new == [again]


def test_a_recorded_violation_that_is_gone_is_fixed():
    assert check.compare([A], BASELINE, ["src"]).fixed == [B.key]


def test_files_that_were_not_scanned_are_not_fixed():
    assert check.compare([A], BASELINE, ["src/a.py"]).fixed == []


def test_write_only_drops_entries_unless_new_ones_are_accepted():
    new = check.Violation("src/c.py", 1, "literal-choices", "C.kind")
    result = check.compare([A, new], BASELINE, ["src"])
    kept = {
        "literal-choices": {},
        "named-choices": {},
        "plain-choices-class": {"src/a.py": ["A"]},
    }

    assert check.updated(BASELINE, result, accept_new=False) == kept
    kept["literal-choices"] = {"src/c.py": ["C.kind"]}
    assert check.updated(BASELINE, result, accept_new=True) == kept


@pytest.mark.parametrize(
    ("argv", "code"), [([], 1), (["--write"], 1), (["--write", "--accept-new"], 0)]
)
def test_exit_code_for_a_new_violation(monkeypatch, tmp_path, argv, code):
    monkeypatch.setattr(check, "scan", lambda paths: [A])
    baseline = tmp_path / "baseline.json"
    assert check.main([*argv, "--baseline", str(baseline)]) == code
