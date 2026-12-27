"""Tests for scripts/check_ty_ignores.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import check_ty_ignores as checker  # noqa: E402


def test_accepts_preceding_comment_reason(tmp_path: Path):
    f = tmp_path / "ok.py"
    f.write_text(
        "# Stubs do not model this dynamic attribute.\n"
        "x = obj.foo  # ty: ignore[missing-attribute]\n"
    )
    assert checker.check_file(f) == []


def test_accepts_inline_reason(tmp_path: Path):
    f = tmp_path / "ok.py"
    f.write_text("x = obj.foo  # ty: ignore[missing-attribute]  # dynamic attr\n")
    assert checker.check_file(f) == []


def test_rejects_blanket_ignore(tmp_path: Path):
    f = tmp_path / "bad.py"
    f.write_text("# Reason\nx = obj.foo  # ty: ignore\n")
    violations = checker.check_file(f)
    assert len(violations) == 1
    assert "rule name" in violations[0][1]


def test_rejects_missing_reason(tmp_path: Path):
    f = tmp_path / "bad.py"
    f.write_text("x = obj.foo  # ty: ignore[missing-attribute]\n")
    violations = checker.check_file(f)
    assert len(violations) == 1
    assert "reason comment" in violations[0][1]


def test_ignores_noqa_as_reason(tmp_path: Path):
    f = tmp_path / "bad.py"
    f.write_text("x = obj.foo  # ty: ignore[missing-attribute]  # noqa: E501\n")
    violations = checker.check_file(f)
    assert len(violations) == 1
