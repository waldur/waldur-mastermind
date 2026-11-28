"""The portal assistant's text of the tools whose text MCP clients get adapted.

The snapshot holds what the portal assistant was sent before MCP got its own
text (#1128): each tool's description, as the function spec and the tool
catalog carry it, its usage instructions, as search_tools returns them, and
the result summaries with rendering directives. Rewording any of it on purpose
means updating the snapshot in the same change.
"""

import json
from pathlib import Path

from django.contrib.auth.models import AnonymousUser
from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.marketplace.compare_offerings import (
    CompareOfferingsTool,
)
from waldur_mastermind.chat.tools.marketplace.get_offering import GetOfferingTool
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.search_tools import SearchToolsTool
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories as mp_factories

SNAPSHOT = json.loads(
    (Path(__file__).parent / "snapshots" / "portal_tool_text.json").read_text()
)
MISSING_UUID = "00000000-0000-0000-0000-000000000000"


class PortalToolDefinitionTest(TestCase):
    def setUp(self):
        self.names = [ToolName(name) for name in SNAPSHOT["definitions"]]

    def test_function_specs_are_unchanged(self):
        specs = {
            spec["function"]["name"]: spec["function"]["description"]
            for spec in tool_registry.get_openai_tools(self.names)
        }
        for name, expected in SNAPSHOT["definitions"].items():
            with self.subTest(tool=name):
                self.assertEqual(specs[name], expected["description"])

    def test_tool_catalog_is_unchanged(self):
        # The last entry closes the prompt, so give it a line end too.
        prompt = tool_registry.get_tools_prompt(self.names) + "\n"
        for name, expected in SNAPSHOT["definitions"].items():
            with self.subTest(tool=name):
                self.assertIn(f"- `{name}`: {expected['description']}\n", prompt)

    def test_search_tools_output_is_unchanged(self):
        result = SearchToolsTool().execute(
            AccessContext(AnonymousUser()),
            {"categories": [category.value for category in ToolCategory]},
            permitted=self.names,
        )
        specs = {spec["name"]: spec for spec in result["data"]["fetched_tools"]}
        for name, expected in SNAPSHOT["definitions"].items():
            with self.subTest(tool=name):
                self.assertEqual(specs[name]["description"], expected["description"])
                self.assertEqual(
                    specs[name]["usage_instructions"], expected["usage_instructions"]
                )


@override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
class PortalSummaryTest(TestCase):
    def setUp(self):
        self.access = AccessContext(AnonymousUser())
        customer = structure_factories.CustomerFactory(name="Provider")
        self.offerings = [
            mp_factories.OfferingFactory(
                name=f"Offering {letter}",
                customer=customer,
                shared=True,
                state=OfferingStates.ACTIVE,
                access_url="https://provider.example.org/" if letter == "A" else "",
            )
            for letter in "ABCD"
        ]

    def compare(self, offerings, extra_uuids=()):
        uuids = [str(offering.uuid) for offering in offerings] + list(extra_uuids)
        return CompareOfferingsTool().execute(self.access, {"uuids": uuids})

    def get(self, offering):
        return GetOfferingTool().execute(self.access, {"uuid": str(offering.uuid)})

    def test_summaries_are_unchanged(self):
        summaries = {
            "compare_offerings_table": self.compare(self.offerings[1:3]),
            "compare_offerings_table_with_access_and_missing": self.compare(
                self.offerings[:2], [MISSING_UUID]
            ),
            "compare_offerings_bullets": self.compare(self.offerings),
            "get_offering_with_access_url": self.get(self.offerings[0]),
            "get_offering": self.get(self.offerings[1]),
        }
        for key, result in summaries.items():
            with self.subTest(case=key):
                self.assertEqual(result["type"], "success")
                self.assertEqual(result["summary"], SNAPSHOT["summaries"][key])
