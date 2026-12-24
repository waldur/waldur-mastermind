"""The tool text MCP clients get: no portal-only text, usage instructions included.

Portal-only text is what only homeport's assistant can act on: how homeport
renders a reply (markdown tables, inline links shown as buttons, homeport_url)
and tools that MCP doesn't serve.
"""

import json
import re

from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.chat.tools.enums import ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.mcp import tools
from waldur_mastermind.mcp.tests.test_tools import (
    MCPToolsTestCase,
    access_token,
    as_caller,
    call,
    texts,
)

RENDERING_DIRECTIVE = re.compile(
    r"homeport_url"
    r"|\brender"
    r"|\bbuttons?\b"
    r"|\binline[- ](markdown )?links?\b"
    r"|\bmarkdown (comparison )?table\b"
    # A link template to fill in, such as [View offering](homeport_url).
    r"|\[[^\]]*\]\([a-z_]+\)"
    r"|\bshown to the user\b",
    re.IGNORECASE,
)


def exposed_definitions():
    return {
        name.value: definition
        for name, definition in tool_registry.definitions.items()
        if definition.mcp_exposed
    }


def tools_not_served():
    registered = {name.value for name in tool_registry.definitions}
    return ({tool.value for tool in ToolName} | registered) - set(exposed_definitions())


def mcp_text(definition) -> str:
    """Every text of the tool an MCP client reads, but its output schema."""
    return (
        tools.tool_description(definition) + "\n" + json.dumps(definition.inputSchema)
    )


class PortalOnlyTextTest(TestCase):
    def assert_no_portal_only_text(self, text):
        match = RENDERING_DIRECTIVE.search(text)
        self.assertIsNone(match, f"rendering directive {match and match[0]!r}")
        for name in tools_not_served():
            self.assertNotRegex(text, rf"\b{re.escape(name)}\b")

    def test_directive_pattern_catches_the_portal_text(self):
        # Guards the pattern: the portal's own text must trip it.
        for name in (ToolName.COMPARE_OFFERINGS, ToolName.GET_OFFERING):
            with self.subTest(tool=name.value):
                definition = present(tool_registry.get(name)).definition
                self.assertRegex(definition.description, RENDERING_DIRECTIVE)
                self.assertRegex(definition.usage_instructions, RENDERING_DIRECTIVE)
        definition = present(tool_registry.get(ToolName.CHART_COSTS)).definition
        self.assertRegex(definition.usage_instructions, RENDERING_DIRECTIVE)

    def test_names_of_tools_not_served_are_known(self):
        hidden = tools_not_served()
        self.assertIn(ToolName.PLAN_VM.value, hidden)
        self.assertIn(ToolName.DISPLAY_USER_RESOURCES.value, hidden)
        self.assertNotIn(ToolName.GET_OFFERING.value, hidden)

    def test_exposed_tools_carry_no_portal_only_text(self):
        definitions = exposed_definitions()
        self.assertGreater(len(definitions), 0)
        for name, definition in definitions.items():
            with self.subTest(tool=name):
                self.assert_no_portal_only_text(mcp_text(definition))

    def test_portal_keeps_its_rendering_directives(self):
        cases = {
            ToolName.COMPARE_OFFERINGS: "homeport_url",
            ToolName.GET_OFFERING: "homeport_url",
            ToolName.LIST_PROJECTS: "plan_vm",
            ToolName.GET_PROJECT_RESOURCES: "display_user_resources",
            ToolName.CHART_COSTS: "The chart is shown to the user",
        }
        for name, text in cases.items():
            with self.subTest(tool=name.value):
                definition = present(tool_registry.get(name)).definition
                portal_text = definition.description + definition.usage_instructions
                self.assertIn(text, portal_text)
                self.assertNotIn(text, tools.tool_description(definition))


@override_config(PAT_ENABLED=True, MCP_ENABLED=True)
class ToolsListTest(MCPToolsTestCase):
    def test_tools_list_carries_the_usage_instructions(self):
        user = structure_factories.UserFactory(is_staff=True)
        token = access_token(user, [PermissionEnum.STAFF_ACCESS.value])

        result = as_caller(token, lambda client: client.list_tools())

        self.assertGreater(len(result.tools), 0)
        for tool in result.tools:
            with self.subTest(tool=tool.name):
                definition = present(tool_registry.get(tool.name)).definition
                instructions = definition.mcp_usage_instructions
                if instructions is None:
                    instructions = definition.usage_instructions
                self.assertTrue(instructions)
                self.assertTrue(tool.description.endswith(f"Usage:\n{instructions}"))

    def test_tool_without_usage_instructions_keeps_its_description(self):
        definition = present(
            tool_registry.get(ToolName.LIST_PROJECTS)
        ).definition.model_copy(update={"mcp_usage_instructions": ""})

        self.assertEqual(tools.tool_description(definition), definition.mcp_description)


@override_config(PAT_ENABLED=True, MCP_ENABLED=True)
class SummaryTest(MCPToolsTestCase):
    def setUp(self):
        super().setUp()
        self.token = access_token(structure_factories.UserFactory())
        self.offerings = [
            marketplace_factories.OfferingFactory(
                name=f"Offering {letter}",
                shared=True,
                state=OfferingStates.ACTIVE,
                access_url="https://provider.example.org/" if letter == "A" else "",
            )
            for letter in "ABCD"
        ]

    def summary(self, name, arguments):
        result = call(self.token, name, arguments)
        self.assertFalse(result.is_error, result.content)
        return texts(result)[0]

    def test_summaries_carry_no_portal_only_text(self):
        uuids = [str(offering.uuid) for offering in self.offerings]
        cases = {
            "compare as a table": (ToolName.COMPARE_OFFERINGS, {"uuids": uuids[:2]}),
            "compare as bullets": (ToolName.COMPARE_OFFERINGS, {"uuids": uuids}),
            "offering with access URL": (ToolName.GET_OFFERING, {"uuid": uuids[0]}),
            "offering": (ToolName.GET_OFFERING, {"uuid": uuids[1]}),
        }
        for case, (name, arguments) in cases.items():
            with self.subTest(case=case):
                summary = self.summary(name.value, arguments)
                self.assertIsNone(RENDERING_DIRECTIVE.search(summary))
                for hidden in tools_not_served():
                    self.assertNotRegex(summary, rf"\b{re.escape(hidden)}\b")

    def test_summaries_keep_what_was_found(self):
        uuids = [str(offering.uuid) for offering in self.offerings]

        compared = self.summary(
            ToolName.COMPARE_OFFERINGS.value,
            {"uuids": [*uuids[:2], "00000000-0000-0000-0000-000000000000"]},
        )
        offering = self.summary(ToolName.GET_OFFERING.value, {"uuid": uuids[0]})

        self.assertTrue(compared.startswith("Comparing 2 offering(s)."))
        self.assertIn("has_access_url", compared)
        self.assertIn("1 unavailable and skipped.", compared)
        self.assertTrue(offering.startswith("Details for Offering A by "))
        self.assertIn("getting_started", offering)
