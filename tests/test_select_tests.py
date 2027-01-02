"""Unit tests for tests/select_tests.py — the dynamic test selection logic.

Focus: the .gitlab-ci.yml diff inspection that decides whether a CI-only
change requires a full test run.

Run with:
    pytest tests/test_select_tests.py -v
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent))

from select_tests import (  # noqa: E402
    build_line_to_top_level_key_map,
    collect_touched_top_level_keys,
    parse_diff_hunks,
)

# ---------------------------------------------------------------------------
# build_line_to_top_level_key_map
# ---------------------------------------------------------------------------


def test_line_to_key_map_simple_jobs():
    yaml = textwrap.dedent("""\
        Generate OpenAPI schema:
          stage: deploy
          script:
            - foo
        Build docker image for tests:
          stage: build
          script:
            - bar
        """)
    m = build_line_to_top_level_key_map(yaml)
    assert m[1] == "Generate OpenAPI schema"
    assert m[2] == "Generate OpenAPI schema"
    assert m[4] == "Generate OpenAPI schema"
    assert m[5] == "Build docker image for tests"
    assert m[7] == "Build docker image for tests"


def test_line_to_key_map_anchors():
    yaml = textwrap.dedent("""\
        .unit_test_rules: &unit_test_rules
          rules:
            - if: $CI_COMMIT_BRANCH == "develop"
        Run unit tests:
          <<: *unit_test_rules
        """)
    m = build_line_to_top_level_key_map(yaml)
    assert m[1] == ".unit_test_rules"
    assert m[3] == ".unit_test_rules"
    assert m[4] == "Run unit tests"


def test_line_to_key_map_top_level_lists():
    """Top-level keys whose value is a list (include:, stages:)."""
    yaml = textwrap.dedent("""\
        include:
          - project: foo
            file: bar.yml
        stages:
          - build
          - test
        """)
    m = build_line_to_top_level_key_map(yaml)
    assert m[1] == "include"
    assert m[2] == "include"
    assert m[3] == "include"
    assert m[4] == "stages"
    assert m[6] == "stages"


def test_line_to_key_map_comments_and_blanks():
    yaml = textwrap.dedent("""\
        # Top-level comment
        Generate OpenAPI schema:
          # comment inside job
          stage: deploy

          script:
            - foo
        """)
    m = build_line_to_top_level_key_map(yaml)
    assert m[1] is None  # comment before any key
    assert m[2] == "Generate OpenAPI schema"
    assert m[3] == "Generate OpenAPI schema"
    assert m[5] == "Generate OpenAPI schema"  # blank line


def test_line_to_key_map_ignores_list_items_at_col_0():
    """A list item like '- foo' at column 0 should NOT become a key."""
    yaml = textwrap.dedent("""\
        Job A:
          stage: deploy
        - this_is_weird_but_should_not_become_a_key
        Job B:
          stage: test
        """)
    m = build_line_to_top_level_key_map(yaml)
    assert m[1] == "Job A"
    assert m[3] == "Job A"  # stays attributed to Job A
    assert m[4] == "Job B"


# ---------------------------------------------------------------------------
# parse_diff_hunks
# ---------------------------------------------------------------------------


def test_parse_diff_hunks_basic():
    diff = textwrap.dedent("""\
        diff --git a/.gitlab-ci.yml b/.gitlab-ci.yml
        index 1234567..abcdefg 100644
        --- a/.gitlab-ci.yml
        +++ b/.gitlab-ci.yml
        @@ -10,3 +10,4 @@
        @@ -100,1 +101,2 @@
        """)
    hunks = parse_diff_hunks(diff)
    assert hunks == [(10, 3, 10, 4), (100, 1, 101, 2)]


def test_parse_diff_hunks_default_count():
    """When count is omitted, default to 1."""
    diff = "@@ -42 +42 @@"
    assert parse_diff_hunks(diff) == [(42, 1, 42, 1)]


def test_parse_diff_hunks_zero_count():
    """When count is 0, no lines were added/removed at that location."""
    diff = "@@ -10,0 +11,3 @@"
    assert parse_diff_hunks(diff) == [(10, 0, 11, 3)]


# ---------------------------------------------------------------------------
# collect_touched_top_level_keys (integration)
# ---------------------------------------------------------------------------


BASE_YAML = textwrap.dedent("""\
    Generate OpenAPI schema:
      stage: deploy
      script:
        - echo schema
    Build docker image for tests:
      stage: build
      script:
        - buildah build
    Run unit tests:
      stage: test
      script:
        - pytest
    """)


def test_collect_touched_keys_only_deploy():
    head_yaml = textwrap.dedent("""\
        Generate OpenAPI schema:
          stage: deploy
          script:
            - echo schema-v2
        Build docker image for tests:
          stage: build
          script:
            - buildah build
        Run unit tests:
          stage: test
          script:
            - pytest
        """)
    diff = textwrap.dedent("""\
        @@ -4,1 +4,1 @@
        -    - echo schema
        +    - echo schema-v2
        """)
    touched = collect_touched_top_level_keys(diff, BASE_YAML, head_yaml)
    assert touched == {"Generate OpenAPI schema"}


def test_collect_touched_keys_test_job():
    head_yaml = textwrap.dedent("""\
        Generate OpenAPI schema:
          stage: deploy
          script:
            - echo schema
        Build docker image for tests:
          stage: build
          script:
            - buildah build
        Run unit tests:
          stage: test
          script:
            - pytest -x
        """)
    diff = textwrap.dedent("""\
        @@ -12,1 +12,1 @@
        -    - pytest
        +    - pytest -x
        """)
    touched = collect_touched_top_level_keys(diff, BASE_YAML, head_yaml)
    assert touched == {"Run unit tests"}


def test_collect_touched_keys_multiple_jobs():
    head_yaml = textwrap.dedent("""\
        Generate OpenAPI schema:
          stage: deploy
          script:
            - echo schema-v2
        Build docker image for tests:
          stage: build
          script:
            - buildah build --new-flag
        Run unit tests:
          stage: test
          script:
            - pytest
        """)
    diff = textwrap.dedent("""\
        @@ -4,1 +4,1 @@
        -    - echo schema
        +    - echo schema-v2
        @@ -8,1 +8,1 @@
        -    - buildah build
        +    - buildah build --new-flag
        """)
    touched = collect_touched_top_level_keys(diff, BASE_YAML, head_yaml)
    assert touched == {"Generate OpenAPI schema", "Build docker image for tests"}


# ---------------------------------------------------------------------------
# Decision logic via mocked ci_diff_affects_tests
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_diff_inputs(monkeypatch):
    """Replace subprocess.check_output to return preset diff/yaml content."""
    state: dict = {}

    def fake_check_output(cmd, text=True):
        if cmd[:2] == ["git", "diff"]:
            return state["diff"]
        if cmd[:2] == ["git", "show"]:
            arg = cmd[2]
            if arg.endswith(":.gitlab-ci.yml"):
                sha = arg.split(":", 1)[0]
                return state["base"] if sha == "BASE" else state["head"]
        raise AssertionError(f"unexpected command: {cmd}")

    import select_tests

    monkeypatch.setattr(select_tests.subprocess, "check_output", fake_check_output)
    return state


def test_no_full_run_when_a_job_that_runs_on_its_own_changes(fake_diff_inputs):
    """A test-stage job outside the unit-suite pipeline validates itself."""
    fake_diff_inputs["base"] = BASE_YAML
    fake_diff_inputs["head"] = BASE_YAML.replace("- pytest", "- pytest -x")
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -12,1 +12,1 @@
        -    - pytest
        +    - pytest -x
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


def test_no_full_run_for_deploy_only_change(fake_diff_inputs):
    fake_diff_inputs["base"] = BASE_YAML
    fake_diff_inputs["head"] = BASE_YAML.replace("- echo schema", "- echo schema-v2")
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -4,1 +4,1 @@
        -    - echo schema
        +    - echo schema-v2
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


def test_full_run_when_unit_test_rules_change(fake_diff_inputs):
    base = textwrap.dedent("""\
        .unit_test_rules: &unit_test_rules
          rules:
            - if: $SKIP_TESTS == "true"
              when: never
            - if: $CI_COMMIT_BRANCH == "develop"
        Generate OpenAPI schema:
          stage: deploy
          script:
            - echo schema
        """)
    head = textwrap.dedent("""\
        .unit_test_rules: &unit_test_rules
          rules:
            - if: $SKIP_TESTS == "true"
              when: never
            - if: $CI_COMMIT_BRANCH == "main"
        Generate OpenAPI schema:
          stage: deploy
          script:
            - echo schema
        """)
    fake_diff_inputs["base"] = base
    fake_diff_inputs["head"] = head
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -5,1 +5,1 @@
        -    - if: $CI_COMMIT_BRANCH == "develop"
        +    - if: $CI_COMMIT_BRANCH == "main"
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is True


def test_full_run_when_global_include_changes(fake_diff_inputs):
    base = textwrap.dedent("""\
        include:
          - project: a
            file: b.yml
        Generate OpenAPI schema:
          stage: deploy
        """)
    head = textwrap.dedent("""\
        include:
          - project: a
            file: c.yml
        Generate OpenAPI schema:
          stage: deploy
        """)
    fake_diff_inputs["base"] = base
    fake_diff_inputs["head"] = head
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -3,1 +3,1 @@
        -    file: b.yml
        +    file: c.yml
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is True


def test_no_full_run_when_diff_is_empty(fake_diff_inputs):
    fake_diff_inputs["base"] = BASE_YAML
    fake_diff_inputs["head"] = BASE_YAML
    fake_diff_inputs["diff"] = ""
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


# ---------------------------------------------------------------------------
# Only the unit-suite pipeline's keys force a full run (#1778)
# ---------------------------------------------------------------------------

EXTENDS_YAML = textwrap.dedent("""\
    .runner base:
      image: python
    .Unit test runner:
      extends: .runner base
      stage: test
      script:
        - pytest
    Generate test pipeline:
      extends: .Unit test runner
      script:
        - tests/generate-pipeline.sh
    Run migration tests:
      extends: .Unit test runner
      script:
        - waldur migrate
    Run type checkings:
      extends: .Unit test runner
      script:
        - uv run ty check src/a.py
    Test Multi-arch docker image build:
      stage: test
      script:
        - buildah build
    Upload configuration guide:
      stage: postdeploy
      script:
        - echo upload
    """)


def test_unit_suite_keys_follow_extends():
    from select_tests import GitLabSafeLoader, unit_suite_keys

    config = yaml.load(EXTENDS_YAML, Loader=GitLabSafeLoader)
    keys = unit_suite_keys(config)
    assert {".Unit test runner", ".runner base", "Generate test pipeline"} <= keys
    assert "Run migration tests" not in keys
    assert "Run type checkings" not in keys


def test_unit_suite_keys_survive_extends_cycle():
    """A malformed config must not hang or recurse forever."""
    from select_tests import GitLabSafeLoader, unit_suite_keys

    config = yaml.load(
        textwrap.dedent("""\
            .Unit test runner:
              extends: B
            B:
              extends: .Unit test runner
            """),
        Loader=GitLabSafeLoader,
    )
    assert "B" in unit_suite_keys(config)


def _edit(fake_diff_inputs, old, new, line):
    fake_diff_inputs["base"] = EXTENDS_YAML
    fake_diff_inputs["head"] = EXTENDS_YAML.replace(old, new)
    fake_diff_inputs["diff"] = f"@@ -{line},1 +{line},1 @@\n-    {old}\n+    {new}\n"
    from select_tests import ci_diff_affects_tests

    return ci_diff_affects_tests("BASE", "HEAD")


def test_no_full_run_when_type_checked_file_list_changes(fake_diff_inputs):
    """30 of 86 full runs in the #1778 sample: a file added to the type checker's list
    (e.g. !7750). The job checks itself; the unit suite is unchanged."""
    assert (
        _edit(
            fake_diff_inputs,
            "- uv run ty check src/a.py",
            "- uv run ty check src/a.py src/b.py",
            19,
        )
        is False
    )


def test_no_full_run_when_job_inherits_test_stage(fake_diff_inputs):
    """Jobs extending `.Unit test runner` run on their own, not in the suite."""
    assert (
        _edit(fake_diff_inputs, "- waldur migrate", "- waldur migrate --noinput", 15)
        is False
    )


def test_full_run_when_the_unit_test_runner_changes(fake_diff_inputs):
    assert _edit(fake_diff_inputs, "- pytest", "- pytest -x", 7) is True


def test_full_run_when_a_template_of_the_runner_changes(fake_diff_inputs):
    assert _edit(fake_diff_inputs, "image: python", "image: python:3.14", 2) is True


def test_full_run_when_the_selector_job_changes(fake_diff_inputs):
    assert (
        _edit(
            fake_diff_inputs,
            "- tests/generate-pipeline.sh",
            "- sh tests/generate-pipeline.sh",
            11,
        )
        is True
    )


def test_no_full_run_for_image_build_job(fake_diff_inputs):
    """A buildah job sits in `test` but cannot affect the Python suite."""
    fake_diff_inputs["base"] = EXTENDS_YAML
    fake_diff_inputs["head"] = EXTENDS_YAML.replace(
        "- buildah build", "- buildah build --platform=linux/amd64"
    )
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -11,1 +11,1 @@
        -    - buildah build
        +    - buildah build --platform=linux/amd64
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


# ---------------------------------------------------------------------------
# Second-level attribution: rules-only diffs (#293)
# ---------------------------------------------------------------------------

RULES_YAML = textwrap.dedent("""\
    Generate OpenAPI schema:
      extends: .Unit test runner
      stage: test
      rules:
        - if: $CI_PIPELINE_SOURCE == "merge_request_event"
      script:
        - waldur spectacular
    """)


def test_changed_job_keys_sees_through_merge_anchors():
    """Swapping which rules anchor a job merges reads as a `rules` change.

    The diff line says `<<: *other`, but PyYAML resolves merge keys, so the
    comparison sees `rules` and nothing else. Line attribution reported `<<`
    and so missed the exemption.
    """
    from select_tests import GitLabSafeLoader, changed_job_keys

    def load(anchor_rules):
        return yaml.load(
            textwrap.dedent(f"""\
                .a: &a
                  rules: [{{if: A}}]
                .b: &b
                  rules: [{{if: B}}]
                Job:
                  <<: *{anchor_rules}
                  stage: test
                  script: [pytest]
                """),
            Loader=GitLabSafeLoader,
        )

    assert changed_job_keys("Job", load("a"), load("b")) == {"rules"}
    assert changed_job_keys("Job", load("a"), load("a")) == set()
    assert changed_job_keys("Nope", load("a"), load("a")) is None


def test_changed_job_keys_ignores_comments():
    """A comment changes no key, so the job compares as unchanged."""
    from select_tests import GitLabSafeLoader, changed_job_keys

    base = yaml.load(
        "Job:\n  stage: test\n  script: [pytest]\n", Loader=GitLabSafeLoader
    )
    head = yaml.load(
        "Job:\n  # explanatory comment\n  stage: test\n  script: [pytest]\n",
        Loader=GitLabSafeLoader,
    )
    assert changed_job_keys("Job", base, head) == set()


def test_no_full_run_when_only_rules_change(fake_diff_inputs):
    """The !6135 case: gating a test job's rules must not run the suite."""
    fake_diff_inputs["base"] = RULES_YAML
    fake_diff_inputs["head"] = RULES_YAML.replace(
        '    - if: $CI_PIPELINE_SOURCE == "merge_request_event"\n',
        '    - if: $CI_PIPELINE_SOURCE == "merge_request_event"\n'
        "      changes:\n        - src/**/*\n",
    )
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -5,0 +6,2 @@
        +      changes:
        +        - src/**/*
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


