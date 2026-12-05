#!/usr/bin/env python3
"""Check the API calls the markdown guides show against the OpenAPI schema (#1501).

    uv run waldur spectacular --file schema.yaml
    uv run python scripts/check_docs_api.py schema.yaml            # report
    uv run python scripts/check_docs_api.py schema.yaml --check    # CI
    uv run python scripts/check_docs_api.py schema.yaml --write    # record fixes

Every ``/api/...`` reference in a markdown file (a curl URL, a ``GET /api/...``
line, a path in inline code or a table) is checked for three things:

- **unknown path**: no schema path has the same literal segments. A schema
  ``{param}`` segment matches anything, so the guide may write ``<uuid>``,
  ``{uuid}``, ``$OFFERING_UUID`` or an example UUID there;
- **method not accepted**: the path exists but not with the method the guide
  uses. The method comes from ``curl -X``, from ``curl -d``/``--data``/``-F``
  (POST), from a plain ``curl`` (GET), from ``requests.post(...)`` and the like,
  or from a ``GET``/``POST``/... written right before the path;
- **unknown query parameter**: ``?name=`` that no matching operation declares.

Mermaid diagrams are skipped. A section that documents another system's API
can be fenced off with ``<!-- check_docs_api: off -->`` and
``<!-- check_docs_api: on -->``, each on a line of its own outside a code
block; an off marker never followed by an on marker is itself a problem.

The problems found today are recorded in ``docs/architecture/docs-api-baseline.json``.
``--check`` fails on a problem that is not in the baseline, and on a baselined
problem that no longer occurs, so that fixing a guide also shrinks the
baseline: rerun with ``--write`` to record it. ``--write`` only removes
entries; a new problem is recorded only with ``--write --accept-new``, so that
growing the baseline is a deliberate step a reviewer sees. The baseline holds
no line numbers, so editing a guide around a known problem does not trip the
check.
"""

from __future__ import annotations

import argparse
import collections
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl

import yaml

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DOCS = ["docs"]
DEFAULT_BASELINE = ROOT / "docs" / "architecture" / "docs-api-baseline.json"

HTTP_METHODS = ("get", "post", "put", "patch", "delete", "head", "options")

# An /api/ path, optionally after a scheme and host, optionally with a query.
# The lookbehind keeps /api/ inside another path (/static/api/, /v1/api/) out.
PATH_RE = re.compile(
    r"(?<![\w/.-])(?:https?://(?P<host>[^/\s\"'`<>]+))?"
    r"(?P<path>/api/[A-Za-z0-9_\-./{}<>$:%]*)(?P<query>\?[^\s\"'`)\]|]*)?"
)
CURL_METHOD_RE = re.compile(r"(?:-X|--request)\s*['\"]?([A-Za-z]+)")
CURL_DATA_RE = re.compile(
    r"(?:^|\s)(?:-d|--data(?:-raw|-binary|-urlencode)?|-F|--form|--json)\b"
)
CLIENT_METHOD_RE = re.compile(
    r"\b(?:requests|client|session|http|httpx)\.(get|post|put|patch|delete)\("
)
# A method written right before the path: "GET /api/x/", "| `POST` | `/api/x/` |".
LEADING_METHOD_RE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)[\s`|*]*$")
PLACEHOLDER_RE = re.compile(r"\{[^}]*\}|<[^>]*>|\$\{?[A-Za-z_][A-Za-z0-9_]*\}?")
IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
FENCE_RE = re.compile(r"^\s*(```+|~~~+)\s*([\w-]*)")
OFF_MARK = "<!-- check_docs_api: off -->"
ON_MARK = "<!-- check_docs_api: on -->"
UNCLOSED_OFF = f"{OFF_MARK} is never followed by {ON_MARK}"

# Served, but kept out of the schema on purpose: the Matrix call token API,
# which Matrix clients call by LiveKit's protocol rather than Waldur's. Matched
# by whole segments, so that a sibling route is still checked. Keep this list
# to routes Django resolves: anything else is a broken reference.
NOT_IN_SCHEMA = ("/api/matrix/livekit",)
# Waldur's API has no version prefix: /api/v1, /api/v2 belong to other systems
# (Zammad, slurm-monitor, Kubernetes) that a guide configures.
VERSIONED_RE = re.compile(r"/api/v\d+(/|$)")
# Other services the guides show next to Waldur: RabbitMQ management, Matrix
# homeservers (Synapse, Tuwunel, Conduit).
FOREIGN_PORTS = {"15672", "8008", "8448", "6167"}
# Hosts a guide uses for Waldur itself: a placeholder, localhost or an address,
# a reserved example domain, a container name, or a name with "waldur" in it.
# Any other public domain is somebody else's service.
WALDUR_HOST_RE = re.compile(
    r"""^(?:
        .*[${}<>].*|\.\.\.|                  # ${WALDUR_DOMAIN}, <host>, ...
        localhost|[\d.]+|\[[\d:a-f]*\]|     # localhost, 127.0.0.1, [::1]
        [\w-]+|                              # docker, waldur-mastermind-api
        (?:[\w-]+\.)*example(?:\.[a-z]+)?|   # waldur.example.com, api.example
        .*waldur.*                            # waldur.com, your-waldur-instance
    )(?::\d+)?$""",
    re.VERBOSE | re.IGNORECASE,
)
# Pagination and rendering parameters every list accepts, which the schema
# declares only where drf-spectacular sees a paginator.
ALWAYS_ALLOWED_QUERY = {"page", "page_size", "format"}


