"""The guides' API references against a small schema, and the baseline comparison."""

import sys
import textwrap
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import check_docs_api as check  # noqa: E402

SCHEMA = check.Schema.from_dict(
    {
        "paths": {
            "/api/offerings/": {
                "get": {
                    "parameters": [
                        {"name": "state", "in": "query"},
                        {"name": "uuid", "in": "path"},
                    ]
                },
                "post": {},
            },
            "/api/offerings/{uuid}/": {"get": {}, "patch": {}, "delete": {}},
            "/api/offerings/stats/": {"get": {}},
            "/api/offerings/bulk_pause/": {"post": {}},
            "/api/offerings/{uuid}/add_partition/": {"post": {}},
            "/api/openstack-tenants/": {
                "get": {"parameters": [{"$ref": "#/components/parameters/Name"}]}
            },
            "/api/debug/pubsub/overview/": {"get": {}},
            "/api/docs-search/": {
                "get": {"parameters": [{"name": "query", "in": "query"}]}
            },
        },
        "components": {"parameters": {"Name": {"name": "name", "in": "query"}}},
    }
)


def problems(markdown: str) -> list[str]:
    return [
        text
        for ref in check.references(textwrap.dedent(markdown))
        for text, detail in check.problems_of(ref, SCHEMA)
        for text in [f"{text} ({detail})" if detail else text]
    ]


# --- paths -------------------------------------------------------------------


@pytest.mark.parametrize(
    "placeholder",
    ["{uuid}", "<uuid>", "$OFFERING_UUID", "${OFFERING_UUID}", "3f1a7c0e9b2d4e6f"],
)
def test_any_placeholder_fills_a_path_parameter(placeholder):
    assert problems(f"`/api/offerings/{placeholder}/add_partition/`") == []


def test_an_unknown_path_is_reported():
    assert problems("`/api/offering-partitions/`") == [
        "unknown path /api/offering-partitions/"
    ]


def test_a_placeholder_inside_a_segment_matches_a_literal_one():
    assert problems("`/api/openstack-{type}/`") == []
    assert problems("`/api/azure-{type}/`") == ["unknown path /api/azure-{type}/"]


def test_a_prefix_named_in_prose_is_not_a_call():
    assert problems("The endpoints under `/api/debug/pubsub/` show the bus.") == []
    assert problems("curl /api/debug/pubsub/") == ["unknown path /api/debug/pubsub/"]


def test_trailing_punctuation_and_autolinks_are_not_part_of_the_path():
    assert problems("Call /api/offerings/stats/.") == []
    assert (
        problems("Point the webhook at <https://waldur.example.com/api/offerings/>")
        == []
    )


def test_routes_outside_the_schema_and_other_systems_are_skipped():
    assert problems("`/api/matrix/livekit` and `/api/matrix/livekit/get_token`") == []
    assert problems("'api_url': 'https://zammad.example.com/api/v1'") == []
    assert problems("curl http://localhost:15672/api/queues") == []
    assert problems("'USERINFO_URL': 'https://proxy.idp.org/api/userinfo'") == []


def test_a_skipped_route_does_not_hide_its_siblings():
    # /api/docs/ is not routed at all; /api/docs-search/ is, and is checked.
    assert problems("Browse `/api/docs/`") == ["unknown path /api/docs/"]
    assert problems("GET /api/docs-search/?query=x&limit=5") == [
        "unknown query parameter limit on /api/docs-search/"
    ]
    assert problems("`/api/matrix/livekit-admin/`") == [
        "unknown path /api/matrix/livekit-admin/"
    ]


@pytest.mark.parametrize(
    "host",
    [
        "waldur.example.com",
        "localhost:8000",
        "${WALDUR_DOMAIN}",
        "waldur-mastermind-api:8080",
    ],
)
def test_waldur_hosts_are_checked(host):
    assert problems(f"curl https://{host}/api/nothing/") == [
        "unknown path /api/nothing/"
    ]


# --- methods -----------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "curl -X PUT https://waldur.example.com/api/offerings/{uuid}/",
        "curl --request PUT /api/offerings/{uuid}/",
        "PUT /api/offerings/{uuid}/",
        "| `PUT` | `/api/offerings/{uuid}/` | Replace an offering |",
        "requests.put(f'{url}/api/offerings/{uuid}/', json=data)",
    ],
)
def test_a_method_the_path_does_not_accept_is_reported(line):
    assert problems(line) == [
        "PUT not accepted by /api/offerings/{uuid}/ (has DELETE, GET, PATCH)"
    ]


def test_curl_with_data_is_a_post_and_without_is_a_get():
    assert problems("curl -d '{}' /api/offerings/stats/") == [
        "POST not accepted by /api/offerings/stats/ (has GET)"
    ]
    assert problems("curl /api/offerings/bulk_pause/") == [
        "GET not accepted by /api/offerings/bulk_pause/ (has POST)"
    ]


def test_a_continued_curl_command_carries_its_method_to_the_url():
    assert problems(
        """
        ```bash
        curl -X PUT \\
          -H "Authorization: Token $TOKEN" \\
          https://waldur.example.com/api/offerings/{uuid}/
        ```
        """
    ) == ["PUT not accepted by /api/offerings/{uuid}/ (has DELETE, GET, PATCH)"]


def test_a_literal_segment_means_the_literal_route():
    # /api/offerings/{uuid}/ takes DELETE, but the router sends stats/ to the action.
    assert problems("DELETE /api/offerings/stats/") == [
        "DELETE not accepted by /api/offerings/stats/ (has GET)"
    ]
    assert problems("DELETE /api/offerings/{uuid}/") == []
    # Any placeholder means the parameter.
    assert problems("DELETE /api/offerings/<name>/") == []


