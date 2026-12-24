"""The assistant's tools keep to the rules REST applies from the request (#1026)."""

import json
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import exceptions as rf_exceptions
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import ApiTestCaseHost, streamed_content
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.test_pat_list_filtering import (
    _auth_header,
    _create_pat,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_firecrest.tests.test_hpc_tools import API_URL, HpcToolsTestBase
from waldur_mastermind.chat import suggestions as chat_suggestions
from waldur_mastermind.chat import views as chat_views
from waldur_mastermind.chat.context_assembler import build_context
from waldur_mastermind.chat.llm_streamer import validate_tool_call
from waldur_mastermind.chat.models import ChatSession, ThreadSession
from waldur_mastermind.chat.tests.test_access_level import AI_ASSISTANT_ENABLED_CONFIG
from waldur_mastermind.chat.tests.test_tool_executor import CreateVMBaseTest
from waldur_mastermind.chat.tests.utils import SYNC_THREAD_PATCH, _SynchronousThread
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.enums import ToolName
from waldur_mastermind.chat.tools.executor import ToolExecutor
from waldur_mastermind.chat.tools.tool_sets import get_tool_set_for_access
from waldur_mastermind.invoices.tests import factories as invoice_factories
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.marketplace_openstack.chat_tools.create_vm import error_text
from waldur_mastermind.mcp import auth as mcp_auth
from waldur_mastermind.mcp import tools as mcp_tools
from waldur_mastermind.mcp.tests.test_tools import access_token

ASSISTANT_FOR_ALL = {
    **AI_ASSISTANT_ENABLED_CONFIG,
    "AI_ASSISTANT_ENABLED_ROLES": "all",
    "PAT_ENABLED": True,
}


@override_config(**ASSISTANT_FOR_ALL)
class BoundTokenTest(test.APITestCase):
    def setUp(self):
        self.fixture = ProjectFixture()
        self.user = self.fixture.admin
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])

    def authenticate(self, bindings):
        pat = _create_pat(self.user, [PermissionEnum.LIST_ORDERS.value], bindings)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

    def execute_tool(self):
        return self.client.post(
            reverse("chat-tools-execute-tool"),
            {"tool": ToolName.LIST_ORDERS.value, "arguments": {}},
            format="json",
        )

    def test_bound_token_is_refused_tools(self):
        self.authenticate([self.fixture.project])
        self.assertEqual(self.execute_tool().status_code, status.HTTP_403_FORBIDDEN)

    def test_bound_token_is_refused_the_chat(self):
        self.authenticate([self.fixture.customer])
        response = self.client.post(reverse("chat-stream"), {"input": "Hello"})
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_token_without_bindings_runs_tools(self):
        self.authenticate([])
        self.assertEqual(self.execute_tool().status_code, status.HTTP_200_OK)


class TokenPermissionsTest(test.APITestCase):
    """A token runs only the tools whose permissions it carries, as on MCP."""

    def setUp(self):
        self.support = structure_factories.UserFactory(is_support=True)

    def executor(self, scopes):
        pat = _create_pat(self.support, scopes, [])
        return ToolExecutor(AccessContext(self.support, pat=pat))

    def get_user_overview(self, executor):
        return executor.execute_tool(
            ToolName.GET_USER_OVERVIEW.value, {"user_email": self.support.email}
        )

    def offered(self, executor):
        result = executor.execute_tool(
            ToolName.SEARCH_TOOLS.value, {"categories": ["account"]}
        )
        return ToolName.GET_USER_OVERVIEW.value in result["data"]["fetched_names"]

    def test_token_without_the_permission_is_refused_the_tool(self):
        executor = self.executor([PermissionEnum.LIST_ORDERS.value])
        result = self.get_user_overview(executor)
        self.assertEqual(result["error"], "Permission denied")
        self.assertFalse(self.offered(executor))

    def test_token_with_the_permission_runs_the_tool(self):
        executor = self.executor([PermissionEnum.SUPPORT_ACCESS.value])
        self.assertEqual(self.get_user_overview(executor)["type"], "success")
        self.assertTrue(self.offered(executor))

    def test_session_runs_the_tool(self):
        executor = ToolExecutor(AccessContext(self.support))
        self.assertEqual(self.get_user_overview(executor)["type"], "success")

    def access(self, scopes):
        return AccessContext(self.support, pat=_create_pat(self.support, scopes, []))

    def test_tool_set_leaves_out_what_the_token_lacks(self):
        for scopes, listed in (
            ([PermissionEnum.LIST_ORDERS.value], False),
            ([PermissionEnum.SUPPORT_ACCESS.value], True),
        ):
            with self.subTest(scopes=scopes):
                tools = get_tool_set_for_access(self.access(scopes))
                self.assertEqual(ToolName.GET_USER_OVERVIEW in tools, listed)
        session = get_tool_set_for_access(AccessContext(self.support))
        self.assertIn(ToolName.GET_USER_OVERVIEW, session)

    def test_system_prompt_lists_only_what_the_token_allows(self):
        for scopes, listed in (
            ([PermissionEnum.LIST_ORDERS.value], False),
            ([PermissionEnum.SUPPORT_ACCESS.value], True),
        ):
            with self.subTest(scopes=scopes):
                messages = build_context(
                    self.support, "Hello", access=self.access(scopes)
                )
                prompt = messages[0]["content"]
                entry = f"- `{ToolName.GET_USER_OVERVIEW.value}`:"
                self.assertEqual(entry in prompt, listed)

    def test_suggestions_use_the_token_filtered_tool_set(self):
        access = self.access([PermissionEnum.LIST_ORDERS.value])
        with mock.patch.object(
            chat_suggestions, "get_tool_set_for_access", return_value=[]
        ) as tool_set:
            chat_suggestions.suggestions_for(access)
        tool_set.assert_called_once_with(access, False)

    def test_execute_pre_check_refuses_what_the_token_lacks(self):
        access = self.access([PermissionEnum.LIST_ORDERS.value])
        with self.assertRaises(rf_exceptions.PermissionDenied):
            validate_tool_call(ToolName.GET_USER_OVERVIEW.value, access)
        validate_tool_call(
            ToolName.GET_USER_OVERVIEW.value,
            self.access([PermissionEnum.SUPPORT_ACCESS.value]),
        )