def test_no_full_run_when_script_changes_alongside_rules(fake_diff_inputs):
    """Neither the rules nor the script of a job outside the unit suite
    reach it: `Generate OpenAPI schema` runs on its own."""
    head = RULES_YAML.replace("- waldur spectacular", "- waldur spectacular --validate")
    fake_diff_inputs["base"] = RULES_YAML
    fake_diff_inputs["head"] = head
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -5,1 +5,1 @@
        -    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
        +    - if: $CI_PIPELINE_SOURCE == "schedule"
        @@ -7,1 +7,1 @@
        -    - waldur spectacular
        +    - waldur spectacular --validate
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


def test_no_full_run_when_new_anchor_added_after_test_infrastructure(fake_diff_inputs):
    """The !6137 case.

    Adding a documented anchor immediately after `.unit_test_rules` blamed the
    new comment block on `.unit_test_rules` — test infrastructure — and forced a
    full run, even though that key was untouched and the jobs below only swapped
    which rules anchor they merge.
    """
    base = textwrap.dedent("""\
        .unit_test_rules: &unit_test_rules
          rules:
            - if: $CI_PIPELINE_SOURCE == "merge_request_event"
              changes: [src/**/*, .gitlab-ci.yml]
        Check Action decorators:
          stage: test
          <<: *unit_test_rules
          script: [check]
        """)
    head = textwrap.dedent("""\
        .unit_test_rules: &unit_test_rules
          rules:
            - if: $CI_PIPELINE_SOURCE == "merge_request_event"
              changes: [src/**/*, .gitlab-ci.yml]

        # Documentation for the new anchor. These comment lines sit between the
        # two keys and were previously attributed to .unit_test_rules.
        .source_analysis_rules: &source_analysis_rules
          rules:
            - if: $CI_PIPELINE_SOURCE == "merge_request_event"
              changes: [src/**/*]
        Check Action decorators:
          stage: test
          <<: *source_analysis_rules
          script: [check]
        """)
    fake_diff_inputs["base"] = base
    fake_diff_inputs["head"] = head
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -4,0 +5,8 @@
        +
        +# Documentation for the new anchor. These comment lines sit between the
        +# two keys and were previously attributed to .unit_test_rules.
        +.source_analysis_rules: &source_analysis_rules
        +  rules:
        +    - if: $CI_PIPELINE_SOURCE == "merge_request_event"
        +      changes: [src/**/*]
        @@ -7,1 +15,1 @@
        -  <<: *unit_test_rules
        +  <<: *source_analysis_rules
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False


