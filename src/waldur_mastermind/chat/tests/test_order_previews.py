from unittest import mock

from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.marketplace import order_preview
from waldur_mastermind.chat.tools.marketplace.prepare_order import PrepareOrderTool
from waldur_mastermind.chat.tools.marketplace.prepare_plan_change import (
    PreparePlanChangeTool,
)
from waldur_mastermind.chat.tools.marketplace.prepare_termination import (
    PrepareTerminationTool,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import (
    ANONYMOUS_TOOLS,
    END_USER_TOOLS,
    STAFF_TOOLS,
    SUPPORT_TOOLS,
)
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    BASIC_OFFERING,
    BillingTypes,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.tests import factories as policy_factories

PREVIEW_TOOLS = (
    ToolName.PREPARE_ORDER,
    ToolName.PREPARE_PLAN_CHANGE,
    ToolName.PREPARE_TERMINATION,
)
PRICES_SHOWN = "waldur_mastermind.chat.tools.tool_sets._prices_shown"
ROLES = ("owner", "admin", "manager", "member", "staff")


class OrderPreviewBase(APITestCase):
    def setUp(self):
        self.fixture = ProjectFixture()
        self.project = self.fixture.project
        # Who may order, switch plans and terminate; only the owner approves.
        for role in (CustomerRole.OWNER, ProjectRole.ADMIN, ProjectRole.MANAGER):
            role.add_permission(PermissionEnum.CREATE_ORDER)
            role.add_permission(PermissionEnum.SWITCH_RESOURCE_PLAN)
            role.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)

        self.offering = marketplace_factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE, shared=True
        )
        self.plan = marketplace_factories.PlanFactory(
            offering=self.offering, unit="month", unit_price=10
        )
        self.bigger_plan = marketplace_factories.PlanFactory(
            offering=self.offering, unit="month", unit_price=25
        )
        self.resource = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=self.offering,
            plan=self.plan,
            state=ResourceStates.OK,
            name="db-server",
        )

    def counts(self):
        return (
            marketplace_models.Order.objects.count(),
            marketplace_models.Resource.objects.count(),
        )

    def assert_success(self, tool, result):
        assert_matches_output_schema(tool, result)
        return result["data"]

    def set_blocked(self, blocked):
        customer = self.project.customer
        customer.blocked = blocked
        customer.save()

    def one_time_component(self, plan, billing_type, price):
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering,
            type=f"fee-{billing_type}",
            billing_type=billing_type,
        )
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, price=price
        )


class RegistrationTest(APITestCase):
    def test_read_only_mcp_tools_for_signed_in_users_only(self):
        for name in PREVIEW_TOOLS:
            with self.subTest(tool=name.value):
                definition = present(tool_registry.get(name)).definition
                self.assertEqual(definition.category, ToolCategory.MARKETPLACE)
                self.assertTrue(definition.read_only)
                self.assertTrue(definition.mcp_exposed)
                self.assertIsNotNone(definition.output_schema)
                for tool_set in (END_USER_TOOLS, SUPPORT_TOOLS, STAFF_TOOLS):
                    self.assertIn(name, tool_set)
                self.assertNotIn(name, ANONYMOUS_TOOLS)


class SummaryTest(APITestCase):
    def test_refusal_names_the_checks_not_their_messages(self):
        # A validator's message can quote names users chose.
        data = {
            "checks": [
                {"check": "order", "passed": True, "message": ""},
                {
                    "check": "offering_and_project",
                    "passed": False,
                    "message": "Project 'Users own name' is not available",
                },
            ],
        }
        lines = order_preview.summary_lines(data)
        self.assertEqual(
            lines[0],
            "Refused by the check(s): offering_and_project; their messages are "
            "in checks.",
        )
        self.assertNotIn("Users own name", " ".join(lines))