ALLOWED_IP = "100.100.100.100"
DENIED_IP = "203.0.113.7"
NETWORK_TOOLS = (
    "list_orders",
    "get_order",
    "explain_order_failure",
    "get_resource",
    "diagnose_resource",
    "get_project_resources",
    "get_project_resources_unfiltered",
)


def succeeded(result: dict) -> bool:
    return result.get("type") == "success"


def listed(result: dict, key: str) -> set[str]:
    rows = result.get("data", {}).get(key, []) if succeeded(result) else []
    return {row["uuid"] for row in rows}


class NetworkRulesMixin(ApiTestCaseHost):
    """What REST hides from a caller outside the allowed networks, the tools
    hide too. Subclasses set the restriction up and say how a tool is called."""

    def setUp(self):
        super().setUp()
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.order = self.fixture.order
        self.resource = self.fixture.resource
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_RESOURCES)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_ORDERS)
        self.user = self.fixture.owner

    def call(self, ip, tool: ToolName, arguments: dict) -> dict:
        raise NotImplementedError

    def found(self, ip) -> dict[str, bool]:
        """Whether each tool finds the order or the resource."""
        order = {"order_uuid": self.order.uuid.hex}
        resource = {"resource_uuid": self.resource.uuid.hex}
        project = {"project_uuid": self.fixture.project.uuid.hex}
        return {
            "list_orders": self.order.uuid.hex
            in listed(self.call(ip, ToolName.LIST_ORDERS, {}), "orders"),
            "get_order": succeeded(self.call(ip, ToolName.GET_ORDER, order)),
            "explain_order_failure": succeeded(
                self.call(ip, ToolName.EXPLAIN_ORDER_FAILURE, order)
            ),
            "get_resource": succeeded(self.call(ip, ToolName.GET_RESOURCE, resource)),
            "diagnose_resource": succeeded(
                self.call(ip, ToolName.DIAGNOSE_RESOURCE, resource)
            ),
            "get_project_resources": self.resource.uuid.hex
            in listed(
                self.call(ip, ToolName.GET_PROJECT_RESOURCES, project), "resources"
            ),
            "get_project_resources_unfiltered": self.resource.uuid.hex
            in listed(self.call(ip, ToolName.GET_PROJECT_RESOURCES, {}), "resources"),
        }

    def test_hidden_outside_allowed_networks(self):
        self.assertEqual(self.found(DENIED_IP), dict.fromkeys(NETWORK_TOOLS, False))

    def test_shown_inside_allowed_networks(self):
        self.assertEqual(self.found(ALLOWED_IP), dict.fromkeys(NETWORK_TOOLS, True))