# ---------------------------------------------------------------------------
# Path classification and selection (select_paths)
# ---------------------------------------------------------------------------

from select_tests import (  # noqa: E402
    CODEBASE_WIDE_TESTS,
    is_local_only,
    is_test_irrelevant,
    pyproject_affects_tests,
    select_paths,
)

GRAPH = {
    "waldur_core.core": set(),
    "waldur_core.structure": {"waldur_core.core"},
    "waldur_mastermind.marketplace": {"waldur_core.core", "waldur_core.structure"},
    "waldur_mastermind.proposal": {"waldur_mastermind.marketplace"},
    "waldur_mastermind.chat": set(),
}


def _apps(paths):
    return {
        p.removeprefix("src/").replace("/", ".")
        for p in paths
        if p not in CODEBASE_WIDE_TESTS
    }


@pytest.mark.parametrize(
    "path,expected",
    [
        ("src/waldur_core/core/migrations/0046_x.py", True),
        ("src/waldur_core/core/locale/et/LC_MESSAGES/django.po", True),
        ("docs/guides/foo.md", True),
        ("src/waldur_core/core/models.py", False),
        ("src/waldur_core/core/tests/test_x.py", False),
    ],
)
def test_is_test_irrelevant(path, expected):
    assert is_test_irrelevant(path) is expected


@pytest.mark.parametrize(
    "path,expected",
    [
        ("src/waldur_mastermind/marketplace/tests/test_x.py", True),
        ("src/waldur_mastermind/marketplace/templates/marketplace/a.html", True),
        ("src/waldur_mastermind/marketplace/static/x.js", True),
        ("src/waldur_mastermind/marketplace/management/commands/x.py", False),
        ("src/waldur_mastermind/marketplace/serializers.py", False),
    ],
)
def test_is_local_only(path, expected):
    assert is_local_only(path) is expected


def test_shared_change_fans_out_to_direct_dependents():
    paths = select_paths(["src/waldur_core/structure/models.py"], GRAPH, None)
    assert _apps(paths) == {"waldur_core.structure", "waldur_mastermind.marketplace"}


def test_test_only_change_does_not_fan_out():
    paths = select_paths(
        ["src/waldur_mastermind/marketplace/tests/test_orders.py"], GRAPH, None
    )
    assert _apps(paths) == {"waldur_mastermind.marketplace"}


def test_migration_is_ignored_but_its_test_selects_the_app():
    paths = select_paths(
        [
            "src/waldur_core/core/migrations/0046_seed.py",
            "src/waldur_core/core/tests/test_seed.py",
        ],
        GRAPH,
        None,
    )
    assert _apps(paths) == {"waldur_core.core"}


def test_migration_alone_selects_nothing():
    assert (
        select_paths(["src/waldur_core/core/migrations/0046_seed.py"], GRAPH, None)
        == []
    )


def test_mixed_change_fans_out_only_from_shared_files():
    paths = select_paths(
        [
            "src/waldur_core/core/tests/test_x.py",  # local-only: no fan-out
            "src/waldur_mastermind/marketplace/serializers.py",  # shared: fan-out
        ],
        GRAPH,
        None,
    )
    assert _apps(paths) == {
        "waldur_core.core",
        "waldur_mastermind.marketplace",
        "waldur_mastermind.proposal",
    }


def test_new_app_not_in_graph_is_not_silently_dropped():
    # The graph always lists every app (with an empty set), so a file in a
    # newly added app maps to it.
    paths = select_paths(["src/waldur_mastermind/chat/views.py"], GRAPH, None)
    assert _apps(paths) == {"waldur_mastermind.chat"}


def test_permissions_is_no_longer_a_full_run_trigger():
    graph = dict(GRAPH, **{"waldur_core.permissions": set()})
    graph["waldur_core.structure"] = {"waldur_core.permissions"}
    paths = select_paths(["src/waldur_core/permissions/serializers.py"], graph, None)
    assert paths != ["src"]
    assert _apps(paths) == {"waldur_core.permissions", "waldur_core.structure"}


def test_full_run_triggers_still_win():
    assert select_paths(["uv.lock"], GRAPH, None) == ["src"]
    assert select_paths(["src/waldur_core/server/base_settings.py"], GRAPH, None) == [
        "src"
    ]
    assert select_paths(["conftest.py"], GRAPH, None) == ["src"]


def test_selector_change_runs_selector_tests_not_suite():
    assert select_paths(["tests/select_tests.py"], GRAPH, None) == [
        "tests/test_select_tests.py"
    ]
    assert select_paths(["tests/build_dependency_graph.py"], GRAPH, None) == [
        "tests/test_select_tests.py"
    ]


def test_splitter_change_runs_splitter_tests_not_suite():
    for source in ("tests/split_tests.py", "tests/test_durations.json"):
        assert select_paths([source], GRAPH, None) == ["tests/test_split_tests.py"]


def test_codebase_wide_tests_run_when_their_app_is_not_selected():
    # A new viewset in marketplace must still meet the checks that walk every
    # route, although waldur_core is not among marketplace's dependents.
    paths = select_paths(["src/waldur_mastermind/marketplace/views.py"], GRAPH, None)
    assert set(CODEBASE_WIDE_TESTS) <= set(paths)


def test_codebase_wide_tests_are_not_repeated_inside_a_selected_app():
    paths = select_paths(["src/waldur_core/structure/models.py"], GRAPH, None)
    assert "src/waldur_core/structure" in paths
    assert not [p for p in paths if p.startswith("src/waldur_core/structure/")]
    assert "src/waldur_core/core/tests/test_facets.py" in paths