class PrepareOrderTest(OrderPreviewBase):
    def setUp(self):
        super().setUp()
        self.tool = PrepareOrderTool()
        self.single_plan_offering = marketplace_factories.OfferingFactory(
            type=BASIC_OFFERING, state=OfferingStates.ACTIVE, shared=True
        )
        marketplace_factories.PlanFactory(
            offering=self.single_plan_offering, unit="month", unit_price=7
        )

    def execute(self, user, **arguments):
        arguments.setdefault("project_uuid", self.project.uuid.hex)
        arguments.setdefault("offering_uuid", self.offering.uuid.hex)
        arguments.setdefault("plan_uuid", self.plan.uuid.hex)
        arguments.setdefault("attributes", {"name": "new-vm"})
        return self.tool.execute(AccessContext(user), arguments)

    def test_owner_preview_creates_nothing(self):
        before = self.counts()
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(self.counts(), before)
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(
            [c["check"] for c in data["checks"]],
            ["order", "cost_policies", "offering_and_project", "quotas"],
        )
        self.assertEqual(data["price"]["unit"], "month")
        self.assertEqual(data["price"]["current"], "0")
        self.assertEqual(float(data["price"]["new"]), 10)
        self.assertEqual(float(data["price"]["difference"]), 10)

    def test_owner_approves_own_order_and_basic_offering_needs_provider(self):
        data = self.execute(self.fixture.owner)["data"]
        self.assertFalse(data["approval"]["consumer"]["required"])
        self.assertTrue(data["approval"]["consumer"]["you_can_approve"])
        self.assertTrue(data["approval"]["provider"]["required"])
        self.assertIn("Basic offerings", data["approval"]["provider"]["reasons"][0])

    def test_admin_order_waits_for_approver(self):
        data = self.execute(self.fixture.admin)["data"]
        consumer = data["approval"]["consumer"]
        self.assertTrue(consumer["required"])
        self.assertFalse(consumer["you_can_approve"])
        self.assertIn(CustomerRole.OWNER.name, consumer["approver_roles"])

    def test_disable_autoapprove_makes_owner_order_wait(self):
        self.offering.plugin_options = {"disable_autoapprove": True}
        self.offering.save()
        data = self.execute(self.fixture.owner)["data"]
        self.assertTrue(data["approval"]["consumer"]["required"])
        self.assertIn(
            "Auto-approval is disabled", data["approval"]["consumer"]["reasons"][0]
        )

    def test_member_without_create_order_is_refused(self):
        result = self.execute(self.fixture.member)
        self.assertEqual(result["type"], "error", result)
        self.assertNotIn("data", result)

    def test_writes_on_the_order_path_are_rolled_back(self):
        def writes(order, actor, **kwargs):
            structure_factories.ProjectFactory(customer=self.project.customer)

        projects = self.project.customer.projects.count()
        with mock.patch(
            "waldur_mastermind.marketplace.orders.services.placement.run_order_checks",
            side_effect=writes,
        ):
            data = self.execute(self.fixture.owner)["data"]
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(self.project.customer.projects.count(), projects)

    def private_offering(self, state=OfferingStates.ACTIVE):
        # Private and plan-less, so the catalogue doesn't list it.
        return marketplace_factories.OfferingFactory(
            type=BASIC_OFFERING,
            state=state,
            shared=False,
            customer=self.project.customer,
        )

    def test_private_offering_of_own_organization_is_found(self):
        offering = self.private_offering()
        result = self.execute(
            self.fixture.owner, offering_uuid=offering.uuid.hex, plan_uuid=""
        )
        self.assertEqual(result["type"], "success", result)

    def test_support_without_a_role_finds_private_offering_but_not_a_draft(self):
        support = self.fixture.global_support
        active = self.private_offering()
        draft = self.private_offering(state=OfferingStates.DRAFT)
        found = self.execute(support, offering_uuid=active.uuid.hex, plan_uuid="")
        self.assertEqual(found["type"], "success", found)
        self.assertEqual(found["data"]["offering"]["uuid"], str(active.uuid))
        hidden = self.execute(support, offering_uuid=draft.uuid.hex, plan_uuid="")
        self.assertEqual(hidden, {"type": "error", "summary": "Offering not found."})

    def test_private_offering_not_found_without_order_rights_or_when_draft(self):
        active = self.private_offering()
        draft = self.private_offering(state=OfferingStates.DRAFT)
        for user, offering in (
            (self.fixture.member, active),
            (self.fixture.owner, draft),
        ):
            with self.subTest(offering=offering.state):
                result = self.execute(
                    user, offering_uuid=offering.uuid.hex, plan_uuid=""
                )
                self.assertEqual(
                    result, {"type": "error", "summary": "Offering not found."}
                )

    def test_project_not_visible_is_refused(self):
        result = self.execute(self.fixture.user)
        self.assertEqual(result, {"type": "error", "summary": "Project not found."})

    def test_blocking_cost_policy_is_reported(self):
        policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project,
            limit_cost=5,
            actions="block_creation_of_new_resources",
        )
        before = self.counts()
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(self.counts(), before)
        self.assertFalse(data["can_submit"])
        failed = [c for c in data["checks"] if not c["passed"]]
        self.assertEqual([c["check"] for c in failed], ["cost_policies"])
        self.assertIn("prohibited", failed[0]["message"])

    def test_blocking_usage_policy_is_reported(self):
        policy = policy_factories.OfferingUsagePolicyFactory(
            scope=self.offering,
            apply_to_all=True,
            actions="block_creation_of_new_resources",
            has_fired=True,
        )
        with mock.patch.object(type(policy), "is_triggered", return_value=True):
            data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertFalse(data["can_submit"])
        self.assertIn(
            "prohibited", [c["message"] for c in data["checks"] if not c["passed"]][0]
        )

    def test_single_plan_is_picked(self):
        data = self.execute(
            self.fixture.owner,
            offering_uuid=self.single_plan_offering.uuid.hex,
            plan_uuid="",
        )["data"]
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(float(data["price"]["new"]), 7)

    def test_several_plans_need_plan_uuid(self):
        result = self.execute(self.fixture.owner, plan_uuid="")
        self.assertEqual(result["type"], "validation_error")
        self.assertIn(self.bigger_plan.uuid.hex, result["summary"])

    @mock.patch(PRICES_SHOWN, return_value=False)
    def test_price_left_out_when_concealed(self, _):
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertIsNone(data["price"])

    def test_setup_fee_is_reported_as_one_time_cost(self):
        self.one_time_component(self.plan, BillingTypes.ONE_TIME, 2)
        result = self.execute(self.fixture.owner)
        data = self.assert_success(self.tool, result)
        self.assertEqual(float(data["price"]["one_time_cost"]), 2)
        self.assertIn("One-time charge: 2", result["summary"])

    def test_no_one_time_cost_is_not_mentioned(self):
        result = self.execute(self.fixture.owner)
        self.assertEqual(float(result["data"]["price"]["one_time_cost"]), 0)
        self.assertNotIn("One-time", result["summary"])

    def test_summary_carries_no_names(self):
        result = self.execute(self.fixture.owner)
        for name in (self.offering.name, self.project.name, self.plan.name):
            self.assertNotIn(name, result["summary"])

    def test_matches_rest_create_per_role(self):
        url = marketplace_factories.OrderFactory.get_list_url()
        payload = {
            "project": structure_factories.ProjectFactory.get_url(self.project),
            "offering": marketplace_factories.OfferingFactory.get_public_url(
                self.offering
            ),
            "plan": marketplace_factories.PlanFactory.get_public_url(self.plan),
            "attributes": {"name": "new-vm"},
        }
        for blocked in (False, True):
            self.set_blocked(blocked)
            for role in ROLES:
                with self.subTest(role=role, blocked=blocked):
                    user = getattr(self.fixture, role)
                    result = self.execute(user)
                    previewed = (
                        result["type"] == "success" and result["data"]["can_submit"]
                    )
                    self.client.force_authenticate(user)
                    response = self.client.post(url, payload, format="json")
                    self.assertEqual(
                        previewed,
                        response.status_code == status.HTTP_201_CREATED,
                        (result, response.data),
                    )
                    marketplace_models.Order.objects.exclude(
                        resource=self.resource
                    ).delete()
                    marketplace_models.Resource.objects.exclude(
                        pk=self.resource.pk
                    ).delete()