@dataclass(frozen=True)
class Operation:
    template: str
    segments: tuple[str, ...]
    methods: dict[str, frozenset[str]]  # method -> declared query parameters


def is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


class Schema:
    def __init__(self, operations: list[Operation]):
        self.by_length: dict[int, list[Operation]] = collections.defaultdict(list)
        for op in operations:
            self.by_length[len(op.segments)].append(op)

    @classmethod
    def from_dict(cls, schema: dict) -> Schema:
        components = (schema.get("components") or {}).get("parameters") or {}

        def resolve(param: dict) -> dict:
            ref = param.get("$ref", "")
            return components.get(ref.rsplit("/", 1)[-1], {}) if ref else param

        operations = []
        for template, item in (schema.get("paths") or {}).items():
            shared = [resolve(p) for p in item.get("parameters") or []]
            methods = {}
            for method in HTTP_METHODS:
                op = item.get(method)
                if op is None:
                    continue
                params = shared + [resolve(p) for p in op.get("parameters") or []]
                methods[method] = frozenset(
                    p["name"] for p in params if p.get("in") == "query"
                )
            segments = tuple(template.strip("/").split("/"))
            operations.append(Operation(template, segments, methods))
        return cls(operations)

    @classmethod
    def load(cls, path: Path) -> Schema:
        return cls.from_dict(yaml.safe_load(path.read_text()))

    def match(self, path: str) -> list[Operation]:
        """The operations the router would resolve a doc path to.

        The router tries /offerings/stats/ before /offerings/{uuid}/, so a
        literal segment in the guide means the literal route, and a placeholder
        means the parameter: of the templates that match, only the closest are
        kept. A placeholder still fits a literal route when no parameter route
        does, as in ``/api/openstack-{type}/``.
        """
        segments = path.strip("/").split("/")
        found = [
            op
            for op in self.by_length.get(len(segments), ())
            if all(segment_matches(d, t) for d, t in zip(segments, op.segments))
        ]
        if not found:
            return []
        scores = [sum(map(closeness, segments, op.segments)) for op in found]
        best = max(scores)
        return [op for op, score in zip(found, scores) if score == best]

    def is_prefix(self, path: str) -> bool:
        """Whether ``path`` begins some longer schema path."""
        segments = path.strip("/").split("/")
        return any(
            len(op.segments) > len(segments)
            and all(segment_matches(d, t) for d, t in zip(segments, op.segments))
            for ops in self.by_length.values()
            for op in ops
        )


def is_placeholder(segment: str) -> bool:
    return PLACEHOLDER_RE.fullmatch(segment) is not None


def closeness(doc: str, template: str) -> int:
    """2 when the doc segment is what the route has there, 1 when it only fits."""
    if doc == template or (is_param(template) and is_placeholder(doc)):
        return 2
    return 1


def segment_matches(doc: str, template: str) -> bool:
    if is_param(template) or doc == template:
        return True
    if not PLACEHOLDER_RE.search(doc):
        return False
    # A placeholder inside a literal segment: openstack-{type} matches
    # openstack-tenants.
    pattern = "".join(
        ".+" if PLACEHOLDER_RE.fullmatch(part) else re.escape(part)
        for part in re.split(f"({PLACEHOLDER_RE.pattern})", doc)
        if part
    )
    return re.fullmatch(pattern, template) is not None


@dataclass(frozen=True)
class Reference:
    line: int
    path: str
    query: str = ""
    method: str | None = None
    host: str | None = None

    @property
    def foreign(self) -> bool:
        """Whether the reference is to another system's API, not Waldur's."""
        if VERSIONED_RE.match(self.path):
            return True
        if self.host is None:
            return False
        port = self.host.rpartition(":")[2] if ":" in self.host else ""
        return port in FOREIGN_PORTS or not WALDUR_HOST_RE.match(self.host)


