"""What counts as a use, and the comparison with the record."""

import json
import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_unused_code as check  # noqa: E402


def unused(files, overrides=()):
    """The names reported for ``{path: source}``."""
    return [
        d.qualname
        for d in check.find_unused(
            [(path, textwrap.dedent(text)) for path, text in files.items()],
            is_override=lambda d: d.qualname in overrides,
        )
    ]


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
    }
    result = check.compare(
        [definition("plugin"), definition("old"), definition("new")], record
    )
    assert [d.name for d in result.new] == ["new"]
    assert result.stale == ["src/app/a.py::gone"]


def test_moved_code_is_not_new():
    record = {"allowed": {}, "baseline": ["src/app/a.py::old"]}
    result = check.compare([definition("old", "src/app/b.py")], record)
    assert not result.new
    assert [d.path for d in result.moved] == ["src/app/b.py"]
    assert result.stale == ["src/app/a.py::old"]


def test_allowed_needs_a_reason(tmp_path):
    record = tmp_path / "record.json"
    record.write_text(json.dumps({"allowed": {"src/app/a.py::plugin": " "}}))
    with pytest.raises(SystemExit, match="without a reason"):
        check.load_record(record)