class PreparePlanChangeTest(OrderPreviewBase):
    def setUp(self):
        super().setUp()
        self.tool = PreparePlanChangeTool()

    def execute(self, user, **arguments):
        arguments.setdefault("resource_uuid", self.resource.uuid.hex)
        arguments.setdefault("plan_uuid", self.bigger_plan.uuid.hex)
        return self.tool.execute(AccessContext(user), arguments)

    def test_price_difference_and_nothing_saved(self):
        before = self.counts()
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(self.counts(), before)
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(float(data["price"]["current"]), 10)
        self.assertEqual(float(data["price"]["new"]), 25)
        self.assertEqual(float(data["price"]["difference"]), 15)
        self.assertEqual(data["current_plan"]["uuid"], str(self.plan.uuid))
        self.assertEqual(data["dependents"], [])

    def test_resource_by_name(self):
        data = self.execute(
            self.fixture.owner, resource_uuid="", resource_name="DB-Server"
        )["data"]
        self.assertEqual(data["resource"]["uuid"], str(self.resource.uuid))

    def test_resource_not_ok_is_reported_as_rest_does(self):
        self.resource.state = ResourceStates.UPDATING
        self.resource.save()
        data = self.execute(self.fixture.owner)["data"]
        self.assertFalse(data["can_submit"])
        self.assertEqual(data["checks"][-1]["check"], "resource_state")
        self.assertIn("Valid states for operation", data["checks"][-1]["message"])

    def test_plan_of_another_offering(self):
        other = marketplace_factories.PlanFactory()
        result = self.execute(self.fixture.owner, plan_uuid=other.uuid.hex)
        self.assertEqual(result["type"], "error")

    def test_archived_plan_is_not_offered(self):
        self.bigger_plan.archived = True
        self.bigger_plan.save()
        result = self.execute(self.fixture.owner)
        self.assertEqual(result["type"], "error")

    def test_plan_of_another_organization_group_is_not_offered(self):
        group = structure_factories.OrganizationGroupFactory()
        self.bigger_plan.organization_groups.add(group)
        result = self.execute(self.fixture.owner)
        self.assertEqual(result["type"], "error")

    def test_no_price_when_the_plan_is_refused(self):
        self.bigger_plan.unit = "day"
        self.bigger_plan.save()
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertFalse(data["can_submit"])
        self.assertEqual(data["checks"][-1]["check"], "plan")
        self.assertIsNone(data["price"])

    def test_switch_price_is_reported_as_one_time_cost(self):
        self.one_time_component(self.bigger_plan, BillingTypes.ON_PLAN_SWITCH, 3)
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(float(data["price"]["one_time_cost"]), 3)

    def test_matches_rest_switch_plan_per_role(self):
        url = marketplace_factories.ResourceFactory.get_url(
            self.resource, "switch_plan"
        )
        payload = {
            "plan": marketplace_factories.PlanFactory.get_public_url(self.bigger_plan)
        }
        for role in ("owner", "admin", "manager", "member", "staff"):
            with self.subTest(role=role):
                user = getattr(self.fixture, role)
                result = self.execute(user)
                previewed = result["type"] == "success" and result["data"]["can_submit"]
                self.client.force_authenticate(user)
                response = self.client.post(url, payload)
                self.assertEqual(
                    previewed, response.status_code == status.HTTP_200_OK, result
                )
                marketplace_models.Order.objects.filter(resource=self.resource).delete()


