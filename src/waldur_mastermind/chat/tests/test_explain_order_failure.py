from datetime import timedelta

from django.contrib.contenttypes.models import ContentType
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.core.tests.helpers import present
from waldur_core.permissions import utils as permission_utils
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, GlobalRole, ProjectRole
from waldur_core.permissions.models import Role
from waldur_core.structure.models import AccessSubnet, Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import CustomerFixture, ProjectFixture
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.explain_order_failure import (
    ExplainOrderFailureTool,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import (
    END_USER_TOOLS,
    STAFF_TOOLS,
    SUPPORT_TOOLS,
)
from waldur_mastermind.marketplace.enums import OfferingStates, OrderStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

ROLES = ("owner", "member", "user", "global_support", "staff")
ERROR = "Quota exceeded on backend"
TRACEBACK = "Traceback (most recent call last): zqsecretframe"


class ExplainOrderFailureBase(APITestCase):
    def setUp(self):
        self.tool = ExplainOrderFailureTool()
        self.fixture = ProjectFixture()
        self.provider = CustomerFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider.customer, state=OfferingStates.ACTIVE
        )
        self.order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.ERRED,
            error_message=ERROR,
            error_traceback=TRACEBACK,
        )
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        CustomerRole.OWNER.add_permission(PermissionEnum.VIEW_CUSTOMER_TEAM)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_ORDERS)
        ProjectRole.MANAGER.add_permission(PermissionEnum.APPROVE_ORDER)

    def _order_reader(self, customer):
        """A user whose only role on ``customer`` lists orders: no team view."""
        role, _ = Role.objects.get_or_create(
            name="TEST.ORDER_READER",
            content_type=ContentType.objects.get_for_model(Customer),
        )
        role.add_permission(PermissionEnum.LIST_ORDERS)
        user = structure_factories.UserFactory()
        customer.add_user(user, role)
        return user

    def _execute(self, user, order=None):
        order = order or self.order
        return self.tool.execute(AccessContext(user), {"order_uuid": order.uuid.hex})

    def _other_customer_order(self, **kwargs):
        other = ProjectFixture()
        defaults = {"state": OrderStates.ERRED, "error_message": ERROR}
        defaults.update(kwargs)
        return marketplace_factories.OrderFactory(
            project=other.project, offering=self.offering, **defaults
        )


class ExplainOrderFailureAccessTest(ExplainOrderFailureBase):
    def test_registered_in_account_category_and_role_sets(self):
        definition = present(
            tool_registry.get(ToolName.EXPLAIN_ORDER_FAILURE)
        ).definition
        self.assertEqual(definition.category, ToolCategory.ACCOUNT)
        self.assertTrue(definition.mcp_exposed)
        self.assertTrue(definition.read_only)
        for tool_set in (END_USER_TOOLS, SUPPORT_TOOLS, STAFF_TOOLS):
            self.assertIn(ToolName.EXPLAIN_ORDER_FAILURE, tool_set)

    def test_visibility_matches_rest_retrieve(self):
        users = {role: getattr(self.fixture, role) for role in ROLES}
        users["offering owner"] = self.provider.owner
        for role, user in users.items():
            with self.subTest(role=role):
                self.client.force_authenticate(user)
                response = self.client.get(
                    marketplace_factories.OrderFactory.get_url(self.order)
                )
                rest_visible = response.status_code == status.HTTP_200_OK
                self.assertEqual(self._execute(user)["type"] == "success", rest_visible)

    def test_hidden_order_is_not_found(self):
        result = self._execute(self.fixture.user)
        self.assertEqual(result["type"], "error")
        self.assertEqual(result["summary"], "Order not found or not visible to you.")

    def test_traceback_follows_rest(self):
        users = {
            "owner": self.fixture.owner,
            "offering owner": self.provider.owner,
            "global_support": self.fixture.global_support,
            "staff": self.fixture.staff,
        }
        for role, user in users.items():
            with self.subTest(role=role):
                self.client.force_authenticate(user)
                rest = self.client.get(
                    marketplace_factories.OrderFactory.get_url(self.order)
                ).data
                result = self._execute(user)
                assert_matches_output_schema(self.tool, result)
                traceback = result["data"]["order"]["error_traceback"]
                if "error_traceback" in rest:
                    self.assertEqual(traceback, TRACEBACK)
                else:
                    self.assertIsNone(traceback)
                    self.assertNotIn("zqsecretframe", str(result))
                self.assertEqual(result["data"]["order"]["error_message"], ERROR)

    def test_requires_valid_uuid(self):
        for arguments in ({}, {"order_uuid": "nope"}, {"order_uuid": 5}):
            with self.subTest(arguments=arguments):
                result = self.tool.execute(AccessContext(self.fixture.staff), arguments)
                self.assertEqual(result["type"], "validation_error")