def test_codebase_wide_tests_need_a_selected_app():
    assert select_paths(["tests/select_tests.py"], GRAPH, None) == [
        "tests/test_select_tests.py"
    ]
    assert select_paths(["docs/guides/foo.md"], GRAPH, None) == []


def test_codebase_wide_tests_exist():
    root = Path(__file__).resolve().parent.parent
    for test in CODEBASE_WIDE_TESTS:
        path, _, node = test.partition("::")
        source = (root / path).read_text()
        assert not node or f"class {node}(" in source, test


def test_pyproject_without_endpoints_is_a_full_run():
    assert select_paths(["pyproject.toml"], GRAPH, None) == ["src"]


BASE_PYPROJECT = textwrap.dedent("""\
    [project]
    name = "waldur-mastermind"
    version = "7.0.0"
    dependencies = ["django==5.1"]

    [dependency-groups]
    dev = ["pytest"]

    [tool.ruff]
    line-length = 88
    """)


def test_pyproject_version_bump_does_not_affect_tests():
    head = BASE_PYPROJECT.replace('version = "7.0.0"', 'version = "7.1.0"')
    assert pyproject_affects_tests(BASE_PYPROJECT, head) is False


def test_pyproject_ruff_config_does_not_affect_tests():
    head = BASE_PYPROJECT.replace("line-length = 88", "line-length = 100")
    assert pyproject_affects_tests(BASE_PYPROJECT, head) is False


def test_pyproject_dependency_change_affects_tests():
    head = BASE_PYPROJECT.replace("django==5.1", "django==5.2")
    assert pyproject_affects_tests(BASE_PYPROJECT, head) is True


def test_pyproject_dev_group_change_affects_tests():
    head = BASE_PYPROJECT.replace('dev = ["pytest"]', 'dev = ["pytest", "freezegun"]')
    assert pyproject_affects_tests(BASE_PYPROJECT, head) is True


def test_pyproject_unparsable_or_missing_affects_tests():
    assert pyproject_affects_tests(BASE_PYPROJECT, "[project\n") is True
    assert pyproject_affects_tests(None, BASE_PYPROJECT) is True


def test_pyproject_version_bump_selects_only_changed_apps(monkeypatch):
    import select_tests

    head = BASE_PYPROJECT.replace('version = "7.0.0"', 'version = "7.1.0"')
    monkeypatch.setattr(
        select_tests,
        "_git_show",
        lambda sha, path: BASE_PYPROJECT if sha == "BASE" else head,
    )
    paths = select_paths(
        ["pyproject.toml", "src/waldur_mastermind/chat/views.py"],
        GRAPH,
        ("BASE", "HEAD"),
    )
    assert _apps(paths) == {"waldur_mastermind.chat"}


# ---------------------------------------------------------------------------
# Diff endpoints: merge request vs merge commit on develop
# ---------------------------------------------------------------------------


@pytest.fixture
def fake_git(monkeypatch):
    import select_tests

    state = {"parents": [], "merge_base": "MB"}

    def check_output(cmd, text=True):
        if cmd[:2] == ["git", "rev-list"]:
            return " ".join([cmd[-1], *state["parents"]]) + "\n"
        raise AssertionError(cmd)

    def run(cmd, **kw):
        assert cmd[:2] == ["git", "merge-base"]
        return type("R", (), {"stdout": state["merge_base"]})()

    monkeypatch.setattr(select_tests.subprocess, "check_output", check_output)
    monkeypatch.setattr(select_tests.subprocess, "run", run)
    return state


def test_endpoints_in_merge_request_use_merge_base(fake_git, monkeypatch):
    from select_tests import get_diff_endpoints

    monkeypatch.setenv("CI_COMMIT_SHA", "HEAD")
    monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "develop")
    assert get_diff_endpoints() == ("MB", "HEAD")


def test_endpoints_for_merge_commit_push_use_first_parent(fake_git, monkeypatch):
    from select_tests import get_diff_endpoints

    monkeypatch.setenv("CI_COMMIT_SHA", "HEAD")
    monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", raising=False)
    fake_git["parents"] = ["P1", "P2"]
    assert get_diff_endpoints() == ("P1", "HEAD")


def test_endpoints_for_plain_push_are_none(fake_git, monkeypatch):
    from select_tests import get_diff_endpoints

    monkeypatch.setenv("CI_COMMIT_SHA", "HEAD")
    monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", raising=False)
    fake_git["parents"] = ["P1"]
    assert get_diff_endpoints() is None


def test_plain_push_defaults_to_full_run(fake_git, monkeypatch):
    from select_tests import get_changed_files

    monkeypatch.setenv("CI_COMMIT_SHA", "HEAD")
    monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", raising=False)
    fake_git["parents"] = ["P1"]
    assert select_paths(get_changed_files(), GRAPH, None) == ["src"]


def test_full_test_run_env_forces_full_suite(monkeypatch, capsys):
    import select_tests

    monkeypatch.setenv("FULL_TEST_RUN", "true")
    select_tests.main()
    assert capsys.readouterr().out.strip() == "src"


# ---------------------------------------------------------------------------
# select_e2e_suites — which waldur-integration-testing suites a change can affect
# ---------------------------------------------------------------------------

from select_tests import select_e2e_suites  # noqa: E402


@pytest.mark.parametrize(
    "changed,expected",
    [
        (["src/waldur_openstack/backend.py"], "openstack"),
        (
            [
                "src/waldur_openstack/views.py",
                "src/waldur_mastermind/marketplace_openstack/handlers.py",
            ],
            "openstack",
        ),
        (
            ["src/waldur_vmware/backend.py", "src/waldur_slurm/models.py"],
            "slurm vmware",
        ),
        (["src/waldur_mastermind/matrix_chat/views.py"], "matrix"),
        (["src/waldur_firecrest/client.py"], "firecrest"),
        (["src/waldur_mastermind/proposal/models.py"], "calls"),
        (["src/waldur_auth_social/views.py"], "oidc"),
        # a plugin's migrations reach the database every suite runs on
        (["src/waldur_openstack/migrations/0099_x.py"], "openstack"),
    ],
)
def test_plugin_changes_select_their_areas(changed, expected):
    assert select_e2e_suites(changed) == expected


@pytest.mark.parametrize(
    "changed",
    [
        ["src/waldur_core/structure/models.py"],
        ["src/waldur_mastermind/marketplace/serializers.py"],
        ["src/waldur_core/logging/enums.py", "src/waldur_openstack/views.py"],
        ["src/waldur_core/core/migrations/0099_x.py"],
        ["src/waldur_mastermind/some_new_app/views.py"],
        ["docker/rootfs/etc/waldur/permissions.yaml"],
        ["Dockerfile"],
        ["pyproject.toml"],
        ["uv.lock"],
    ],
)
def test_shared_code_and_image_changes_select_all(changed):
    assert select_e2e_suites(changed) == "all"


@pytest.mark.parametrize(
    "changed",
    [
        ["src/waldur_openstack/tests/test_instance.py"],
        ["src/waldur_core/structure/tests/test_project.py"],
        ["src/waldur_core/core/locale/et/LC_MESSAGES/django.po"],
        ["src/waldur_azure/backend.py"],
        [".gitlab-ci.yml", "tests/select_tests.py", "docs/guides/x.md"],
        [""],
    ],
)
def test_changes_no_suite_exercises_select_none(changed):
    assert select_e2e_suites(changed) == "none"