class PortalRestrictionMixin(NetworkRulesMixin):
    """The organization limits portal access to some networks."""

    def setUp(self):
        super().setUp()
        structure_models.AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )

    def test_organization_data_hidden_outside_allowed_networks(self):
        invoice_factories.InvoiceFactory(customer=self.fixture.customer)
        project = {"project_uuid": self.fixture.project.uuid.hex}
        customer = self.fixture.customer.uuid.hex
        for ip, shown in ((DENIED_IP, False), (ALLOWED_IP, True)):
            with self.subTest(ip=ip):
                found = {
                    "get_project": succeeded(
                        self.call(ip, ToolName.GET_PROJECT, project)
                    ),
                    "list_invoices": bool(
                        listed(self.call(ip, ToolName.LIST_INVOICES, {}), "invoices")
                    ),
                    "list_organizations": customer
                    in listed(
                        self.call(ip, ToolName.LIST_ORGANIZATIONS, {}), "organizations"
                    ),
                }
                self.assertEqual(found, dict.fromkeys(found, shown))


class SubnetConcealmentMixin(NetworkRulesMixin):
    """The offering conceals resources outside their access subnets."""

    def setUp(self):
        super().setUp()
        self.fixture.offering.plugin_options = {
            "conceal_subnet_restricted_resources": True
        }
        self.fixture.offering.save()
        subnet = structure_models.AccessSubnet.objects.create(
            customer=self.fixture.customer, inet=f"{ALLOWED_IP}/32"
        )
        marketplace_models.AccessSubnetOfferingScope.objects.create(
            access_subnet=subnet, offering=self.fixture.offering
        )


class SessionCallMixin(ApiTestCaseHost):
    """The tool-execute endpoint, signed in."""

    user: User

    def call(self, ip, tool, arguments):
        self.client.force_authenticate(self.user)
        return self.post_tool(ip, tool, arguments)

    def post_tool(self, ip, tool, arguments):
        response = self.client.post(
            reverse("chat-tools-execute-tool"),
            {"tool": tool.value, "arguments": arguments},
            format="json",
            HTTP_X_FORWARDED_FOR=ip,
        )
        if response.status_code != status.HTTP_200_OK:
            return {"type": "error"}
        return response.data


class TokenCallMixin(SessionCallMixin):
    """The tool-execute endpoint, with a personal access token."""

    def call(self, ip, tool, arguments):
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        pat = _create_pat(self.user, [PermissionEnum.LIST_ORDERS.value], [])
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        return self.post_tool(ip, tool, arguments)