class ExplainOrderFailureWaitingTest(ExplainOrderFailureBase):
    def test_pending_consumer_names_approvers_to_their_organization(self):
        self.order.state = OrderStates.PENDING_CONSUMER
        self.order.save()
        owner = self.fixture.owner
        result = self._execute(owner)
        assert_matches_output_schema(self.tool, result)
        data = result["data"]
        self.assertEqual(data["diagnosis"], "awaiting_consumer_approval")
        self.assertEqual(data["waiting"]["since_field"], "created")
        waiting_on = data["waiting_on"]
        self.assertEqual(waiting_on["party"], "consumer")
        self.assertEqual(waiting_on["organization"]["name"], self.fixture.customer.name)
        self.assertIn(CustomerRole.OWNER.name, waiting_on["roles"])
        self.assertGreaterEqual(waiting_on["approver_count"], 1)
        self.assertIn(
            str(owner.uuid), {person["uuid"] for person in waiting_on["approvers"]}
        )

    def test_names_follow_rest_team_view(self):
        self.order.state = OrderStates.PENDING_CONSUMER
        self.order.save()
        owner = self.fixture.owner
        reader = self._order_reader(self.fixture.customer)
        result = self._execute(reader)
        assert_matches_output_schema(self.tool, result)
        waiting_on = result["data"]["waiting_on"]
        self.assertIsNone(waiting_on["approvers"])
        self.assertGreaterEqual(waiting_on["approver_count"], 1)
        self.assertNotIn(owner.full_name, str(result))
        # REST agrees: the reader may not list the organization's team.
        self.client.force_authenticate(reader)
        response = self.client.get(
            structure_factories.CustomerFactory.get_url(
                self.fixture.customer, "list_users"
            )
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_platform_wide_approvers_are_counted_not_named(self):
        self.order.state = OrderStates.PENDING_CONSUMER
        self.order.save()
        owner = self.fixture.owner
        platform = structure_factories.UserFactory(full_name="Zq Platform Approver")
        role = GlobalRole.get("GLOBAL.SUPPORT")
        role.add_permission(PermissionEnum.APPROVE_ORDER)
        permission_utils.grant_global_role(platform, role)
        result = self._execute(owner)
        assert_matches_output_schema(self.tool, result)
        waiting_on = result["data"]["waiting_on"]
        named = {person["uuid"] for person in waiting_on["approvers"]}
        self.assertIn(str(owner.uuid), named)
        self.assertNotIn(str(platform.uuid), named)
        self.assertNotIn("Zq Platform Approver", str(result))
        # No REST endpoint tells an owner how many hold a platform-wide role.
        self.assertIsNone(waiting_on["platform_approver_count"])
        self.assertNotIn(GlobalRole.get("GLOBAL.SUPPORT").name, waiting_on["roles"])
        for user in (self.fixture.staff, self.fixture.global_support):
            with self.subTest(user=user):
                waiting_on = self._execute(user)["data"]["waiting_on"]
                self.assertEqual(waiting_on["platform_approver_count"], 1)

    def test_provider_names_hidden_from_provider_member_without_team_view(self):
        self.order.state = OrderStates.PENDING_PROVIDER
        self.order.save()
        provider_owner = self.provider.owner
        reader = self._order_reader(self.provider.customer)
        result = self._execute(reader)
        self.assertEqual(result["type"], "success", result)
        waiting_on = result["data"]["waiting_on"]
        self.assertEqual(waiting_on["party"], "provider")
        self.assertIsNone(waiting_on["approvers"])
        self.assertNotIn(provider_owner.full_name, str(result))

    def test_pending_provider_names_approvers_to_provider_only(self):
        self.order.state = OrderStates.PENDING_PROVIDER
        self.order.consumer_reviewed_at = timezone.now() - timedelta(hours=3)
        self.order.save()
        provider_owner = self.provider.owner
        consumer = self._execute(self.fixture.owner)["data"]
        self.assertEqual(consumer["diagnosis"], "awaiting_provider_approval")
        self.assertEqual(consumer["waiting"]["since_field"], "consumer_reviewed_at")
        self.assertGreaterEqual(consumer["waiting"]["seconds"], 3 * 3600)
        self.assertEqual(consumer["waiting_on"]["party"], "provider")
        self.assertIsNone(consumer["waiting_on"]["approvers"])
        self.assertNotIn(provider_owner.full_name, str(consumer))

        for user in (provider_owner, self.fixture.staff):
            with self.subTest(user=user):
                provider = self._execute(user)["data"]
                self.assertIn(
                    str(provider_owner.uuid),
                    {p["uuid"] for p in provider["waiting_on"]["approvers"]},
                )

    def test_pending_start_date(self):
        start = (timezone.now() + timedelta(days=5)).date()
        self.order.state = OrderStates.PENDING_START_DATE
        self.order.start_date = start
        self.order.save()
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        self.assertEqual(result["data"]["diagnosis"], "awaiting_date")
        self.assertEqual(result["data"]["waiting_on"]["date"], start.isoformat())

    def _set_modified(self, order, when):
        # save() stamps modified with now.
        type(order).objects.filter(pk=order.pk).update(modified=when)

    def test_executing_is_in_progress_until_stuck(self):
        self.order.state = OrderStates.EXECUTING
        self.order.error_message = ""
        self.order.save()
        # Placed days ago and reviewed long ago, as an order that waited for
        # its start date: executing since its last change, not since then.
        type(self.order).objects.filter(pk=self.order.pk).update(
            created=timezone.now() - timedelta(days=3),
            provider_reviewed_at=timezone.now() - timedelta(days=3),
        )
        self.order.refresh_from_db()
        data = self._execute(self.fixture.owner)["data"]
        self.assertEqual(data["waiting"]["since_field"], "modified")
        self.assertEqual(data["diagnosis"], "in_progress")
        self.assertFalse(data["waiting"]["stuck"])

        self._set_modified(self.order, timezone.now() - timedelta(hours=2))
        data = self._execute(self.fixture.owner)["data"]
        self.assertTrue(data["waiting"]["stuck"])
        # The only organization on the offering: nothing to compare with.
        self.assertEqual(data["diagnosis"], "undetermined")


class ExplainOrderFailureOfferingHealthTest(ExplainOrderFailureBase):
    """With enough organizations ordering from the offering, counts carry no
    identity and every caller gets them."""

    def setUp(self):
        super().setUp()
        # Two more organizations with healthy orders: three in all.
        for _ in range(2):
            self._other_customer_order(state=OrderStates.DONE, error_message="")

    def test_isolated_failure_when_offering_is_healthy(self):
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        health = result["data"]["offering_health"]
        self.assertIsNone(health["counts_withheld_reason"])
        self.assertEqual(health["other_orders"], 2)
        self.assertEqual(health["erred"], 0)
        self.assertEqual(health["other_organizations_affected"], 0)
        self.assertEqual(result["data"]["diagnosis"], "isolated_failure")

    def test_other_organizations_failing_points_at_provider(self):
        other = self._other_customer_order()
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        health = result["data"]["offering_health"]
        self.assertEqual(health["erred"], 1)
        self.assertEqual(health["same_error"], 1)
        self.assertEqual(health["other_organizations_affected"], 1)
        self.assertEqual(result["data"]["diagnosis"], "provider_side_likely")
        # Counts only: the consumer does not see the other organization's order.
        self.assertEqual(health["samples"], [])
        self.assertNotIn(other.uuid.hex, str(result))
        self.assertNotIn(other.project.name, str(result))
        self.assertNotIn(other.project.customer.name, str(result))

    def test_samples_come_from_orders_the_caller_sees(self):
        other = self._other_customer_order()
        for user in (self.fixture.staff, self.provider.owner):
            with self.subTest(user=user):
                self.client.force_authenticate(user)
                rest_visible = (
                    self.client.get(
                        marketplace_factories.OrderFactory.get_url(other)
                    ).status_code
                    == status.HTTP_200_OK
                )
                samples = self._execute(user)["data"]["offering_health"]["samples"]
                self.assertEqual(
                    other.uuid.hex in {s["uuid"] for s in samples}, rest_visible
                )

    def test_own_failures_are_counted_separately(self):
        marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.ERRED,
            error_message="other",
        )
        data = self._execute(self.fixture.owner)["data"]
        health = data["offering_health"]
        self.assertEqual(health["own_organization_failures"], 1)
        self.assertEqual(health["other_organizations_affected"], 0)
        self.assertEqual(len(health["samples"]), 1)
        self.assertEqual(data["diagnosis"], "isolated_failure")

    def test_old_orders_are_ignored(self):
        other = self._other_customer_order()
        other.created = timezone.now() - timedelta(days=30)
        other.save()
        data = self._execute(self.fixture.owner)["data"]
        self.assertEqual(data["offering_health"]["other_orders"], 2)
        self.assertEqual(data["offering_health"]["erred"], 0)

    def test_inactive_offering_points_at_provider(self):
        self.offering.state = OfferingStates.PAUSED
        self.offering.save()
        data = self._execute(self.fixture.owner)["data"]
        self.assertEqual(data["offering"]["state"], "Paused")
        self.assertEqual(data["diagnosis"], "provider_side_likely")