@pytest.mark.parametrize(
    "changed,expected",
    [
        # The three suites that run a site agent: FirecREST identity, SLURM
        # multi-offering and "site agent configured from Waldur".
        (["src/waldur_mastermind/marketplace_site_agent/views.py"], "site_agent"),
        (["src/waldur_mastermind/marketplace_site_agent/handlers.py"], "site_agent"),
        (["src/waldur_mastermind/reporting/views.py"], "reporting"),
        (["src/waldur_openstack/instance_reports.py"], "openstack reporting"),
        (
            ["src/waldur_mastermind/demo_presets/presets/minimal_quickstart.json"],
            "a11y",
        ),
        (["src/waldur_mastermind/invoices/topups.py"], "credits"),
        (
            ["src/waldur_mastermind/demo_presets/presets/credit_management.json"],
            "credits",
        ),
        (["src/waldur_core/users/scim/server/users_view.py"], "scim"),
        (["src/waldur_mastermind/marketplace_metrics/rollups.py"], "metrics openstack"),
        (["src/waldur_mastermind/marketplace_metrics/views.py"], "metrics openstack"),
        (
            [
                "src/waldur_mastermind/demo_presets/management/commands/"
                "export_structure.py"
            ],
            "robot",
        ),
        (
            ["src/waldur_mastermind/demo_presets/presets/call_management.json"],
            "calls",
        ),
        (
            ["src/waldur_mastermind/demo_presets/presets/openstack_cloud.json"],
            "openstack",
        ),
    ],
)
def test_new_areas_are_selected_by_their_paths(changed, expected):
    assert select_e2e_suites(changed) == expected


def test_a_site_agent_change_no_longer_selects_firecrest_alone():
    """marketplace_site_agent/ used to select FirecREST alone (#1653)."""
    assert (
        select_e2e_suites(["src/waldur_mastermind/marketplace_site_agent/views.py"])
        == "site_agent"
    )


@pytest.mark.parametrize(
    "changed",
    [
        ["src/waldur_mastermind/marketplace/orders/views.py"],
        ["src/waldur_mastermind/marketplace/orders/services/review.py"],
        ["src/waldur_core/core/utils.py"],
        ["src/waldur_core/core/views.py"],
        # The parts of the new areas' code that every suite reaches.
        ["src/waldur_mastermind/reporting/serializers.py"],
        ["src/waldur_mastermind/reporting/urls.py"],
        ["src/waldur_mastermind/invoices/ledger.py"],
        ["src/waldur_core/users/scim/handlers.py"],
        ["src/waldur_mastermind/marketplace/posix/glauth.py"],
        # Connected to every order, resource and user save by marketplace/apps.py.
        ["src/waldur_mastermind/marketplace/site_agent/handlers.py"],
        ["src/waldur_mastermind/marketplace/site_agent/views.py"],
        # Adds has_metrics to every project response; runs on every migrate.
        ["src/waldur_mastermind/marketplace_metrics/apps.py"],
        ["src/waldur_mastermind/marketplace_metrics/handlers.py"],
        ["src/waldur_mastermind/marketplace_metrics/models.py"],
        # The preset loader and what it runs.
        ["src/waldur_mastermind/demo_presets/manifest.py"],
        ["src/waldur_mastermind/demo_presets/management/commands/import_structure.py"],
        ["src/waldur_mastermind/demo_presets/management/commands/cleanup_structure.py"],
        ["src/waldur_mastermind/demo_presets/management/commands/demo_presets.py"],
        # Commands the code itself calls: a Celery task, the preset loader.
        [
            "src/waldur_mastermind/marketplace/management/commands/"
            "init_component_usage_reporting.py"
        ],
        ["src/waldur_core/permissions/management/commands/import_roles.py"],
        # Settings the image does load.
        ["src/waldur_core/server/base_settings.py"],
        # A dev-only file does not hide a shared one beside it.
        [
            "src/waldur_core/server/dev_settings.py",
            "src/waldur_mastermind/marketplace/models.py",
        ],
    ],
)
def test_shared_paths_still_select_all(changed):
    assert select_e2e_suites(changed) == "all"


@pytest.mark.parametrize(
    "changed",
    [
        # Commands the stack never runs, and no code calls or imports.
        ["src/waldur_core/core/management/commands/print_settings.py"],
        ["src/waldur_mastermind/marketplace/management/commands/archive_offering.py"],
        [
            "src/waldur_mastermind/invoices/management/commands/"
            "backfill_credit_ledger.py"
        ],
        # Also inside a plugin area: the stack does not run it there either.
        [
            "src/waldur_mastermind/marketplace_openstack/management/commands/"
            "import_tenant_quotas.py"
        ],
        # Presets no job loads, or that the suite replaces with fixtures/.
        ["src/waldur_mastermind/demo_presets/presets/efp.json"],
        ["src/waldur_mastermind/demo_presets/presets/e2e_testing.json"],
        # Settings the image never loads, and the unit suite's conftest.
        ["src/waldur_core/server/dev_settings.py"],
        ["src/waldur_core/server/dev_settings_glauth.py"],
        ["src/waldur_core/server/dev_matrix_settings.py"],
        ["src/waldur_core/server/test_settings_local.py"],
        ["src/waldur_core/server/doc_settings.py"],
        ["src/waldur_core/server/support_validation_settings.py"],
        ["src/waldur_core/server/conftest.py"],
        # Already outside src/ and the image files.
        ["scripts/generate_preset_billing_data.py"],
    ],
)
def test_dev_only_paths_select_none(changed):
    assert select_e2e_suites(changed) == "none"


def test_dev_only_paths_do_not_hide_an_area():
    changed = [
        "src/waldur_core/core/management/commands/print_settings.py",
        "src/waldur_mastermind/marketplace_metrics/views.py",
    ]
    assert select_e2e_suites(changed) == "metrics openstack"


def test_no_command_is_inert_when_one_is_called_by_expression(monkeypatch):
    import select_tests

    monkeypatch.setattr(select_tests, "e2e_reachable_commands", lambda: None)
    changed = ["src/waldur_core/core/management/commands/print_settings.py"]
    assert select_e2e_suites(changed) == "all"


def test_reachable_commands_follow_call_command_and_imports():
    import select_tests

    reachable = select_tests.e2e_reachable_commands()
    assert reachable is not None
    # call_command in marketplace/usage/tasks.py and demo_presets/manifest.py
    assert "init_component_usage_reporting" in reachable
    assert "import_structure" in reachable
    # imported by create_provider.py
    assert "load_categories" in reachable
    assert "print_settings" not in reachable


def test_every_command_the_stack_runs_exists():
    """A renamed command would leave a stale name in E2E_STACK_COMMANDS."""
    import select_tests

    commands = {
        path.stem for path in select_tests.SRC_ROOT.glob("**/management/commands/*.py")
    }
    django_builtins = {"createcachetable", "migrate", "shell"}
    assert select_tests.E2E_STACK_COMMANDS - django_builtins <= commands


def test_every_file_mapped_to_an_e2e_area_exists():
    """A single file moved away would leave its area with nothing to select it."""
    import select_tests

    for roots in select_tests.E2E_AREAS.values():
        for root in roots:
            if not root.endswith("/"):
                assert (select_tests.PROJECT_ROOT / root).is_file(), root


def test_e2e_runs_everything_outside_merge_requests(monkeypatch, capsys):
    import select_tests

    monkeypatch.delenv("FULL_TEST_RUN", raising=False)
    monkeypatch.delenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", raising=False)
    monkeypatch.setattr(sys, "argv", ["select_tests.py", "--e2e"])
    select_tests.main()
    assert capsys.readouterr().out.strip() == "all"


def test_e2e_full_test_run_runs_everything(monkeypatch, capsys):
    import select_tests

    monkeypatch.setenv("FULL_TEST_RUN", "true")
    monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "develop")
    monkeypatch.setattr(sys, "argv", ["select_tests.py", "--e2e"])
    select_tests.main()
    assert capsys.readouterr().out.strip() == "all"


def test_e2e_on_a_merge_request_selects_from_the_diff(monkeypatch, capsys):
    import select_tests

    monkeypatch.delenv("FULL_TEST_RUN", raising=False)
    monkeypatch.setenv("CI_MERGE_REQUEST_TARGET_BRANCH_NAME", "develop")
    monkeypatch.setattr(
        select_tests, "get_changed_files", lambda: ["src/waldur_openstack/backend.py"]
    )
    monkeypatch.setattr(sys, "argv", ["select_tests.py", "--e2e"])
    select_tests.main()
    assert capsys.readouterr().out.strip() == "openstack"


# ---------------------------------------------------------------------------
# features.py: new flags that start off neither fan out nor run E2E
# ---------------------------------------------------------------------------

