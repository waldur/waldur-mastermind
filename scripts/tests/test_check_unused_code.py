"""What counts as a use, and the comparison with the record."""

import json
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_unused_code as check  # noqa: E402
from ty_references import Location, find_references  # noqa: E402


def find(files, overrides=()):
    return check.find_unused(
        [(path, textwrap.dedent(text)) for path, text in files.items()],
        is_override=lambda d: d.qualname in overrides,
    )


def unused(files, overrides=()):
    """The names nothing in ``{path: source}`` uses."""
    return [d.qualname for d in find(files, overrides) if not d.tests_only]


def used_by_tests(files, overrides=()):
    return [d.qualname for d in find(files, overrides) if d.tests_only]


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("def helper(): pass", ["helper"]),
        ("async def helper(): pass", ["helper"]),
        ("LIMIT = 1", ["LIMIT"]),
        ("LIMIT: int = 1", ["LIMIT"]),
        ("def helper(): pass\nhelper()", []),
        # Its own name, a comment and a docstring do not keep it.
        ("def helper():\n    return helper()", ["helper"]),
        ('def helper():\n    """See helper."""\n# helper', ["helper"]),
        # A class goes as a whole, without its methods.
        ("class Gone:\n    def method(self): pass", ["Gone"]),
        ("class Kept:\n    def method(self): pass\nKept()", ["Kept.method"]),
        ("class Kept:\n    def __str__(self): pass\nKept()", []),
        # Optional imports are often guarded.
        ("if True:\n    def helper(): pass", ["helper"]),
    ],
)
def test_definitions(source, expected):
    assert unused({"src/app/a.py": source}) == expected


@pytest.mark.parametrize(
    ("path", "text", "used"),
    [
        ("src/app/b.py", "from app.a import helper", True),
        ("src/app/tests/test_a.py", "helper()", True),
        ("src/app/b.py", "PATH = 'app.a.helper'\nPATH", True),
        ("src/app/templates/page.html", "{{ x.helper }}", True),
        ("pyproject.toml", 'run = "app.a:helper"', True),
        ("README.md", "`helper`", False),
        ("docs/architecture/unused-code.json", '{"src/app/a.py::helper": ""}', False),
    ],
)
def test_where_a_use_counts(path, text, used):
    found = unused({"src/app/a.py": "def helper(): pass", path: text})
    assert found == ([] if used else ["helper"])


@pytest.mark.parametrize(
    "path",
    [
        "src/app/tests/test_a.py",
        "src/app/tests/data/page.html",
        "src/app/conftest.py",
        "src/app/testing.py",
        "src/app/server/test_settings.py",
    ],
)
def test_used_by_tests_only(path):
    files = {"src/app/a.py": "def helper(): pass", path: "helper()"}
    assert used_by_tests(files) == ["helper"]
    assert not unused(files)
    files["src/app/b.py"] = "helper()"
    assert not find(files)


def test_method_of_a_class_tests_use():
    """The class is reported, and so is what not even tests use of it."""
    files = {
        "src/app/a.py": "class A:\n    def used(self): pass\n    def not_used(self): pass",
        "src/app/tests/test_a.py": "A().used()",
    }
    assert used_by_tests(files) == ["A"]
    assert unused(files) == ["A.not_used"]


def test_a_name_tests_build_is_not_a_use():
    files = {
        "src/app/a.py": "def cost_trigger_handler(): pass",
        "src/app/tests/test_a.py": 'getattr(a, f"{kind}_trigger_handler")',
    }
    assert unused(files) == ["cost_trigger_handler"]


def test_code_that_is_not_checked():
    source = "def helper(): pass"
    assert not unused(
        {
            "src/app/tests/factories.py": source,
            "src/app/migrations/0001_initial.py": source,
            "scripts/tool.py": source,
        }
    )


def test_a_decorator_may_register_the_function():
    assert not unused({"src/app/a.py": "@register.filter\ndef helper(): pass"})
    assert unused({"src/app/a.py": "@transaction.atomic\ndef helper(): pass"}) == [
        "helper"
    ]


@pytest.mark.parametrize(
    "lookup",
    [
        'getattr(handlers, f"{kind}_trigger_handler")',
        'getattr(handlers, kind + "_trigger_handler")',
        'name = f"{kind}_trigger_handler"\ngetattr(handlers, name)',
        'View.as_view({"get": f"{kind}_trigger_handler"})',
    ],
)
def test_names_built_at_run_time(lookup):
    assert not unused(
        {
            "src/app/handlers.py": "def cost_trigger_handler(): pass",
            "src/app/apps.py": lookup,
        }
    )


@pytest.mark.parametrize(
    "base",
    [
        """
        class Base:
            @classmethod
            def find(cls):
                return cls.__subclasses__()
        Base.find()
        """,
        "class Base: pass\nBase.__subclasses__()",
        "class Base:\n    def __init_subclass__(cls): pass",
        "class Base(metaclass=Registry): pass",
    ],
)
def test_collected_subclasses(base):
    """They are found by their base, also through one in between."""
    assert not unused(
        {
            "src/app/base.py": base,
            "src/app/a.py": """
                class Middle(Base): pass
                class Leaf(Middle): pass
            """,
        }
    )


def test_subclass_of_an_ordinary_class():
    files = {"src/app/a.py": "class Base: pass\nclass Leaf(Base): pass"}
    assert unused(files) == ["Leaf"]


def test_serializer_and_form_hooks():
    source = """
    class Serializer:
        price = Field()
        def get_price(self, obj): pass
        def get_cost(self, obj): pass
        def validate_price(self, value): pass
    Serializer()
    """
    assert unused({"src/app/a.py": source}) == ["Serializer.get_cost"]