class ExplainOrderFailureFewOrganizationsTest(ExplainOrderFailureBase):
    """With fewer than three organizations ordering from the offering, a count
    of other organizations' orders points at one of them, so only staff,
    support and the offering's admins get it."""

    CROSS_ORGANIZATION = (
        "other_organization_failures",
        "other_orders",
        "erred",
        "stuck_executing",
        "same_error",
        "other_organizations_affected",
    )

    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        # One other organization: two in all.
        self.other = self._other_customer_order()

    def test_consumer_gets_no_cross_organization_counts(self):
        result = self._execute(self.fixture.owner)
        assert_matches_output_schema(self.tool, result)
        health = result["data"]["offering_health"]
        for key in self.CROSS_ORGANIZATION:
            self.assertIsNone(health[key], key)
        self.assertIn("Fewer than 2 organizations", health["counts_withheld_reason"])
        self.assertEqual(health["own_organization_failures"], 0)
        self.assertEqual(result["data"]["diagnosis"], "undetermined")

    def test_diagnosis_does_not_depend_on_the_other_organization(self):
        failing = self._execute(self.fixture.owner)
        self.other.state = OrderStates.DONE
        self.other.error_message = ""
        self.other.save()
        healthy = self._execute(self.fixture.owner)
        for key in ("diagnosis", "hints", "offering_health"):
            self.assertEqual(failing["data"][key], healthy["data"][key], key)
        self.assertEqual(failing["summary"], healthy["summary"])

    def test_inactive_offering_still_points_at_provider(self):
        self.offering.state = OfferingStates.PAUSED
        self.offering.save()
        data = self._execute(self.fixture.owner)["data"]
        self.assertIsNotNone(data["offering_health"]["counts_withheld_reason"])
        self.assertEqual(data["diagnosis"], "provider_side_likely")

    def test_own_failures_are_still_counted(self):
        marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.ERRED,
        )
        health = self._execute(self.fixture.owner)["data"]["offering_health"]
        self.assertEqual(health["own_organization_failures"], 1)
        self.assertIsNone(health["other_organizations_affected"])

    def test_staff_support_and_offering_admins_get_the_counts(self):
        users = {
            "staff": self.fixture.staff,
            "global_support": self.fixture.global_support,
            "offering owner": self.provider.owner,
        }
        for role, user in users.items():
            with self.subTest(role=role):
                result = self._execute(user)
                assert_matches_output_schema(self.tool, result)
                health = result["data"]["offering_health"]
                self.assertIsNone(health["counts_withheld_reason"])
                self.assertEqual(health["erred"], 1)
                self.assertEqual(health["other_organizations_affected"], 1)
                self.assertEqual(result["data"]["diagnosis"], "provider_side_likely")

    def test_organizations_the_caller_belongs_to_do_not_count(self):
        """An owner of A and B, with orders from A, B and C, would otherwise
        learn about C alone."""
        second = CustomerFixture()
        second.customer.add_user(self.fixture.owner, CustomerRole.OWNER)
        project = structure_factories.ProjectFactory(customer=second.customer)
        marketplace_factories.OrderFactory(
            project=project, offering=self.offering, state=OrderStates.DONE
        )
        health = self._execute(self.fixture.owner)["data"]["offering_health"]
        self.assertIsNotNone(health["counts_withheld_reason"])
        self.assertIsNone(health["other_organizations_affected"])

        # A second unrelated organization: the counts no longer single one out.
        self._other_customer_order(state=OrderStates.DONE, error_message="")
        health = self._execute(self.fixture.owner)["data"]["offering_health"]
        self.assertIsNone(health["counts_withheld_reason"])
        self.assertEqual(health["other_organizations_affected"], 1)
        self.assertEqual(health["other_organization_failures"], 1)