@dataclass
class Markers:
    """Where a file turned the check off and never turned it back on."""

    unclosed_off: int | None = None


def logical_lines(text: str, markers: Markers | None = None):
    """(line number, text) of every line outside Mermaid diagrams and off sections.

    Inside a code fence, a command continued with a trailing backslash is
    joined into one line, numbered where it starts, so that ``curl -X POST \\``
    applies to the URL on the next line.

    An off or on marker counts only on a line of its own outside a code fence,
    so a guide can quote the markers without turning the check off. An off
    section still open at the end of the file is recorded in ``markers``.
    """
    fence: str | None = None
    fence_lang = ""
    off_from: int | None = None
    pending: tuple[int, str] | None = None
    for number, line in enumerate(text.splitlines(), 1):
        if fence is None and line.strip() == OFF_MARK:
            off_from = off_from or number
            continue
        if fence is None and line.strip() == ON_MARK:
            off_from = None
            continue
        off = off_from is not None
        opening = FENCE_RE.match(line)
        if opening and (fence is None or opening.group(1).startswith(fence)):
            if fence is None:
                fence, fence_lang = opening.group(1)[:3], opening.group(2).lower()
            else:
                fence, fence_lang = None, ""
            if pending:
                yield pending
                pending = None
            continue
        if off or fence_lang == "mermaid":
            continue
        if fence is not None:
            if pending:
                pending = (pending[0], pending[1] + " " + line.strip())
            else:
                pending = (number, line)
            if pending[1].rstrip().endswith("\\"):
                pending = (pending[0], pending[1].rstrip()[:-1])
                continue
            yield pending
            pending = None
            continue
        yield number, line
    if pending:
        yield pending
    if markers is not None:
        markers.unclosed_off = off_from


def references(text: str, markers: Markers | None = None):
    """Every /api/ reference in a markdown text, with the method it is called with."""
    for number, line in logical_lines(text, markers):
        curl = re.search(r"\bcurl\b", line) is not None
        client = CLIENT_METHOD_RE.search(line)
        line_method = None
        if curl:
            explicit = CURL_METHOD_RE.search(line)
            if explicit:
                line_method = explicit.group(1).lower()
            elif CURL_DATA_RE.search(line):
                line_method = "post"
            else:
                line_method = "get"
        elif client:
            line_method = client.group(1)
        for m in PATH_RE.finditer(line):
            path = m.group("path").rstrip(".,:;")
            if path.endswith(">") and path.count("<") < path.count(">"):
                path = path[:-1]  # the end of an autolink: <https://host/api/x/>
            leading = LEADING_METHOD_RE.search(line[: m.start(0)])
            method = leading.group(1).lower() if leading else line_method
            yield Reference(
                number, path, m.group("query") or "", method, m.group("host")
            )


def not_in_schema(path: str) -> bool:
    return any(
        path == route or path.startswith(route.rstrip("/") + "/")
        for route in NOT_IN_SCHEMA
    )


def problems_of(ref: Reference, schema: Schema) -> list[tuple[str, str]]:
    """(problem, detail) pairs: the problem is what the baseline records."""
    path = ref.path
    if path in ("/api", "/api/") or ref.foreign or not_in_schema(path):
        return []
    if "..." in path or "*" in path:
        return []  # an elided or wildcard path, named as a family
    matches = schema.match(path)
    if not matches:
        if ref.method is None and not ref.query and schema.is_prefix(path):
            return []  # a prefix named in prose: "the endpoints under /api/x/"
        return [(f"unknown path {path}", "")]
    if ref.method:
        accepting = [op for op in matches if ref.method in op.methods]
        if not accepting:
            have = sorted({m.upper() for op in matches for m in op.methods})
            return [
                (
                    f"{ref.method.upper()} not accepted by {path}",
                    f"has {', '.join(have)}",
                )
            ]
        matches = accepting
    if not ref.query:
        return []
    names = {
        name
        for name, _ in parse_qsl(ref.query.lstrip("?"), keep_blank_values=True)
        if IDENTIFIER_RE.fullmatch(name)
    }
    declared = set(ALWAYS_ALLOWED_QUERY)
    for op in matches:
        for method, params in op.methods.items():
            if ref.method in (None, method):
                declared |= params
    if ref.method not in (None, "get"):
        # An action such as POST /api/x/bulk_silence/ may filter the list it
        # acts on, but drf-spectacular declares filters on GET only: take the
        # list's parameters.
        parent = path.rstrip("/").rsplit("/", 1)[0] + "/"
        for op in schema.match(parent):
            declared |= op.methods.get("get", frozenset())
    unknown = sorted(names - declared)
    if unknown:
        return [(f"unknown query parameter {', '.join(unknown)} on {path}", "")]
    return []


