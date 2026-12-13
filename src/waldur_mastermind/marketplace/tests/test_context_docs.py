from __future__ import annotations

import ast
import importlib
import tomllib
from pathlib import Path

from django.test import SimpleTestCase

ROOT = Path(__file__).resolve().parents[4]
MP = "waldur_mastermind.marketplace"
MP_DIR = ROOT / "src" / "waldur_mastermind" / "marketplace"
TACH_TOML = ROOT / "tach.toml"
MODULARIZATION_DOC = ROOT / "docs" / "guides" / "modularization.md"
CODEOWNERS_FILE = ROOT / "CODEOWNERS"

MAX_CONTEXT_DOC_LINES = 150
SHARED_PACKAGES = {"shared", "option_registry"}
EXTRA_CONTEXT_LEADS = {"Pricing": "pricing"}
REQUIRED_SECTIONS = (
    "## Owns",
    "## Ubiquitous language",
    "## Public interface",
    "## Subscribed events",
    "## Core invariants",
)
REQUIRED_GLOSSARY_TERMS = (
    "limit",
    "quota",
    "component",
    "period",
    "term",
    "usage",
    "credit",
    "scope",
    "offering user",
)


def _markdown_table(text: str, first_header: str) -> list[list[str]]:
    rows: list[list[str]] = []
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped.startswith("|"):
            if inside:
                break
            continue
        cells = [cell.strip() for cell in stripped.strip("|").split("|")]
        if not inside:
            if cells and cells[0] == first_header:
                inside = True
            continue
        if all(set(cell) <= set("-: ") for cell in cells):
            continue
        rows.append(cells)
    return rows


def _inline_code_spans(markdown_text: str) -> list[str]:
    spans: list[str] = []
    in_fence = False
    for line in markdown_text.splitlines():
        if line.strip().startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        spans.extend(line.split("`")[1::2])
    return spans


def _parse_context_packages(doc_text: str) -> tuple[dict[str, str], dict[str, str]]:
    """Return (package -> context_name, context_name -> lead_package)."""
    package_to_context: dict[str, str] = {}
    context_leads: dict[str, str] = {}
    for cells in _markdown_table(doc_text, "#"):
        if len(cells) < 3 or not cells[0].isdigit():
            continue
        context_name = cells[1]
        packages = cells[2].split("`")[1::2]
        for pkg in packages:
            package_to_context[pkg] = context_name
        if packages:
            context_leads[context_name] = packages[0]
    for context_name, lead_pkg in EXTRA_CONTEXT_LEADS.items():
        package_to_context[lead_pkg] = context_name
        context_leads[context_name] = lead_pkg
    return package_to_context, context_leads


def _resolve_via_importlib(qualified: str) -> bool:
    parts = qualified.split(".")
    for split in range(len(parts), 0, -1):
        module_name = ".".join(parts[:split])
        try:
            obj: object = importlib.import_module(module_name)
        except ImportError:
            continue
        for attr in parts[split:]:
            if not hasattr(obj, attr):
                return False
            obj = getattr(obj, attr)
        return True
    return False


def _resolve_marketplace_ast(dotted: str) -> bool:
    parts = dotted.removeprefix(MP + ".").split(".")
    for split in range(len(parts), 0, -1):
        base = MP_DIR.joinpath(*parts[:split])
        for candidate in (base.with_suffix(".py"), base / "__init__.py"):
            if candidate.is_file():
                rest = parts[split:]
                if not rest:
                    return True
                scope: list[ast.stmt] = ast.parse(candidate.read_text()).body
                for name in rest:
                    found = None
                    for node in scope:
                        if (
                            isinstance(
                                node,
                                (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef),
                            )
                            and node.name == name
                        ):
                            found = node
                        elif isinstance(node, ast.Assign) and any(
                            isinstance(t, ast.Name) and t.id == name
                            for t in node.targets
                        ):
                            found = node
                        elif (
                            isinstance(node, ast.AnnAssign)
                            and isinstance(node.target, ast.Name)
                            and node.target.id == name
                        ):
                            found = node
                    if found is None:
                        return False
                    scope = getattr(found, "body", [])
                return True
    return False