class ExplainOrderFailureTracebackTest(ExplainOrderFailureBase):
    def test_long_traceback_is_cut_to_its_tail(self):
        self.order.error_traceback = (
            "head-frame\n" + "x" * 5000 + "\nValueError: zqtail"
        )
        self.order.save()
        result = self._execute(self.fixture.staff)
        assert_matches_output_schema(self.tool, result)
        order = result["data"]["order"]
        self.assertTrue(order["error_traceback_truncated"])
        self.assertEqual(len(order["error_traceback"]), 2000)
        self.assertTrue(order["error_traceback"].endswith("ValueError: zqtail"))
        self.assertNotIn("head-frame", order["error_traceback"])

    def test_short_traceback_is_whole(self):
        order = self._execute(self.fixture.staff)["data"]["order"]
        self.assertEqual(order["error_traceback"], TRACEBACK)
        self.assertFalse(order["error_traceback_truncated"])


class ExplainOrderFailureProjectMemberTest(ExplainOrderFailureBase):
    def test_own_failures_count_only_visible_orders(self):
        """A project member doesn't learn about the organization's other
        projects."""
        ProjectRole.ADMIN.add_permission(PermissionEnum.LIST_ORDERS)
        sibling = structure_factories.ProjectFactory(customer=self.fixture.customer)
        marketplace_factories.OrderFactory(
            project=sibling, offering=self.offering, state=OrderStates.ERRED
        )
        admin = self.fixture.admin
        self.assertEqual(
            self._execute(admin)["data"]["offering_health"][
                "own_organization_failures"
            ],
            0,
        )
        self.assertEqual(
            self._execute(self.fixture.owner)["data"]["offering_health"][
                "own_organization_failures"
            ],
            1,
        )