class MCPCallMixin(ApiTestCaseHost):
    """The MCP server, with a personal access token."""

    user: User

    def setUp(self):
        super().setUp()
        cache.clear()
        # The test transaction is only visible on this thread.
        patcher = mock.patch.object(mcp_auth, "ORM_THREAD_SENSITIVE", True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def call(self, ip, tool, arguments):
        result = mcp_tools.call_tool(access_token(self.user), tool.value, arguments, ip)
        if result.is_error:
            return {"type": "error"}
        return {"type": "success", "data": result.structured_content}


@override_config(**ASSISTANT_FOR_ALL)
class SessionPortalRestrictionTest(
    SessionCallMixin, PortalRestrictionMixin, test.APITestCase
):
    pass


@override_config(**ASSISTANT_FOR_ALL)
class SessionSubnetConcealmentTest(
    SessionCallMixin, SubnetConcealmentMixin, test.APITestCase
):
    pass


@override_config(**ASSISTANT_FOR_ALL)
class TokenPortalRestrictionTest(
    TokenCallMixin, PortalRestrictionMixin, test.APITestCase
):
    pass


@override_config(**ASSISTANT_FOR_ALL)
class TokenSubnetConcealmentTest(
    TokenCallMixin, SubnetConcealmentMixin, test.APITestCase
):
    pass


@override_config(PAT_ENABLED=True, MCP_ENABLED=True)
class MCPPortalRestrictionTest(MCPCallMixin, PortalRestrictionMixin, test.APITestCase):
    pass


@override_config(PAT_ENABLED=True, MCP_ENABLED=True)
class MCPSubnetConcealmentTest(MCPCallMixin, SubnetConcealmentMixin, test.APITestCase):
    pass


@override_config(**ASSISTANT_FOR_ALL)
class StreamAccessTest(test.APITestCase):
    def test_stream_hands_the_tools_the_caller_and_address(self):
        user = structure_factories.UserFactory()
        self.client.force_authenticate(user)
        with mock.patch.object(chat_views, "LLMStreamer") as streamer:
            streamer.return_value = iter([])
            response = self.client.post(
                reverse("chat-stream"),
                {"input": "Hello"},
                HTTP_X_FORWARDED_FOR=DENIED_IP,
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        access = streamer.call_args.kwargs["access"]
        self.assertEqual((access.user, access.client_ip), (user, DENIED_IP))


class NoAddressTest(test.APITestCase):
    """A caller without a client address, such as a validation scenario,
    counts as outside every network, as on REST."""

    def setUp(self):
        self.fixture = ProjectFixture()
        structure_models.AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )

    def organizations(self, user, client_ip=None) -> set[str]:
        result = ToolExecutor(AccessContext(user, client_ip=client_ip)).execute_tool(
            ToolName.LIST_ORGANIZATIONS.value, {}
        )
        self.assertTrue(succeeded(result), result)
        return {row["uuid"] for row in result["data"]["organizations"]}

    def test_restricted_organization_hidden_without_an_address(self):
        customer = self.fixture.customer.uuid.hex
        self.assertNotIn(customer, self.organizations(self.fixture.owner))
        self.assertIn(customer, self.organizations(self.fixture.owner, ALLOWED_IP))

    def test_staff_sees_it_without_an_address(self):
        self.assertIn(
            self.fixture.customer.uuid.hex, self.organizations(self.fixture.staff)
        )


@override_config(**ASSISTANT_FOR_ALL)
class PromptNetworkRuleTest(test.APITestCase):
    """The system prompt and the suggestions leave out what the organization's
    network rule hides from the caller's address."""

    def setUp(self):
        cache.clear()
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.fixture.resource.paused = True
        self.fixture.resource.save(update_fields=["paused"])
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_RESOURCES)
        structure_models.AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )
        self.client.force_authenticate(self.fixture.owner)

    def system_prompt(self, ip):
        with mock.patch.object(chat_views, "LLMStreamer") as streamer:
            streamer.return_value = iter([])
            response = self.client.post(
                reverse("chat-stream"), {"input": "Hello"}, HTTP_X_FORWARDED_FOR=ip
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return streamer.call_args.kwargs["messages"][0]["content"]

    def suggestions(self, ip):
        response = self.client.get(reverse("chat-suggestions"), HTTP_X_FORWARDED_FOR=ip)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [item["id"] for item in response.data["suggestions"]]

    def test_system_prompt(self):
        for ip, shown in ((DENIED_IP, False), (ALLOWED_IP, True)):
            with self.subTest(ip=ip):
                prompt = self.system_prompt(ip)
                self.assertEqual(self.fixture.customer.name in prompt, shown)
                self.assertEqual(self.fixture.project.name in prompt, shown)
                self.assertEqual("Paused resources: yes." in prompt, shown)

    def test_suggestions(self):
        for ip, shown in ((DENIED_IP, False), (ALLOWED_IP, True)):
            with self.subTest(ip=ip):
                offered = self.suggestions(ip)
                self.assertEqual("resource_paused" in offered, shown)
                self.assertEqual("my_resources" in offered, shown)


@override_config(FIRECREST_ALLOWED_API_URLS=API_URL)
class HpcNetworkRuleTest(HpcToolsTestBase):
    def setUp(self):
        super().setUp()
        structure_models.AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )

    def allocations(self, ip):
        executor = ToolExecutor(AccessContext(self.user, ip))
        result = executor.execute_tool(ToolName.LIST_HPC_ALLOCATIONS.value, {})
        return [allocation["uuid"] for allocation in result["data"]["allocations"]]

    def test_allocation_hidden_outside_allowed_networks(self):
        self.assertEqual(self.allocations(DENIED_IP), [])
        self.assertEqual(self.allocations(ALLOWED_IP), [self.resource.uuid.hex])

    def test_workspace_not_resolved_outside_allowed_networks(self):
        executor = ToolExecutor(AccessContext(self.user, DENIED_IP))
        result = executor.execute_tool(
            ToolName.LIST_HPC_JOBS.value, {"allocation": self.resource.uuid.hex}
        )
        self.assertEqual(result["type"], "error")
        self.assertIn("No HPC allocation matches", result["summary"])