class PrepareTerminationTest(OrderPreviewBase):
    def setUp(self):
        super().setUp()
        self.tool = PrepareTerminationTool()

    def execute(self, user, **arguments):
        arguments.setdefault("resource_uuid", self.resource.uuid.hex)
        return self.tool.execute(AccessContext(user), arguments)

    def test_owner_preview_creates_nothing(self):
        before = self.counts()
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(self.counts(), before)
        self.assertEqual(
            marketplace_models.Resource.objects.get(pk=self.resource.pk).state,
            ResourceStates.OK,
        )
        self.assertTrue(data["can_submit"], data["checks"])
        self.assertEqual(float(data["price"]["difference"]), -10)
        self.assertFalse(data["approval"]["consumer"]["required"])

    def test_dependents_are_listed(self):
        child = marketplace_factories.ResourceFactory(
            project=self.project,
            parent=self.resource,
            state=ResourceStates.OK,
            name="child",
        )
        # A resource of an offering built on this resource's backend object.
        scope = structure_factories.ProjectFactory()
        self.resource.scope = scope
        self.resource.save()
        runs_on = marketplace_factories.ResourceFactory(
            project=self.project,
            offering=marketplace_factories.OfferingFactory(scope=scope),
            state=ResourceStates.OK,
            name="instance",
        )
        marketplace_factories.ResourceFactory(
            parent=self.resource, state=ResourceStates.OK, name="hidden"
        )
        data = self.assert_success(self.tool, self.execute(self.fixture.owner))
        self.assertEqual(
            {(d["uuid"], d["relation"]) for d in data["dependents"]},
            {(str(child.uuid), "child"), (str(runs_on.uuid), "runs_on")},
        )
        self.assertEqual(data["dependents_total"], 2)

    def test_summary_names_no_dependents(self):
        marketplace_factories.ResourceFactory(
            project=self.project,
            parent=self.resource,
            state=ResourceStates.OK,
            name="child-with-a-name",
        )
        result = self.execute(self.fixture.owner)
        self.assertIn("1 resource(s) depend on it", result["summary"])
        self.assertNotIn("child-with-a-name", result["summary"])
        self.assertNotIn(self.resource.name, result["summary"])

    def reset(self, pending: bool, blocked: bool):
        marketplace_models.Order.objects.filter(resource=self.resource).delete()
        self.resource.state = (
            ResourceStates.TERMINATING if pending else ResourceStates.OK
        )
        self.resource.save()
        if pending:
            marketplace_factories.OrderFactory(
                resource=self.resource,
                project=self.project,
                offering=self.offering,
                type=OrderTypes.TERMINATE,
                state=OrderStates.PENDING_CONSUMER,
            )
        self.set_blocked(blocked)

    def test_matches_rest_terminate_per_role(self):
        url = marketplace_factories.ResourceFactory.get_url(self.resource, "terminate")
        for pending in (False, True):
            for blocked in (False, True):
                for role in ROLES:
                    with self.subTest(role=role, pending=pending, blocked=blocked):
                        user = getattr(self.fixture, role)
                        self.reset(pending, blocked)
                        result = self.execute(user)
                        previewed = (
                            result["type"] == "success" and result["data"]["can_submit"]
                        )
                        self.reset(pending, blocked)
                        self.client.force_authenticate(user)
                        response = self.client.post(url, {}, format="json")
                        self.assertEqual(
                            previewed,
                            response.status_code == status.HTTP_200_OK,
                            (result, response.data),
                        )

    def test_member_without_terminate_is_refused(self):
        result = self.execute(self.fixture.member)
        self.assertEqual(result["type"], "error", result)

    def test_pending_order_approved_by_owner(self):
        pending = marketplace_factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.offering,
            type=OrderTypes.TERMINATE,
            state=OrderStates.PENDING_CONSUMER,
        )
        self.resource.state = ResourceStates.TERMINATING
        self.resource.save()
        owner_data = self.execute(self.fixture.owner)["data"]
        self.assertTrue(owner_data["can_submit"], owner_data["checks"])
        self.assertEqual(owner_data["pending_order_uuid"], pending.uuid.hex)
        admin_data = self.execute(self.fixture.admin)["data"]
        self.assertFalse(admin_data["can_submit"])
        self.assertEqual(
            admin_data["checks"][-1]["message"],
            "Pending order for resource already exists.",
        )