from select_tests import FEATURES_FILE, features_change_is_inert  # noqa: E402

BASE_FEATURES = textwrap.dedent("""\
    class Feature:
        pass


    class UserSection(FeatureSection):
        class Meta:
            key = "user"
            description = "User workspace"

        show_x = Feature("Show x.")
        show_y = Feature("Show y.", default=True)


    def is_enabled(key):
        return False
    """)

NEW_FLAG = '    show_z = Feature("Show z.")\n'


def _with_new_flag(flag=NEW_FLAG):
    marker = '    show_y = Feature("Show y.", default=True)\n'
    return BASE_FEATURES.replace(marker, marker + flag)


@pytest.mark.parametrize(
    "head",
    [
        _with_new_flag(),
        _with_new_flag('    show_z = Feature("Show z.", default=False)\n'),
        _with_new_flag('    show_z = Feature("Show z.", False)\n'),
        BASE_FEATURES.replace('"Show x."', '"Show x on the dashboard."'),
        BASE_FEATURES,
    ],
)
def test_features_new_flags_off_by_default_are_inert(head):
    assert features_change_is_inert(BASE_FEATURES, head) is True


@pytest.mark.parametrize(
    "head",
    [
        # a new flag that starts on changes every deployment
        _with_new_flag('    show_z = Feature("Show z.", default=True)\n'),
        _with_new_flag('    show_z = Feature("Show z.", default=ON)\n'),
        # an existing flag's default flips
        BASE_FEATURES.replace(", default=True)", ")"),
        BASE_FEATURES.replace('"Show x.")', '"Show x.", default=True)'),
        # a flag is removed or renamed
        BASE_FEATURES.replace('    show_x = Feature("Show x.")\n', ""),
        BASE_FEATURES.replace("show_x =", "show_w ="),
        # the section's key, or any other code, changes
        BASE_FEATURES.replace('key = "user"', 'key = "users"'),
        BASE_FEATURES.replace("return False", "return True"),
        "class Broken(:\n",
        None,
    ],
)
def test_features_other_changes_are_not_inert(head):
    assert features_change_is_inert(BASE_FEATURES, head) is False


@pytest.fixture
def features_diff(monkeypatch):
    import select_tests

    def use(head):
        monkeypatch.setattr(
            select_tests,
            "_git_show",
            lambda sha, path: BASE_FEATURES if sha == "BASE" else head,
        )

    return use


def test_new_flag_selects_only_the_registry_app(features_diff):
    features_diff(_with_new_flag())
    paths = select_paths([FEATURES_FILE], GRAPH, ("BASE", "HEAD"))
    assert _apps(paths) == {"waldur_core.core"}
    assert select_e2e_suites([FEATURES_FILE], ("BASE", "HEAD")) == "none"


def test_new_flag_alongside_a_plugin_change_runs_that_plugin(features_diff):
    features_diff(_with_new_flag())
    changed = [FEATURES_FILE, "src/waldur_mastermind/proposal/views.py"]
    assert select_e2e_suites(changed, ("BASE", "HEAD")) == "calls"


def test_flag_default_change_still_fans_out_and_runs_every_suite(features_diff):
    features_diff(BASE_FEATURES.replace(", default=True)", ")"))
    paths = select_paths([FEATURES_FILE], GRAPH, ("BASE", "HEAD"))
    assert _apps(paths) == {
        "waldur_core.core",
        "waldur_core.structure",
        "waldur_mastermind.marketplace",
    }
    assert select_e2e_suites([FEATURES_FILE], ("BASE", "HEAD")) == "all"


def test_features_change_without_endpoints_is_treated_as_shared():
    assert select_e2e_suites([FEATURES_FILE]) == "all"
    assert "src/waldur_core/structure" in select_paths([FEATURES_FILE], GRAPH, None)


def _reachable_from(monkeypatch, tmp_path, source):
    import select_tests

    (tmp_path / "module.py").write_text(source)
    monkeypatch.setattr(select_tests, "SRC_ROOT", tmp_path)
    select_tests.e2e_reachable_commands.cache_clear()
    try:
        return select_tests.e2e_reachable_commands()
    finally:
        select_tests.e2e_reachable_commands.cache_clear()


@pytest.mark.parametrize(
    "source,command",
    [
        ("from django.core.management import call_command\ncall_command('a')", "a"),
        ("from django.core import management\nmanagement.call_command('b')", "b"),
        (
            "from django.core.management import call_command as run\nrun('c')",
            "c",
        ),
        ("from .commands.d import Command", "d"),
        ("from .commands import e", "e"),
        ("import app.management.commands.f", "f"),
        (
            "import importlib\nimportlib.import_module('app.management.commands.g')",
            "g",
        ),
    ],
)
def test_reachable_commands_are_found_however_they_are_referenced(
    monkeypatch, tmp_path, source, command
):
    assert command in _reachable_from(monkeypatch, tmp_path, source)


@pytest.mark.parametrize(
    "source",
    [
        "from django.core.management import call_command\ncall_command(name)",
        "from django.core.management import call_command as run\nrun(name)",
        "call_command(  # unparsable\n",
    ],
)
def test_no_command_is_reachable_by_name_when_one_cannot_be_read(
    monkeypatch, tmp_path, source
):
    assert _reachable_from(monkeypatch, tmp_path, source) is None


def test_a_rename_is_diffed_under_both_paths(monkeypatch):
    """A renamed preset must still show its old, loaded path."""
    import select_tests

    calls = []

    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    monkeypatch.setattr(
        select_tests, "get_diff_endpoints", lambda: ("a" * 40, "b" * 40)
    )
    monkeypatch.setattr(select_tests.subprocess, "run", run)
    select_tests.get_changed_files()
    assert "--no-renames" in calls[0]


# ---------------------------------------------------------------------------
# Server settings that do not need a full run (#1778)
# ---------------------------------------------------------------------------

CONSTANCE_BASE = textwrap.dedent("""\
    USER_ATTRIBUTE_CHOICES = [
        ("email", "Email"),
    ]

    CONSTANCE_CONFIG = {
        "ORCID_REDIRECT_URI": (
            "",
            "ORCID OAuth2 Redirect URI. Typically {HOMEPORT_URL}/orcid-callback/",
        ),
        "OFFERING_USER_STUCK_AFTER_HOURS": (24, "Hours.", int),
    }

    CONSTANCE_CONFIG_FIELDSETS = {"ORCID": ("ORCID_REDIRECT_URI",)}
    """)


@pytest.mark.parametrize(
    "old,new",
    [
        # !7750: a help text reworded.
        (
            '"ORCID OAuth2 Redirect URI. Typically {HOMEPORT_URL}/orcid-callback/",',
            '"ORCID OAuth2 Redirect URI. Must be {HOMEPORT_URL}/orcid-callback/.",',
        ),
        # !7514: a key added, and placed in a fieldset.
        (
            '"OFFERING_USER_STUCK_AFTER_HOURS": (24, "Hours.", int),',
            '"OFFERING_USER_STUCK_AFTER_HOURS": (24, "Hours.", int),\n'
            '    "RESOURCE_ENDING_EMAIL_REMINDERS": ([7, 1], "Days."),',
        ),
        (
            '{"ORCID": ("ORCID_REDIRECT_URI",)}',
            '{"ORCID": ("ORCID_REDIRECT_URI",), "Other": ()}',
        ),
    ],
)
def test_constance_additions_and_help_texts_are_inert(old, new):
    from select_tests import constance_change_is_inert

    assert old in CONSTANCE_BASE
    head = CONSTANCE_BASE.replace(old, new)
    assert constance_change_is_inert(CONSTANCE_BASE, head) is True