def test_a_method_the_library_calls():
    files = {"src/app/a.py": "class A(Lib):\n    def hook(self): pass\nA()"}
    assert unused(files) == ["A.hook"]
    assert not unused(files, overrides={"A.hook"})


def test_celery_task_scheduled_by_name():
    task = '@shared_task(name="app.sync")\ndef sync_everything(): pass'
    assert unused({"src/app/tasks.py": task}) == ["sync_everything"]
    assert not unused(
        {"src/app/tasks.py": task, "src/app/ext.py": 'run({"task": "app.sync"})'}
    )


def test_logger_is_looked_up_in_its_own_module():
    files = {
        "src/app/a.py": "logger = get()",
        "src/app/b.py": "logger = get()\nlogger.info('')",
    }
    assert unused(files) == ["logger"]
    files["src/app/tests/test_a.py"] = "patch('app.a.logger')"
    assert not unused(files)


def definition(name, path="src/app/a.py"):
    return check.Definition(path, 1, "function", name)


def test_compare():
    record = {
        "allowed": {"src/app/a.py::plugin": "why"},
        "baseline": ["src/app/a.py::old", "src/app/a.py::gone"],
        "tests_only": ["src/app/a.py::tested"],
    }
    result = check.compare(
        [definition(n) for n in ("plugin", "old", "tested", "new")], record
    )
    assert [d.name for d in result.new] == ["new"]
    assert result.stale == ["src/app/a.py::gone"]


def test_moved_code_is_not_new():
    record = {"allowed": {}, "baseline": ["src/app/a.py::old"], "tests_only": []}
    result = check.compare([definition("old", "src/app/b.py")], record)
    assert not result.new
    assert [d.path for d in result.moved] == ["src/app/b.py"]
    assert result.stale == ["src/app/a.py::old"]


def test_allowed_needs_a_reason(tmp_path):
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"allowed": {"src/app/a.py::plugin": " "}}))
    with pytest.raises(SystemExit, match="without a reason"):
        check.load_record(record)


def hidden(files, uses):
    """What is found when ty knows ``uses``: ``{(path, name): [(path, line)]}``."""
    files = {path: textwrap.dedent(text) for path, text in files.items()}

    def references(asked):
        return {
            at: [
                Location(*use)
                for (path, name), found in uses.items()
                for use in found
                if path == at.path
                and files[path].splitlines()[at.line - 1][at.column :].startswith(name)
            ]
            for at in asked
        }

    found = check.find_unused(
        list(files.items()), is_override=lambda d: False, references=references
    )
    return [(d.path, d.qualname, d.tests_only) for d in found]


A, B, USER, TEST = "src/app/a.py", "src/app/b.py", "src/app/c.py", "src/app/tests/t.py"
SHARED = {
    A: "def run():\n    return run()",
    B: "def run(): pass",
    USER: "from app import b\nb.run()",
}


def test_a_name_shared_with_a_used_definition():
    # The one use in a.py is the function calling itself.
    uses = {(A, "run"): [(A, 2)], (B, "run"): [(USER, 2)]}
    assert hidden(SHARED, uses) == [(A, "run", False)]
    assert unused(SHARED) == []


def test_a_shared_name_only_tests_use():
    uses = {(A, "run"): [(TEST, 1)], (B, "run"): [(USER, 2)]}
    assert hidden(SHARED, uses) == [(A, "run", True)]


@pytest.mark.parametrize(
    "extra",
    [
        # A package that looks its attributes up in its modules.
        {
            "src/app/__init__.py": "def __getattr__(name):\n    return getattr(a, name)",
        },
        # Imported under another name, here or in a test.
        {"src/app/d.py": "from app.a import run as run_a\nrun_a()"},
        {TEST: "from app.a import run as run_a\nrun_a()"},
        # Named by its import path.
        {"src/app/settings.py": "HANDLER = 'app.a.run'\nHANDLER"},
        # Found by a decorator, or by a task name that is computed.
        {A: "@register\ndef run(): pass"},
        {A: "@shared_task(name=task_name('run'))\ndef run(): pass"},
    ],
)
def test_a_use_ty_does_not_see(extra):
    assert hidden({**SHARED, **extra}, {(B, "run"): [(USER, 2)]}) == []


def test_a_class_is_collected_by_its_own_bases():
    files = {
        "src/app/base.py": "class Base:\n    def __init_subclass__(cls): pass",
        A: "from app.base import Base\nclass Rule(Base): pass",
        B: "class Rule: pass",
        USER: "from app.a import Rule\nRule",
    }
    assert hidden(files, {}) == [(B, "Rule", False)]


def test_a_command_built_on_another_command():
    commands = "src/app/management/commands"
    files = {
        f"{commands}/dump.py": "class Command(BaseCommand): pass",
        f"{commands}/alias.py": "from .dump import Command as Dump\nclass Command(Dump): pass",
    }
    assert hidden(files, {}) == []


def test_ty_that_sees_no_uses_is_an_error():
    files = {f"src/app/m{i}.py": "def run(): pass" for i in range(20)}
    with pytest.raises(SystemExit, match="does not see this checkout"):
        hidden({**files, USER: "run()"}, {})


def test_ty_tells_definitions_with_one_name_apart(tmp_path):
    """Against the real language server, laid out as this repository is."""
    files = {
        "src/__init__.py": "",
        "src/app/__init__.py": "",
        A: "def run(): pass",
        B: "import os\n\n\nasync def run(): pass",
        USER: "from app import b as module\n\nmodule.run()",
    }
    for path, text in files.items():
        file = tmp_path / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text + "\n")
    in_a, in_b = Location(A, 1, 4), Location(B, 4, 10)
    assert find_references(tmp_path, [in_a, in_b]) == {
        in_a: [],
        in_b: [Location(USER, 3, 7)],
    }