@dataclass(frozen=True, order=True)
class Problem:
    file: str
    line: int
    text: str
    detail: str = field(default="", compare=False)

    def __str__(self):
        suffix = f" ({self.detail})" if self.detail else ""
        return f"{self.file}:{self.line}: {self.text}{suffix}"


def scan(docs: list[Path], schema: Schema, root: Path = ROOT) -> list[Problem]:
    found = []
    for directory in docs:
        for md in sorted(directory.rglob("*.md")):
            try:
                rel = md.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:  # docs outside the repository
                rel = md.relative_to(directory.parent).as_posix()
            markers = Markers()
            for ref in references(md.read_text(errors="replace"), markers):
                found.extend(
                    Problem(rel, ref.line, text, detail)
                    for text, detail in problems_of(ref, schema)
                )
            if markers.unclosed_off is not None:
                found.append(Problem(rel, markers.unclosed_off, UNCLOSED_OFF))
    return sorted(found)


def baseline_of(problems: list[Problem]) -> dict[str, list[str]]:
    by_file: dict[str, list[str]] = collections.defaultdict(list)
    for p in problems:
        by_file[p.file].append(p.text)
    return {f: sorted(texts) for f, texts in sorted(by_file.items())}


@dataclass
class Comparison:
    new: list[Problem] = field(default_factory=list)
    fixed: list[tuple[str, str]] = field(default_factory=list)

    @property
    def clean(self) -> bool:
        return not self.new and not self.fixed


def shrunk(problems: list[Problem], comparison: Comparison) -> list[Problem]:
    """The problems without the new ones: what the baseline keeps of itself."""
    kept = list(problems)
    for p in comparison.new:
        kept.remove(p)
    return kept


def compare(problems: list[Problem], baseline: dict[str, list[str]]) -> Comparison:
    """New problems, and baselined ones that no longer occur, counted with multiplicity."""
    allowed = collections.Counter(
        (file, text) for file, texts in baseline.items() for text in texts
    )
    result = Comparison()
    for p in problems:
        key = (p.file, p.text)
        if allowed[key] > 0:
            allowed[key] -= 1
        else:
            result.new.append(p)
    result.fixed = sorted(key for key, count in allowed.items() for _ in range(count))
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("schema", type=Path, help="OpenAPI schema (YAML or JSON)")
    parser.add_argument(
        "--docs",
        type=Path,
        action="append",
        help="directory of markdown files, repeatable (default: docs)",
    )
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--check", action="store_true", help="fail on a change from the baseline"
    )
    mode.add_argument(
        "--write",
        action="store_true",
        help="drop the problems that were fixed from the baseline",
    )
    parser.add_argument(
        "--accept-new",
        action="store_true",
        help="with --write, also record new problems in the baseline",
    )
    args = parser.parse_args(argv)
    if args.accept_new and not args.write:
        parser.error("--accept-new needs --write")

    docs = args.docs or [ROOT / d for d in DEFAULT_DOCS]
    problems = scan(docs, Schema.load(args.schema))
    baseline = json.loads(args.baseline.read_text()) if args.baseline.exists() else {}
    result = compare(problems, baseline)

    if args.write:
        # The baseline only shrinks unless a new problem is accepted on purpose,
        # so that a change which breaks a guide cannot be recorded in passing.
        recorded = problems if args.accept_new else shrunk(problems, result)
        args.baseline.write_text(json.dumps(baseline_of(recorded), indent=2) + "\n")
        print(
            f"Recorded {len(recorded)} problems in {args.baseline}"
            f" ({len(result.fixed)} fixed"
            + (f", {len(result.new)} new accepted)" if args.accept_new else ")")
        )
        if result.new and not args.accept_new:
            print("\nNew problems, not recorded:\n")
            for p in result.new:
                print(f"  {p}")
            print("\nFix them, or record them on purpose with --write --accept-new.")
            return 1
        return 0

    if not args.check:
        for p in problems:
            print(p)
        print(f"\n{len(problems)} problems", file=sys.stderr)
        return 0

    if result.new:
        print("API references in the docs that the schema does not have:\n")
        for p in result.new:
            print(f"  {p}")
        print(
            "\nFix the guide to match the API. If the reference is deliberate (another"
            "\nsystem's API, say), fence the section with"
            f"\n{OFF_MARK} ... {ON_MARK}."
        )
    if result.fixed:
        if result.new:
            print()
        print("Baselined problems that no longer occur:\n")
        for file, text in result.fixed:
            print(f"  {file}: {text}")
        print("\nRecord the improvement: scripts/check_docs_api.py SCHEMA --write")
    if result.clean:
        print(f"{len(problems)} known problems, none new.")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