class MarketplaceContextDocsTest(SimpleTestCase):
    def test_every_marketplace_layer_module_in_tach_maps_to_context_or_kernel(self):
        tach_config = tomllib.loads(TACH_TOML.read_text())
        marketplace_layer_modules = {
            mod["path"]
            for mod in tach_config["modules"]
            if mod.get("layer") == "marketplace"
        }
        package_to_context, _ = _parse_context_packages(MODULARIZATION_DOC.read_text())

        for pkg in package_to_context:
            self.assertIn(
                f"{MP}.{pkg}",
                marketplace_layer_modules,
                f"Context package '{pkg}' is missing from layer='marketplace' in tach.toml",
            )

        unaccounted: list[str] = []
        for mod_path in sorted(marketplace_layer_modules):
            if mod_path in {MP, "waldur_mastermind.marketplace_metrics"}:
                continue
            if not mod_path.startswith(MP + "."):
                unaccounted.append(mod_path)
                continue
            subname = mod_path.removeprefix(MP + ".")
            if "." in subname:
                unaccounted.append(mod_path)
                continue
            if subname in package_to_context or subname in SHARED_PACKAGES:
                continue
            if (MP_DIR / f"{subname}.py").is_file() and not (MP_DIR / subname).is_dir():
                continue
            unaccounted.append(mod_path)

        self.assertEqual(
            unaccounted,
            [],
            f"Marketplace modules in tach.toml not mapped to any context or kernel file: {unaccounted}",
        )

    def test_every_context_has_concise_context_doc_with_required_sections(self):
        _, context_leads = _parse_context_packages(MODULARIZATION_DOC.read_text())
        self.assertEqual(len(context_leads), 9)

        problems: list[str] = []
        for context_name, lead_pkg in sorted(context_leads.items()):
            doc_path = MP_DIR / lead_pkg / "CONTEXT.md"
            rel_path = doc_path.relative_to(ROOT)
            if not doc_path.is_file():
                problems.append(f"{context_name}: missing {rel_path}")
                continue
            text = doc_path.read_text()
            line_count = len(text.splitlines())
            if line_count == 0 or line_count > MAX_CONTEXT_DOC_LINES:
                problems.append(
                    f"{context_name}: {rel_path} has {line_count} lines (expected 1..{MAX_CONTEXT_DOC_LINES})"
                )
            for section in REQUIRED_SECTIONS:
                if section not in text:
                    problems.append(
                        f"{context_name}: {rel_path} missing section '{section}'"
                    )

        self.assertEqual(problems, [], "\n".join(problems))

    def test_every_dotted_symbol_in_context_docs_resolves(self):
        _, context_leads = _parse_context_packages(MODULARIZATION_DOC.read_text())
        marketplace_stems = {path.stem for path in MP_DIR.iterdir()}
        unresolved: list[str] = []

        for context_name, lead_pkg in sorted(context_leads.items()):
            doc_path = MP_DIR / lead_pkg / "CONTEXT.md"
            if not doc_path.is_file():
                unresolved.append(
                    f"{context_name}: missing {doc_path.relative_to(ROOT)}"
                )
                continue
            for span in _inline_code_spans(doc_path.read_text()):
                parts = span.split(".")
                if len(parts) <= 1 or not all(part.isidentifier() for part in parts):
                    continue
                head = span.removeprefix(MP + ".").split(".")[0]
                is_mp_symbol = span.startswith(MP + ".") or head in marketplace_stems
                is_external_waldur_symbol = parts[0] in {
                    "waldur_core",
                    "waldur_mastermind",
                } and not span.startswith(MP + ".")

                if is_mp_symbol:
                    qualified = span if span.startswith(MP + ".") else f"{MP}.{span}"
                    if not _resolve_via_importlib(
                        qualified
                    ) or not _resolve_marketplace_ast(span):
                        unresolved.append(
                            f"{context_name} ({lead_pkg}/CONTEXT.md): `{span}`"
                        )
                elif is_external_waldur_symbol:
                    if not _resolve_via_importlib(span):
                        unresolved.append(
                            f"{context_name} ({lead_pkg}/CONTEXT.md): `{span}`"
                        )

        self.assertEqual(
            unresolved, [], "Unresolved symbols:\n" + "\n".join(unresolved)
        )

    def test_modularization_guide_documents_glossary_neighbour_map_and_anatomy(self):
        doc_text = MODULARIZATION_DOC.read_text()
        _, context_leads = _parse_context_packages(doc_text)

        for lead_pkg in sorted(context_leads.values()):
            expected_ref = f"src/waldur_mastermind/marketplace/{lead_pkg}/CONTEXT.md"
            self.assertIn(
                expected_ref,
                doc_text,
                f"modularization.md does not reference {expected_ref}",
            )

        lower_doc = doc_text.lower()
        for term in REQUIRED_GLOSSARY_TERMS:
            self.assertIn(
                f"| `{term}` |",
                lower_doc,
                f"Glossary table in modularization.md is missing term '{term}'",
            )

        for neighbour in (
            "invoices",
            "billing",
            "proposal",
            "policy",
            "promotions",
            "support",
            "chat",
        ):
            self.assertIn(f"`{neighbour}`", doc_text)

        for anatomy_entry in (
            "`models.py`",
            "`services.py`",
            "`queries.py`",
            "`events.py`",
            "`handlers.py`",
            "`permissions.py`",
            "`filters.py`",
        ):
            self.assertIn(anatomy_entry, doc_text)

    def test_codeowners_covers_every_marketplace_context_package(self):
        self.assertTrue(CODEOWNERS_FILE.is_file(), "Missing root CODEOWNERS file")
        package_to_context, _ = _parse_context_packages(MODULARIZATION_DOC.read_text())

        owned_prefixes: dict[str, list[str]] = {}
        for raw_line in CODEOWNERS_FILE.read_text().splitlines():
            line = raw_line.strip()
            if (
                not line
                or line.startswith("#")
                or line.startswith("[")
                or line.startswith("^[")
            ):
                continue
            tokens = line.split()
            if len(tokens) >= 2:
                pattern = tokens[0]
                owners = [tok for tok in tokens[1:] if tok.startswith("@")]
                if owners:
                    owned_prefixes[pattern] = owners

        missing: list[str] = []
        for pkg in sorted(package_to_context):
            expected_pattern = f"/src/waldur_mastermind/marketplace/{pkg}/"
            if expected_pattern not in owned_prefixes:
                missing.append(expected_pattern)

        self.assertEqual(
            missing,
            [],
            f"CODEOWNERS missing owner entries for marketplace packages: {missing}",
        )