@pytest.mark.parametrize(
    "old,new",
    [
        # A default changes.
        ("(24, ", "(48, "),
        # A type changes.
        ('"Hours.", int)', '"Hours.", float)'),
        # A key is removed.
        ('"OFFERING_USER_STUCK_AFTER_HOURS": (24, "Hours.", int),', ""),
        # !7726: an existing choice list gains an entry.
        ('("email", "Email"),', '("email", "Email"),\n    ("contact", "Contact"),'),
        # Other code.
        ("USER_ATTRIBUTE_CHOICES = [", "import os\nUSER_ATTRIBUTE_CHOICES = ["),
        # !7264: a new top-level name. base_settings star-imports the module,
        # so it is a new Django setting, or could shadow one.
        (
            "USER_ATTRIBUTE_CHOICES = [",
            'DAY_CHOICES = [("monday", "Monday")]\nUSER_ATTRIBUTE_CHOICES = [',
        ),
        ("USER_ATTRIBUTE_CHOICES = [", "helper = 1\nUSER_ATTRIBUTE_CHOICES = ["),
    ],
)
def test_other_constance_changes_are_not_inert(old, new):
    from select_tests import constance_change_is_inert

    assert old in CONSTANCE_BASE
    head = CONSTANCE_BASE.replace(old, new)
    assert constance_change_is_inert(CONSTANCE_BASE, head) is False


def test_missing_or_unparsable_constance_is_not_inert():
    from select_tests import constance_change_is_inert

    assert constance_change_is_inert(None, CONSTANCE_BASE) is False
    assert constance_change_is_inert(CONSTANCE_BASE, "CONSTANCE_CONFIG = {") is False


SETTINGS_GRAPH = dict(
    GRAPH,
    **{
        "waldur_core.configuration": {"waldur_core.core"},
        "waldur_core.logging": {"waldur_core.core"},
    },
)


@pytest.fixture
def settings_scans(monkeypatch):
    import select_tests

    monkeypatch.setattr(
        select_tests,
        "schema_tests",
        lambda: ("src/waldur_mastermind/proposal/tests/test_workflow_versions.py",),
    )
    monkeypatch.setattr(
        select_tests,
        "constance_enumerators",
        lambda: ("src/waldur_core/logging/sentry.py",),
    )
    state = {"inert": True, "openapi_inert": True}
    monkeypatch.setattr(
        select_tests, "constance_diff_is_inert", lambda endpoints: state["inert"]
    )
    monkeypatch.setattr(
        select_tests, "openapi_diff_is_inert", lambda e: state["openapi_inert"]
    )
    return state


def test_openapi_settings_run_the_schema_tests(settings_scans):
    paths = select_paths(
        ["src/waldur_core/server/openapi_settings.py"], SETTINGS_GRAPH, ("B", "H")
    )
    assert paths == ["src/waldur_mastermind/proposal/tests/test_workflow_versions.py"]


def test_openapi_settings_alongside_an_app_change(settings_scans):
    paths = select_paths(
        [
            "src/waldur_core/server/openapi_settings.py",
            "src/waldur_mastermind/chat/enums.py",
        ],
        SETTINGS_GRAPH,
        ("B", "H"),
    )
    schema_test = "src/waldur_mastermind/proposal/tests/test_workflow_versions.py"
    assert schema_test in paths
    assert _apps(p for p in paths if p != schema_test) == {"waldur_mastermind.chat"}


def test_inert_constance_change_runs_its_enumerators(settings_scans):
    paths = select_paths(
        ["src/waldur_core/server/constance_settings.py"], SETTINGS_GRAPH, ("B", "H")
    )
    assert paths != ["src"]
    # No fan-out: waldur_core.core is not a reader here, and the readers'
    # dependents are not selected.
    assert _apps(paths) == {"waldur_core.configuration", "waldur_core.logging"}


def test_settings_group_change_runs_the_enumerators_too(settings_scans):
    paths = select_paths(
        ["src/waldur_mastermind/chat/settings_groups.py"], SETTINGS_GRAPH, None
    )
    assert _apps(paths) >= {
        "waldur_core.configuration",
        "waldur_core.logging",
        "waldur_mastermind.chat",
    }


def test_other_constance_change_is_a_full_run(settings_scans):
    settings_scans["inert"] = False
    paths = select_paths(
        ["src/waldur_core/server/constance_settings.py"], SETTINGS_GRAPH, ("B", "H")
    )
    assert paths == ["src"]


def test_constance_change_without_endpoints_is_a_full_run():
    paths = select_paths(
        ["src/waldur_core/server/constance_settings.py"], SETTINGS_GRAPH, None
    )
    assert paths == ["src"]


def test_other_server_files_are_still_full_runs(settings_scans):
    for path in (
        "src/waldur_core/server/base_settings.py",
        "src/waldur_core/server/urls.py",
        "src/waldur_core/server/celery_settings.py",
    ):
        assert select_paths([path], SETTINGS_GRAPH, ("B", "H")) == ["src"]


def test_schema_and_constance_scans_find_the_known_files():
    import select_tests

    assert "src/waldur_core/core/tests/test_schema_hooks.py" in (
        select_tests.schema_tests()
    )
    enumerators = select_tests.constance_enumerators()
    assert "src/waldur_core/logging/sentry.py" in enumerators
    assert "src/waldur_core/configuration/registry.py" in enumerators
    # One literal key: an inert change cannot alter what it reads.
    assert "src/waldur_mastermind/marketplace/plugins.py" not in enumerators


@pytest.mark.parametrize(
    "line,counts",
    [
        ('settings.CONSTANCE_CONFIG["MATRIX_CHAT_MAIL_MORNING_HOUR"][0]', False),
        ("settings.CONSTANCE_CONFIG.get('DISABLED_OFFERING_TYPES', ([],))", False),
        ('settings.CONSTANCE_CONFIG_CHOICES["MATRIX_EXTERNAL_LOGIN_METHOD"]', False),
        ("for key in settings.CONSTANCE_CONFIG:", True),
        ("django_settings.CONSTANCE_CONFIG[key][0]", True),
        ("from waldur_core.server.constance_settings import CONSTANCE_CONFIG", True),
    ],
)
def test_constance_enumeration_pattern(line, counts):
    from select_tests import CONSTANCE_ENUMERATION

    assert bool(CONSTANCE_ENUMERATION.search(line)) is counts


# ---------------------------------------------------------------------------
# Management commands fan out to their callers only (#1778)
# ---------------------------------------------------------------------------


@pytest.fixture
def commands(monkeypatch):
    import select_tests

    references = {
        "sync_offerings": {
            "src/waldur_mastermind/marketplace/tasks.py",
            "src/waldur_mastermind/chat/tests/test_sync.py",
        },
    }
    monkeypatch.setattr(select_tests, "command_references", lambda: references)
    return references


def test_uncalled_command_selects_only_its_app(commands):
    """!7756: print_mixins is called by nothing; it selected all 61 apps."""
    paths = select_paths(
        [
            "src/waldur_core/core/management/commands/print_mixins.py",
            "src/waldur_core/core/tests/test_print_mixins.py",
            "docs/mixins.md",
        ],
        GRAPH,
        None,
    )
    assert _apps(paths) == {"waldur_core.core"}


def test_command_selects_its_callers_not_its_dependents(commands):
    paths = select_paths(
        ["src/waldur_core/structure/management/commands/sync_offerings.py"],
        GRAPH,
        None,
    )
    # chat calls it from a test: selected although it does not depend on
    # structure. marketplace calls it from a task, so the change reaches
    # marketplace's dependents too, as a change to that task would.
    assert _apps(paths) == {
        "waldur_core.structure",
        "waldur_mastermind.marketplace",
        "waldur_mastermind.proposal",
        "waldur_mastermind.chat",
    }


def test_command_called_only_from_tests_does_not_fan_out(monkeypatch):
    import select_tests

    monkeypatch.setattr(
        select_tests,
        "command_references",
        lambda: {"sync": {"src/waldur_mastermind/marketplace/tests/test_s.py"}},
    )
    paths = select_paths(
        ["src/waldur_core/core/management/commands/sync.py"], GRAPH, None
    )
    assert _apps(paths) == {"waldur_core.core", "waldur_mastermind.marketplace"}


