from datetime import timedelta

from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.core.tests.helpers import present
from waldur_core.structure.tests.fixtures import CustomerFixture, ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.diagnose_resource import (
    DiagnoseResourceTool,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import (
    END_USER_TOOLS,
    STAFF_TOOLS,
    SUPPORT_TOOLS,
)
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

ROLES = ("owner", "member", "user", "global_support", "staff")
TRACEBACK = "Traceback: zqresourceframe"


class DiagnoseResourceTest(APITestCase):
    def setUp(self):
        self.tool = DiagnoseResourceTool()
        self.fixture = ProjectFixture()
        self.provider = CustomerFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider.customer
        )
        self.order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.ERRED,
            error_message="Flavor not found",
        )
        self.resource = self.order.resource
        self.resource.state = ResourceStates.ERRED
        self.resource.error_message = "Provisioning failed"
        self.resource.error_traceback = TRACEBACK
        self.resource.save()

    def _execute(self, user, **arguments):
        arguments = arguments or {"resource_uuid": self.resource.uuid.hex}
        return self.tool.execute(AccessContext(user), arguments)

    def test_registered_in_account_category_and_role_sets(self):
        definition = present(tool_registry.get(ToolName.DIAGNOSE_RESOURCE)).definition
        self.assertEqual(definition.category, ToolCategory.ACCOUNT)
        self.assertTrue(definition.mcp_exposed)
        self.assertTrue(definition.read_only)
        for tool_set in (END_USER_TOOLS, SUPPORT_TOOLS, STAFF_TOOLS):
            self.assertIn(ToolName.DIAGNOSE_RESOURCE, tool_set)

    def test_visibility_matches_rest_retrieve(self):
        for role in ROLES:
            user = getattr(self.fixture, role)
            with self.subTest(role=role):
                self.client.force_authenticate(user)
                response = self.client.get(
                    marketplace_factories.ResourceFactory.get_url(self.resource)
                )
                rest_visible = response.status_code == status.HTTP_200_OK
                self.assertEqual(self._execute(user)["type"] == "success", rest_visible)

    def test_erred_resource_carries_its_failed_order(self):
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        data = result["data"]
        self.assertEqual(data["resource"]["state"], "Erred")
        self.assertEqual(data["resource"]["error_message"], "Provisioning failed")
        self.assertEqual(data["order"]["order"]["uuid"], self.order.uuid.hex)
        self.assertEqual(data["order"]["order"]["error_message"], "Flavor not found")
        # The only organization on the offering: nothing to compare with.
        self.assertEqual(data["diagnosis"], "undetermined")
        self.assertIn("Flavor not found", result["summary"])

    def test_traceback_follows_rest(self):
        for role in ("owner", "global_support", "staff"):
            user = getattr(self.fixture, role)
            with self.subTest(role=role):
                self.client.force_authenticate(user)
                rest = self.client.get(
                    marketplace_factories.ResourceFactory.get_url(self.resource)
                ).data
                result = self._execute(user)
                traceback = result["data"]["resource"]["error_traceback"]
                if "error_traceback" in rest:
                    self.assertEqual(traceback, TRACEBACK)
                else:
                    self.assertIsNone(traceback)
                    self.assertNotIn("zqresourceframe", str(result))

    def test_order_in_progress_is_preferred(self):
        pending = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            resource=self.resource,
            state=OrderStates.PENDING_PROVIDER,
        )
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        self.assertEqual(result["data"]["order"]["order"]["uuid"], pending.uuid.hex)
        self.assertEqual(result["data"]["diagnosis"], "awaiting_provider_approval")

    def test_transitional_state_without_order_is_stuck(self):
        self.order.state = OrderStates.DONE
        self.order.save()
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()
        data = self._execute(self.fixture.owner)["data"]
        self.assertEqual(data["diagnosis"], "stuck_without_order")

    def test_paused_and_ended_and_healthy(self):
        self.order.state = OrderStates.DONE
        self.order.save()
        self.resource.state = ResourceStates.OK
        self.resource.error_message = ""
        self.resource.save()
        self.assertEqual(
            self._execute(self.fixture.owner)["data"]["diagnosis"], "healthy"
        )

        self.fixture.project.end_date = (timezone.now() - timedelta(days=60)).date()
        self.fixture.project.save()
        self.assertEqual(
            self._execute(self.fixture.owner)["data"]["diagnosis"], "project_ended"
        )

        self.resource.paused = True
        self.resource.save()
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        self.assertEqual(result["data"]["diagnosis"], "paused")

    def test_lookup_by_name(self):
        result = self._execute(
            self.fixture.owner,
            resource_name=self.resource.name,
            project_name=self.fixture.project.name,
        )
        self.assertEqual(result["data"]["resource"]["uuid"], self.resource.uuid.hex)

    def test_requires_an_identifier(self):
        for arguments in ({"project_name": "x"}, {"resource_uuid": "nope"}):
            with self.subTest(arguments=arguments):
                result = self.tool.execute(AccessContext(self.fixture.staff), arguments)
                self.assertEqual(result["type"], "validation_error")

    def test_below_threshold_result_does_not_depend_on_another_organization(self):
        other = ProjectFixture()
        other_order = marketplace_factories.OrderFactory(
            project=other.project,
            offering=self.offering,
            state=OrderStates.ERRED,
            error_message="Flavor not found",
        )
        failing = self._execute(self.fixture.owner)
        other_order.state = OrderStates.DONE
        other_order.error_message = ""
        other_order.save()
        healthy = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, failing)
        self.assertEqual(failing["data"]["diagnosis"], "undetermined")
        for key in ("diagnosis", "hints", "order"):
            self.assertEqual(failing["data"][key], healthy["data"][key], key)
        self.assertEqual(failing["summary"], healthy["summary"])