# --- query parameters --------------------------------------------------------


def test_query_parameters_are_checked_against_the_operation():
    assert problems("GET /api/offerings/?state=active&page_size=50") == []
    assert problems("GET /api/offerings/?state=active&cpu_arch=x86") == [
        "unknown query parameter cpu_arch on /api/offerings/"
    ]


def test_a_referenced_parameter_is_resolved():
    assert problems("GET /api/openstack-tenants/?name=prod") == []


def test_placeholder_query_names_are_not_checked():
    assert problems("GET /api/offerings/?{filter}=x&$NAME=y") == []


def test_a_list_action_takes_the_lists_filters():
    assert problems("POST /api/offerings/bulk_pause/?state=active") == []
    assert problems("POST /api/offerings/bulk_pause/?colour=red") == [
        "unknown query parameter colour on /api/offerings/bulk_pause/"
    ]


# --- what is skipped ---------------------------------------------------------


def test_mermaid_diagrams_are_skipped():
    assert (
        problems(
            """
            ```mermaid
            sequenceDiagram
                RMQ->>Agent: PUT /api/queues/{vhost}/{name}
            ```
            """
        )
        == []
    )


def test_an_off_section_is_skipped_until_it_is_turned_on():
    assert problems(
        """
        <!-- check_docs_api: off -->
        curl https://harbor.example.com/api/projects/
        <!-- check_docs_api: on -->
        curl https://waldur.example.com/api/projects/
        """
    ) == ["unknown path /api/projects/"]


@pytest.mark.parametrize(
    "quoted",
    [
        "Fence the section with `<!-- check_docs_api: off -->`.",
        "```markdown\n<!-- check_docs_api: off -->\n```",
    ],
)
def test_a_quoted_marker_does_not_turn_the_check_off(quoted):
    assert problems(f"{quoted}\n\ncurl /api/nothing/\n") == [
        "unknown path /api/nothing/"
    ]


def test_an_off_section_left_open_is_a_problem(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "guide.md").write_text(
        "intro\n<!-- check_docs_api: off -->\ncurl /api/nothing/\n"
    )
    assert [str(p) for p in check.scan([docs], SCHEMA, root=tmp_path)] == [
        f"docs/guide.md:2: {check.UNCLOSED_OFF}"
    ]


def test_references_carry_their_line_numbers():
    refs = list(
        check.references(
            "intro\n\n```bash\ncurl -X POST \\\n  /api/x/\n```\n`/api/y/`\n"
        )
    )
    assert [(r.line, r.path, r.method) for r in refs] == [
        (4, "/api/x/", "post"),
        (7, "/api/y/", None),
    ]


# --- baseline ----------------------------------------------------------------


def test_compare_finds_new_and_fixed_problems_with_multiplicity():
    found = [
        check.Problem("docs/a.md", 3, "unknown path /api/x/"),
        check.Problem("docs/a.md", 9, "unknown path /api/x/"),
        check.Problem("docs/b.md", 1, "unknown path /api/y/"),
    ]
    baseline = {
        "docs/a.md": ["unknown path /api/x/"],
        "docs/c.md": ["unknown path /api/z/"],
    }

    result = check.compare(found, baseline)

    assert [str(p) for p in result.new] == [
        "docs/a.md:9: unknown path /api/x/",
        "docs/b.md:1: unknown path /api/y/",
    ]
    assert result.fixed == [("docs/c.md", "unknown path /api/z/")]
    assert not result.clean


def test_the_baseline_round_trips_without_line_numbers():
    found = [
        check.Problem("docs/b.md", 7, "unknown path /api/y/"),
        check.Problem("docs/a.md", 3, "unknown path /api/x/"),
    ]
    baseline = check.baseline_of(found)
    assert baseline == {
        "docs/a.md": ["unknown path /api/x/"],
        "docs/b.md": ["unknown path /api/y/"],
    }
    moved = [check.Problem(p.file, p.line + 40, p.text) for p in found]
    assert check.compare(moved, baseline).clean


def test_check_and_write_end_to_end(tmp_path, capsys):
    schema = tmp_path / "schema.yaml"
    schema.write_text("paths:\n  /api/offerings/:\n    get: {}\n")
    docs = tmp_path / "docs"
    docs.mkdir()
    guide = docs / "guide.md"
    guide.write_text("curl /api/offerings/\ncurl /api/nothing/\n")
    baseline = tmp_path / "baseline.json"
    args = [str(schema), "--docs", str(docs), "--baseline", str(baseline)]

    assert check.main([*args, "--check"]) == 1  # no baseline yet: the problem is new
    with pytest.raises(SystemExit):
        check.main([*args, "--accept-new"])  # only with --write
    assert check.main([*args, "--write"]) == 1  # --write alone never adds
    assert check.json.loads(baseline.read_text()) == {}
    assert check.main([*args, "--write", "--accept-new"]) == 0
    assert check.main([*args, "--check"]) == 0

    guide.write_text("curl /api/offerings/\ncurl /api/other/\n")
    assert check.main([*args, "--check"]) == 1  # one fixed, one new
    capsys.readouterr()
    assert check.main([*args, "--write"]) == 1  # records the fix, not the new one
    assert "/api/other/" in capsys.readouterr().out
    assert check.json.loads(baseline.read_text()) == {}

    guide.write_text("curl /api/offerings/\n")
    assert check.main([*args, "--check"]) == 0