def test_command_fans_out_when_commands_are_called_by_expression(monkeypatch):
    import select_tests

    monkeypatch.setattr(select_tests, "command_references", lambda: None)
    paths = select_paths(
        ["src/waldur_core/structure/management/commands/sync_offerings.py"],
        GRAPH,
        None,
    )
    assert _apps(paths) == {"waldur_core.structure", "waldur_mastermind.marketplace"}


@pytest.mark.parametrize(
    "path",
    [
        "src/waldur_core/structure/management/commands/__init__.py",
        "src/waldur_core/structure/management/utils.py",
    ],
)
def test_shared_management_code_still_fans_out(commands, path):
    paths = select_paths([path], GRAPH, None)
    assert _apps(paths) == {"waldur_core.structure", "waldur_mastermind.marketplace"}


def test_print_mixins_selects_only_core_on_the_real_tree():
    """The !7756 diff, against the real graph and the real command scan."""
    import select_tests

    graph = select_tests.build_dependency_map()
    paths = select_paths(
        [
            "src/waldur_core/core/management/commands/print_mixins.py",
            "src/waldur_core/core/tests/test_print_mixins.py",
            "docs/mixins.md",
        ],
        graph,
        None,
    )
    assert [p for p in paths if p not in CODEBASE_WIDE_TESTS] == [
        "src/waldur_core/core"
    ]


def test_command_references_include_tests_and_skip_test_helpers(monkeypatch, tmp_path):
    import select_tests

    tests = tmp_path / "app" / "tests"
    tests.mkdir(parents=True)
    (tests / "test_a.py").write_text(
        "from django.core.management import call_command\n"
        "class T:\n"
        "    def call_command(self, **kw):\n"
        "        return call_command('a', **kw)\n"
        "    def test(self):\n"
        "        self.call_command(days=7)\n"
    )
    monkeypatch.setattr(select_tests, "SRC_ROOT", tmp_path)
    select_tests.command_references.cache_clear()
    try:
        assert select_tests.command_references() == {"a": {"src/app/tests/test_a.py"}}
    finally:
        select_tests.command_references.cache_clear()


def test_openapi_settings_beyond_the_schema_are_a_full_run(settings_scans):
    settings_scans["openapi_inert"] = False
    paths = select_paths(
        ["src/waldur_core/server/openapi_settings.py"], SETTINGS_GRAPH, ("B", "H")
    )
    assert paths == ["src"]


def test_openapi_settings_without_endpoints_are_a_full_run():
    paths = select_paths(
        ["src/waldur_core/server/openapi_settings.py"], SETTINGS_GRAPH, None
    )
    assert paths == ["src"]


OPENAPI_BASE = textwrap.dedent("""\
    from waldur_mastermind.proposal.enums import CallStates

    SPECTACULAR_SETTINGS = {
        "ENUM_NAME_OVERRIDES": {"CallStateEnum": CallStates.CHOICES},
    }
    """)


@pytest.mark.parametrize(
    "old,new",
    [
        # !7719: an enum imported and named in ENUM_NAME_OVERRIDES.
        (
            "import CallStates\n",
            "import CallStates, PickApprovalStates\n",
        ),
        ('"CallStateEnum": CallStates.CHOICES', '"CallStateEnum": CallStates.choices'),
        # !7570: an enum moved to another module.
        ("waldur_mastermind.proposal.enums", "waldur_mastermind.proposal.states"),
    ],
)
def test_openapi_schema_only_changes_are_inert(old, new):
    from select_tests import openapi_change_is_inert

    head = OPENAPI_BASE.replace(old, new)
    assert head != OPENAPI_BASE
    assert openapi_change_is_inert(OPENAPI_BASE, head, {"os", "Path"}) is True


@pytest.mark.parametrize(
    "new",
    [
        # A new upper-case name is a new Django setting.
        "\nREST_FRAMEWORK = {}\n",
        # A new name that base_settings binds would shadow it.
        "\nfrom pathlib import Path\n",
        # Any other new top-level name or code.
        "\nhelper = 1\n",
        "\ndef hook(result, **kwargs):\n    return result\n",
        "\nfrom waldur_core.permissions.enums import TYPE_MAP\n",
    ],
)
def test_openapi_changes_beyond_the_schema_are_not_inert(new):
    from select_tests import openapi_change_is_inert

    assert (
        openapi_change_is_inert(OPENAPI_BASE, OPENAPI_BASE + new, {"os", "Path"})
        is False
    )


def test_registry_users_count_as_constance_enumerators():
    """An added MATRIX_* key must run the test that checks every MATRIX_*
    setting is seedable or set by init_matrix_settings: it reads them
    through the configuration registry, not CONSTANCE_CONFIG."""
    import select_tests

    enumerators = select_tests.constance_enumerators()
    for path in (
        "src/waldur_mastermind/matrix_chat/tests/test_init_matrix_settings.py",
        "src/waldur_mastermind/marketplace_support/management/commands/dump_settings.py",
        "src/waldur_mastermind/demo_presets/settings_reset.py",
        "src/waldur_mastermind/demo_presets/media.py",
        "src/waldur_mastermind/chat/deployment_profile.py",
    ):
        assert path in enumerators, path


def test_inert_constance_change_runs_matrix_chat_on_the_real_tree(monkeypatch):
    import select_tests

    monkeypatch.setattr(select_tests, "constance_diff_is_inert", lambda e: True)
    graph = select_tests.build_dependency_map()
    paths = select_paths(
        ["src/waldur_core/server/constance_settings.py"], graph, ("B", "H")
    )
    assert "src/waldur_mastermind/matrix_chat" in paths


@pytest.mark.parametrize(
    "line,counts",
    [
        ("from waldur_core.configuration import registry", True),
        ("from waldur_core.configuration import config, registry", True),
        ("from waldur_core.configuration.registry import definitions", True),
        ("from waldur_core.configuration import config", False),
        ("names = dir(config)", True),
    ],
)
def test_constance_enumeration_pattern_covers_the_registry(line, counts):
    from select_tests import CONSTANCE_ENUMERATION

    assert bool(CONSTANCE_ENUMERATION.search(line)) is counts


# ---------------------------------------------------------------------------
# Anchors and !reference used by the unit-suite pipeline (#1778 review)
# ---------------------------------------------------------------------------

ANCHOR_YAML = textwrap.dedent("""\
    .runner_env: &runner_env
      PYTEST_ADDOPTS: "-q"
    .runner_script:
      script:
        - pytest
    .Unit test runner:
      variables: *runner_env
      stage: test
    Generate test pipeline:
      extends: .Unit test runner
      script:
        - !reference [.runner_script, script]
    Run type checkings:
      stage: test
      script:
        - ty check
    """)


def test_full_run_when_an_anchor_the_runner_uses_changes(fake_diff_inputs):
    """The edit sits under `.runner_env`, yet it changes `.Unit test runner`."""
    fake_diff_inputs["base"] = ANCHOR_YAML
    fake_diff_inputs["head"] = ANCHOR_YAML.replace('"-q"', '"-q -p no:cov"')
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -2,1 +2,1 @@
        -  PYTEST_ADDOPTS: "-q"
        +  PYTEST_ADDOPTS: "-q -p no:cov"
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is True


def test_full_run_when_a_referenced_section_changes(fake_diff_inputs):
    """`!reference` is not resolved by PyYAML; its target is a suite key."""
    fake_diff_inputs["base"] = ANCHOR_YAML
    fake_diff_inputs["head"] = ANCHOR_YAML.replace("- pytest", "- pytest -x")
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -5,1 +5,1 @@
        -    - pytest
        +    - pytest -x
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is True


def test_no_full_run_beside_anchors_the_suite_does_not_use(fake_diff_inputs):
    fake_diff_inputs["base"] = ANCHOR_YAML
    fake_diff_inputs["head"] = ANCHOR_YAML.replace("- ty check", "- ty check src/")
    fake_diff_inputs["diff"] = textwrap.dedent("""\
        @@ -16,1 +16,1 @@
        -    - ty check
        +    - ty check src/
        """)
    from select_tests import ci_diff_affects_tests

    assert ci_diff_affects_tests("BASE", "HEAD") is False