class CreateVMOrderRulesTest(CreateVMBaseTest):
    """create_vm orders as POST /api/marketplace-orders/ does."""

    def create_vm_with_token(self, scope):
        """Preview in a thread, then confirm there on the stream with a PAT."""
        session, _ = ChatSession.objects.get_or_create(user=self.user)
        thread = ThreadSession.objects.create(chat_session=session)
        preview = ToolExecutor(AccessContext(self.user, thread=thread)).execute_tool(
            ToolName.PLAN_VM.value, self.arguments
        )
        token = preview["ui_data"]["confirmation_token"]
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        pat = _create_pat(self.user, [scope.value], [])
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        with mock.patch(SYNC_THREAD_PATCH, _SynchronousThread):
            response = self.client.post(
                reverse("chat-stream"),
                {
                    "input": "Create",
                    "thread_uuid": thread.uuid.hex,
                    "confirmation_token": token,
                },
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            frames = [
                json.loads(line)
                for line in streamed_content(response).decode().splitlines()
            ]
        card = next(f for f in frames if f.get("k") == "vm_order")
        succeeded = card["status"] == "success"
        return {"type": "success" if succeeded else "validation_error", "ui_data": card}

    def assertRefused(self, result, message):
        self.assertEqual(result["type"], "validation_error")
        self.assertIn(message, result["ui_data"]["error"])
        self.assertFalse(
            marketplace_models.Resource.objects.filter(
                project=self.fixture.project
            ).exists()
        )

    def plan_vm_projects(self, executor=None):
        result = (executor or self.tool_executor).execute_tool(
            ToolName.PLAN_VM.value, {}
        )
        if result["type"] != "success":
            return []
        return [o["value"] for o in result["ui_data"]["questions"][0]["options"]]

    def test_role_without_order_permission_is_refused(self):
        ProjectRole.ADMIN.delete_permission(PermissionEnum.CREATE_ORDER)
        self.assertRefused(self.create_vm(), "permission")

    def test_plan_vm_leaves_out_projects_without_order_permission(self):
        self.assertEqual(self.plan_vm_projects(), [self.fixture.project.uuid.hex])
        ProjectRole.ADMIN.delete_permission(PermissionEnum.CREATE_ORDER)
        self.assertEqual(self.plan_vm_projects(), [])

    def test_any_role_with_order_permission_can_order(self):
        CustomerRole.SUPPORT.add_permission(PermissionEnum.CREATE_ORDER)
        executor = ToolExecutor(AccessContext(self.fixture.customer_support))

        self.assertEqual(
            self.plan_vm_projects(executor), [self.fixture.project.uuid.hex]
        )
        result = self.create_vm(user=self.fixture.customer_support)
        self.assertEqual(result["type"], "success")

    @override_config(PAT_ENABLED=True)
    def test_plan_vm_lists_no_project_for_a_token_without_order_permission(self):
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        pat = _create_pat(self.user, [PermissionEnum.LIST_ORDERS.value], [])
        self.client.force_authenticate(None)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

        response = self.client.post(
            reverse("chat-tools-execute-tool"),
            {"tool": ToolName.PLAN_VM.value, "arguments": {}},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["type"], "validation_error")
        self.assertIn("No projects", response.data["summary"])

    @override_config(PAT_ENABLED=True)
    def test_token_without_order_permission_is_refused(self):
        result = self.create_vm_with_token(PermissionEnum.LIST_ORDERS)
        self.assertRefused(result, "permission")

    @override_config(PAT_ENABLED=True)
    def test_token_with_order_permission_is_ordered(self):
        result = self.create_vm_with_token(PermissionEnum.CREATE_ORDER)
        self.assertEqual(result["type"], "success")

    def test_offering_restricted_to_other_roles_is_refused(self):
        self.offering.plugin_options = {
            "restricted_to_roles": [RoleEnum.PROJECT_MANAGER]
        }
        self.offering.save(update_fields=["plugin_options"])
        self.assertRefused(self.create_vm(), "restricted to designated project roles")

    def test_offering_restricted_to_held_role_is_ordered(self):
        self.offering.plugin_options = {"restricted_to_roles": [RoleEnum.PROJECT_ADMIN]}
        self.offering.save(update_fields=["plugin_options"])
        self.assertEqual(self.create_vm()["type"], "success")

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_terms_of_service_not_accepted_is_not_refused(self):
        # Ordering is not use: the terms are asked of the project team before
        # they get access, not of the orderer.
        marketplace_models.OfferingTermsOfService.objects.create(
            offering=self.offering, terms_of_service="Terms", is_active=True
        )
        self.assertEqual(self.create_vm()["type"], "success")

    def test_offering_outside_the_organization_groups_is_refused(self):
        self.offering.shared = True
        self.offering.save(update_fields=["shared"])
        self.offering.organization_groups.add(
            structure_factories.OrganizationGroupFactory()
        )
        self.assertRefused(self.create_vm(), "organization group")


class CreateVMErrorTextTest(SimpleTestCase):
    def test_messages_follow_their_field_path(self):
        detail = {
            "non_field_errors": ["Terms of service not accepted."],
            "attributes": {"name": ["This field is required."]},
            "limits": [{"cpu": ["Too high."]}],
        }
        self.assertEqual(
            error_text(detail),
            "Terms of service not accepted. attributes.name: This field is "
            "required. limits.cpu: Too high.",
        )

    def test_message_without_a_field_is_kept(self):
        self.assertEqual(error_text(["Not allowed."]), "Not allowed.")