ALLOWED_IP = "100.100.100.100"
DENIED_IP = "203.0.113.7"


class ExplainOrderFailureApproverNetworkTest(ExplainOrderFailureBase):
    """Names follow REST's team listing, which hides an organization that
    limits portal access to networks the caller is outside of."""

    def _restrict(self, customer):
        AccessSubnet.objects.create(
            customer=customer, inet=f"{ALLOWED_IP}/32", applies_to_portal=True
        )

    def _names(self, user, ip):
        result = self.tool.execute(
            AccessContext(user, client_ip=ip), {"order_uuid": self.order.uuid.hex}
        )
        self.assertEqual(result["type"], "success", result)
        return result["data"]["waiting_on"]["approvers"]

    def _rest_lists_team(self, user, customer, ip):
        self.client.force_authenticate(user)
        response = self.client.get(
            structure_factories.CustomerFactory.get_url(customer, "list_users"),
            HTTP_X_FORWARDED_FOR=ip,
        )
        return response.status_code == status.HTTP_200_OK

    def test_provider_side(self):
        self.order.state = OrderStates.PENDING_PROVIDER
        self.order.save()
        owner = self.provider.owner
        self._restrict(self.provider.customer)
        for ip, shown in ((DENIED_IP, False), (ALLOWED_IP, True)):
            with self.subTest(ip=ip):
                self.assertEqual(
                    self._rest_lists_team(owner, self.provider.customer, ip), shown
                )
                names = self._names(owner, ip)
                self.assertEqual(names is not None, shown)

    def test_consumer_side_reached_through_the_provider(self):
        """The consumer's owner also owns the provider, so the order stays
        visible through the provider path from any address."""
        self.order.state = OrderStates.PENDING_CONSUMER
        self.order.save()
        owner = self.fixture.owner
        self.provider.customer.add_user(owner, CustomerRole.OWNER)
        self._restrict(self.fixture.customer)
        for ip, shown in ((DENIED_IP, False), (ALLOWED_IP, True)):
            with self.subTest(ip=ip):
                self.assertEqual(
                    self._rest_lists_team(owner, self.fixture.customer, ip), shown
                )
                names = self._names(owner, ip)
                self.assertEqual(names is not None, shown)
