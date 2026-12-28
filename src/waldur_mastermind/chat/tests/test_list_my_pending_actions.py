import datetime
from unittest import mock
from uuid import UUID

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import ReviewStates
from waldur_core.core.models import Feature
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.tests.test_pat_list_filtering import (
    _auth_header,
    _create_pat,
)
from waldur_core.permissions.utils import add_user
from waldur_core.structure.models import AccessSubnet
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import CustomerFixture, ProjectFixture
from waldur_core.users.tests.factories import (
    CustomerGroupInvitationFactory,
    PermissionRequestFactory,
    ProjectGroupInvitationFactory,
)
from waldur_mastermind.chat.enums import PendingActionKinds
from waldur_mastermind.chat.tests.test_tool_request_rules import ASSISTANT_FOR_ALL
from waldur_mastermind.chat.tests.utils import assert_matches_output_schema
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account import list_my_pending_actions
from waldur_mastermind.chat.tools.account.list_my_pending_actions import (
    ListMyPendingActionsTool,
)
from waldur_mastermind.chat.tools.base import MAX_LIST_RESULTS
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.chat.tools.tool_sets import (
    END_USER_TOOLS,
    STAFF_TOOLS,
    SUPPORT_TOOLS,
)
from waldur_mastermind.invoices.models import Invoice
from waldur_mastermind.invoices.tests.factories import InvoiceFactory
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.models import AccessSubnetOfferingScope
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal import my_tasks
from waldur_mastermind.proposal.tests import factories as proposal_factories


class PendingActionsTestBase(APITestCase):
    def setUp(self):
        self.tool = ListMyPendingActionsTool()
        self.fixture = ProjectFixture()
        # CI builds the schema without permissions.yaml, so roles start bare.
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_CUSTOMER_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_PROJECT_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_CUSTOMER_PERMISSION)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_ORDERS)

    def run_tool(self, user, **arguments):
        result = self.tool.execute(AccessContext(user), arguments)
        self.assertEqual(result["type"], "success", result)
        assert_matches_output_schema(self.tool, result)
        return result

    def uuids(self, user, kind, **arguments):
        result = self.run_tool(user, kinds=[kind], **arguments)
        return {
            item["uuid"] for item in result["data"]["items"] if item["kind"] == kind
        }


class RegistrationTest(PendingActionsTestBase):
    def test_registered_read_only_and_exposed_in_account_category(self):
        definition = present(
            tool_registry.get(ToolName.LIST_MY_PENDING_ACTIONS)
        ).definition
        self.assertEqual(definition.category, ToolCategory.ACCOUNT)
        self.assertTrue(definition.read_only)
        self.assertTrue(definition.mcp_exposed)
        for tool_set in (END_USER_TOOLS, SUPPORT_TOOLS, STAFF_TOOLS):
            self.assertIn(ToolName.LIST_MY_PENDING_ACTIONS, tool_set)

    def test_user_without_roles_has_nothing_waiting(self):
        result = self.run_tool(self.fixture.user)
        self.assertEqual(result["data"]["total"], 0)
        self.assertEqual(result["data"]["items"], [])
        self.assertEqual(
            result["data"]["counts"], dict.fromkeys(PendingActionKinds.values, 0)
        )
        self.assertEqual(result["summary"], "Nothing is waiting on you.")

    def test_unknown_kind_is_refused(self):
        result = self.tool.execute(
            AccessContext(self.fixture.owner), {"kinds": ["coffee"]}
        )
        self.assertEqual(result["type"], "validation_error")
        self.assertIn("coffee", result["summary"])

    def test_window_out_of_range_is_refused(self):
        for days in (0, 366, "30", True):
            with self.subTest(days=days):
                result = self.tool.execute(
                    AccessContext(self.fixture.owner),
                    {"expiring_within_days": days},
                )
                self.assertEqual(result["type"], "validation_error")


class OrdersTest(PendingActionsTestBase):
    def setUp(self):
        super().setUp()
        self.provider = CustomerFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider.customer
        )
        self.consumer_order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.PENDING_CONSUMER,
        )
        self.provider_order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            state=OrderStates.PENDING_PROVIDER,
        )
        # Waiting on someone else entirely.
        marketplace_factories.OrderFactory(state=OrderStates.PENDING_CONSUMER)
        marketplace_factories.OrderFactory(state=OrderStates.PENDING_PROVIDER)
        marketplace_factories.OrderFactory(
            project=self.fixture.project, state=OrderStates.DONE
        )

    def rest_uuids(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(
            marketplace_factories.OrderFactory.get_list_url(),
            {"page_size": 100, **params},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {UUID(str(o["uuid"])).hex for o in response.data}

    def test_orders_match_the_pending_confirmations_drawer(self):
        # The project manager approves orders too; admin and member do not.
        ProjectRole.MANAGER.add_permission(PermissionEnum.APPROVE_ORDER)
        consumer = {self.consumer_order.uuid.hex}
        provider = {self.provider_order.uuid.hex}
        expected = {
            "owner": (consumer, set()),
            "admin": (set(), set()),
            "manager": (consumer, set()),
            "member": (set(), set()),
            "provider owner": (set(), provider),
        }
        users = {
            "owner": self.fixture.owner,
            "admin": self.fixture.admin,
            "manager": self.fixture.manager,
            "member": self.fixture.member,
            "provider owner": self.provider.owner,
        }
        for role, user in users.items():
            with self.subTest(role=role):
                as_consumer = self.uuids(user, "consumer_order")
                as_provider = self.uuids(user, "provider_order")
                self.assertEqual(
                    as_consumer, self.rest_uuids(user, can_approve_as_consumer=True)
                )
                self.assertEqual(
                    as_provider, self.rest_uuids(user, can_approve_as_provider=True)
                )
                self.assertEqual((as_consumer, as_provider), expected[role])

    def test_owner_approves_the_consumer_order_and_provider_the_provider_one(self):
        self.assertEqual(
            self.uuids(self.fixture.owner, "consumer_order"),
            {self.consumer_order.uuid.hex},
        )
        self.assertEqual(self.uuids(self.fixture.owner, "provider_order"), set())
        self.assertEqual(
            self.uuids(self.provider.owner, "provider_order"),
            {self.provider_order.uuid.hex},
        )
        self.assertEqual(self.uuids(self.provider.owner, "consumer_order"), set())

    def test_staff_without_roles_get_no_orders_the_drawer_would_show(self):
        staff = self.fixture.staff
        self.assertTrue(self.rest_uuids(staff, can_approve_as_consumer=True))
        self.assertTrue(self.rest_uuids(staff, can_approve_as_provider=True))
        self.assertEqual(self.uuids(staff, "consumer_order"), set())
        self.assertEqual(self.uuids(staff, "provider_order"), set())

    def test_support_without_roles_get_no_orders(self):
        support = structure_factories.UserFactory(is_support=True)
        self.assertEqual(self.uuids(support, "consumer_order"), set())
        self.assertEqual(self.uuids(support, "provider_order"), set())

    def test_staff_owner_gets_the_orders_of_their_own_organization(self):
        staff = self.fixture.staff
        self.fixture.customer.add_user(staff, CustomerRole.OWNER)
        self.assertEqual(
            self.uuids(staff, "consumer_order"), {self.consumer_order.uuid.hex}
        )

    def test_project_member_without_approval_sees_no_orders(self):
        self.assertEqual(self.uuids(self.fixture.member, "consumer_order"), set())

    def test_names_go_in_their_own_fields(self):
        result = self.run_tool(self.fixture.owner, kinds=["consumer_order"])
        (item,) = result["data"]["items"]
        order = self.consumer_order
        self.assertEqual(item["summary"], "Approve a Create order as the consumer.")
        self.assertEqual(item["offering_name"], self.offering.name)
        self.assertEqual(item["resource_name"], order.resource.name)
        self.assertEqual(item["person_name"], present(order.created_by).full_name)
        self.assertEqual(item["project_name"], self.fixture.project.name)
        self.assertEqual(item["project_uuid"], self.fixture.project.uuid.hex)
        self.assertEqual(item["organization_uuid"], self.fixture.customer.uuid.hex)

    def test_conceal_features_hide_the_order_kinds(self):
        Feature.objects.update_or_create(
            key="marketplace.conceal_pending_consumer_orders",
            defaults={"value": True},
        )
        Feature.objects.update_or_create(
            key="marketplace.conceal_pending_provider_orders",
            defaults={"value": True},
        )
        self.assertEqual(self.uuids(self.fixture.owner, "consumer_order"), set())
        self.assertEqual(self.uuids(self.provider.owner, "provider_order"), set())
        result = self.run_tool(self.fixture.owner)
        self.assertEqual(
            result["data"]["omitted_kinds"],
            [
                {"kind": "consumer_order", "reason": "concealed"},
                {"kind": "provider_order", "reason": "concealed"},
            ],
        )
        self.assertIn("Not checked in full", result["summary"])

    def test_counts_stay_exact_when_the_list_is_cut(self):
        for _ in range(MAX_LIST_RESULTS):
            marketplace_factories.OrderFactory(
                project=self.fixture.project,
                offering=self.offering,
                state=OrderStates.PENDING_CONSUMER,
            )
        result = self.run_tool(self.fixture.owner)
        data = result["data"]
        self.assertEqual(data["counts"]["consumer_order"], MAX_LIST_RESULTS + 1)
        self.assertEqual(data["total"], MAX_LIST_RESULTS + 1)
        self.assertEqual(len(data["items"]), MAX_LIST_RESULTS)
        self.assertTrue(data["_truncated"])
        self.assertEqual(data["_total_count"], MAX_LIST_RESULTS + 1)

    def test_query_count_does_not_grow_with_the_items(self):
        def queries():
            with CaptureQueriesContext(connection) as context:
                self.run_tool(self.fixture.owner)
            return len(context.captured_queries)

        tasks = []
        patcher = mock.patch.object(
            list_my_pending_actions.my_tasks, "tasks_of", return_value=tasks
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVOICES)
        months_back = iter(range(2, 100))

        def add_items(count):
            for _ in range(count):
                proposal = proposal_factories.ProposalFactory()
                tasks.append(
                    my_tasks.Task(
                        key=proposal.uuid.hex,
                        needed=my_tasks.Needs.REVIEW,
                        target=my_tasks.Targets.REVIEW,
                        proposal=proposal,
                    )
                )
                when = timezone.now().date() - datetime.timedelta(
                    days=31 * next(months_back)
                )
                InvoiceFactory(
                    customer=self.fixture.customer,
                    state=Invoice.States.CREATED,
                    invoice_date=when,
                    year=when.year,
                    month=when.month,
                )
                marketplace_factories.OrderFactory(
                    project=self.fixture.project,
                    offering=self.offering,
                    state=OrderStates.PENDING_CONSUMER,
                )
                add_user(
                    self.fixture.project,
                    structure_factories.UserFactory(),
                    ProjectRole.MEMBER,
                    expiration_time=timezone.now() + datetime.timedelta(days=3),
                )
                PermissionRequestFactory(
                    invitation=CustomerGroupInvitationFactory(
                        scope=self.fixture.customer
                    ),
                    state=ReviewStates.PENDING,
                )

        add_items(1)
        # The first call fills per-process caches (content types and such).
        queries()
        before = queries()
        add_items(5)
        result = self.run_tool(self.fixture.owner)
        counts = result["data"]["counts"]
        # setUp placed one consumer order already.
        self.assertEqual(counts["consumer_order"], 7)
        for kind in (
            "join_request",
            "proposal_task",
            "expiring_role",
            "overdue_invoice",
        ):
            self.assertEqual(counts[kind], 6, kind)
        self.assertEqual(queries(), before)


class JoinRequestsTest(PendingActionsTestBase):
    def setUp(self):
        super().setUp()
        self.invitation = CustomerGroupInvitationFactory(scope=self.fixture.customer)
        self.request = PermissionRequestFactory(
            invitation=self.invitation, state=ReviewStates.PENDING
        )
        PermissionRequestFactory(
            invitation=self.invitation, state=ReviewStates.APPROVED
        )
        PermissionRequestFactory(state=ReviewStates.PENDING)

    def test_owner_sees_the_pending_request_of_their_organization(self):
        self.assertEqual(
            self.uuids(self.fixture.owner, "join_request"), {self.request.uuid.hex}
        )

    def test_names_go_in_their_own_fields(self):
        result = self.run_tool(self.fixture.owner, kinds=["join_request"])
        (item,) = result["data"]["items"]
        self.assertEqual(item["summary"], "Review a request to join the organization.")
        self.assertEqual(item["person_name"], self.request.created_by.full_name)
        self.assertEqual(item["role_name"], self.invitation.role.description)
        self.assertEqual(item["organization_name"], self.fixture.customer.name)

    def test_owner_sees_a_request_to_join_a_project(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        request = PermissionRequestFactory(
            invitation=ProjectGroupInvitationFactory(scope=self.fixture.project),
            state=ReviewStates.PENDING,
        )
        result = self.run_tool(self.fixture.owner, kinds=["join_request"])
        (item,) = [i for i in result["data"]["items"] if i["uuid"] == request.uuid.hex]
        self.assertEqual(item["summary"], "Review a request to join the project.")
        self.assertEqual(item["project_uuid"], self.fixture.project.uuid.hex)
        self.assertEqual(result["data"]["counts"]["join_request"], 2)

    def test_project_member_sees_no_requests(self):
        self.assertEqual(self.uuids(self.fixture.member, "join_request"), set())


class ExpiringRolesTest(PendingActionsTestBase):
    def setUp(self):
        super().setUp()
        now = timezone.now()
        self.soon = add_user(
            self.fixture.project,
            structure_factories.UserFactory(),
            ProjectRole.MEMBER,
            expiration_time=now + datetime.timedelta(days=10),
        )
        self.later = add_user(
            self.fixture.project,
            structure_factories.UserFactory(),
            ProjectRole.MEMBER,
            expiration_time=now + datetime.timedelta(days=60),
        )
        self.customer_role = add_user(
            self.fixture.customer,
            structure_factories.UserFactory(),
            CustomerRole.SUPPORT,
            expiration_time=now + datetime.timedelta(days=5),
        )
        # A role in an organization the owner does not manage.
        add_user(
            structure_factories.ProjectFactory(),
            structure_factories.UserFactory(),
            ProjectRole.MEMBER,
            expiration_time=now + datetime.timedelta(days=10),
        )

    def test_owner_sees_roles_ending_within_the_window(self):
        self.assertEqual(
            self.uuids(self.fixture.owner, "expiring_role"),
            {self.soon.uuid.hex, self.customer_role.uuid.hex},
        )

    def test_window_widens_with_the_argument(self):
        self.assertEqual(
            self.uuids(self.fixture.owner, "expiring_role", expiring_within_days=90),
            {self.soon.uuid.hex, self.later.uuid.hex, self.customer_role.uuid.hex},
        )

    def test_project_member_without_team_permission_sees_none(self):
        self.assertEqual(self.uuids(self.fixture.member, "expiring_role"), set())

    def test_project_role_with_update_permission_sees_project_roles_only(self):
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROJECT_PERMISSION)
        self.assertEqual(
            self.uuids(self.fixture.manager, "expiring_role"),
            {self.soon.uuid.hex},
        )

    def test_soonest_ending_role_comes_first(self):
        result = self.run_tool(self.fixture.owner, kinds=["expiring_role"])
        self.assertEqual(
            [item["uuid"] for item in result["data"]["items"]],
            [self.customer_role.uuid.hex, self.soon.uuid.hex],
        )
        first = result["data"]["items"][0]
        self.assertEqual(
            first["summary"],
            "A role in the organization ends on "
            f"{self.customer_role.expiration_time.date().isoformat()}.",
        )
        self.assertEqual(first["person_name"], self.customer_role.user.full_name)


class MostPressingTest(PendingActionsTestBase):
    def test_every_kind_present_keeps_a_row_when_the_list_is_cut(self):
        # More dated rows than the list holds, and one undated order.
        for days in range(1, MAX_LIST_RESULTS + 3):
            add_user(
                self.fixture.project,
                structure_factories.UserFactory(),
                ProjectRole.MEMBER,
                expiration_time=timezone.now() + datetime.timedelta(days=days),
            )
        order = marketplace_factories.OrderFactory(
            project=self.fixture.project, state=OrderStates.PENDING_CONSUMER
        )
        data = self.run_tool(self.fixture.owner)["data"]
        self.assertEqual(len(data["items"]), MAX_LIST_RESULTS)
        self.assertTrue(data["_truncated"])
        kinds = [item["kind"] for item in data["items"]]
        self.assertIn(order.uuid.hex, {item["uuid"] for item in data["items"]})
        self.assertEqual(kinds.count("expiring_role"), MAX_LIST_RESULTS - 1)
        # Still soonest first: the undated order comes last.
        self.assertEqual(kinds[-1], "consumer_order")


class OverdueInvoicesTest(PendingActionsTestBase):
    def test_owner_sees_the_overdue_invoice_only(self):
        long_ago = (timezone.now() - datetime.timedelta(days=365)).date()
        overdue = InvoiceFactory(
            customer=self.fixture.customer,
            state=Invoice.States.CREATED,
            invoice_date=long_ago,
            year=long_ago.year,
            month=long_ago.month,
        )
        today = timezone.now().date()
        InvoiceFactory(
            customer=self.fixture.customer,
            state=Invoice.States.CREATED,
            invoice_date=today,
            year=today.year,
            month=today.month,
        )
        self.assertEqual(
            self.uuids(self.fixture.owner, "overdue_invoice"), {overdue.uuid.hex}
        )
        self.assertEqual(self.uuids(self.fixture.member, "overdue_invoice"), set())


class ProposalTasksTest(PendingActionsTestBase):
    def test_tasks_come_from_the_users_task_list(self):
        proposal = proposal_factories.ProposalFactory(name="Dark matter survey")
        task = my_tasks.Task(
            key="k",
            needed=my_tasks.Needs.REVIEW,
            target=my_tasks.Targets.REVIEW,
            proposal=proposal,
            call=proposal.round.call,
            due_at=timezone.now() + datetime.timedelta(days=2),
        )
        with mock.patch.object(
            list_my_pending_actions.my_tasks, "tasks_of", return_value=[task]
        ) as tasks_of:
            result = self.run_tool(self.fixture.owner, kinds=["proposal_task"])
        tasks_of.assert_called_once_with(self.fixture.owner)
        (item,) = result["data"]["items"]
        self.assertEqual(item["uuid"], "k")
        self.assertEqual(item["proposal_uuid"], proposal.uuid.hex)
        self.assertEqual(item["proposal_name"], "Dark matter survey")
        self.assertEqual(item["call_name"], proposal.round.call.name)
        self.assertEqual(item["summary"], "Write your review.")
        self.assertEqual(result["data"]["counts"]["proposal_task"], 1)


ALLOWED_IP = "100.100.100.100"
DENIED_IP = "203.0.113.7"


class TokenAndNetworkTestBase(PendingActionsTestBase):
    """One item of every kind waits on the organization owner."""

    def setUp(self):
        super().setUp()
        self.owner = self.fixture.owner
        self.owner.can_use_personal_access_tokens = True
        self.owner.save(update_fields=["can_use_personal_access_tokens"])
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVOICES)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_PROPOSALS)
        offering = marketplace_factories.OfferingFactory(customer=self.fixture.customer)
        resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project, offering=offering
        )
        for state in (OrderStates.PENDING_CONSUMER, OrderStates.PENDING_PROVIDER):
            marketplace_factories.OrderFactory(
                project=self.fixture.project,
                offering=offering,
                resource=resource,
                state=state,
            )
        PermissionRequestFactory(
            invitation=CustomerGroupInvitationFactory(scope=self.fixture.customer),
            state=ReviewStates.PENDING,
        )
        now = timezone.now()
        add_user(
            self.fixture.project,
            structure_factories.UserFactory(),
            ProjectRole.MEMBER,
            expiration_time=now + datetime.timedelta(days=3),
        )
        add_user(
            self.fixture.customer,
            structure_factories.UserFactory(),
            CustomerRole.SUPPORT,
            expiration_time=now + datetime.timedelta(days=4),
        )
        long_ago = (now - datetime.timedelta(days=365)).date()
        InvoiceFactory(
            customer=self.fixture.customer,
            state=Invoice.States.CREATED,
            invoice_date=long_ago,
            year=long_ago.year,
            month=long_ago.month,
        )
        # A proposal task on a call this organization manages.
        self.proposal = proposal_factories.ProposalFactory(
            round__call__manager__customer=self.fixture.customer
        )
        task = my_tasks.Task(
            key="k",
            needed=my_tasks.Needs.REVIEW,
            target=my_tasks.Targets.REVIEW,
            proposal=self.proposal,
            call=self.proposal.round.call,
        )
        patcher = mock.patch.object(
            list_my_pending_actions.my_tasks, "tasks_of", return_value=[task]
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def counts(self, access):
        result = self.tool.execute(access, {})
        self.assertEqual(result["type"], "success", result)
        assert_matches_output_schema(self.tool, result)
        return result["data"]["counts"]

    def pat(self, scopes, allowed_networks=None):
        pat = _create_pat(self.owner, [p.value for p in scopes], [])
        if allowed_networks:
            pat.allowed_networks = allowed_networks
            pat.save(update_fields=["allowed_networks"])
        return pat


# The permission behind each kind, as a token must carry it.
KIND_PERMISSIONS = {
    "consumer_order": [PermissionEnum.APPROVE_ORDER],
    "provider_order": [PermissionEnum.APPROVE_ORDER],
    "join_request": [PermissionEnum.CREATE_CUSTOMER_PERMISSION],
    "proposal_task": [PermissionEnum.LIST_PROPOSALS],
    "expiring_role": [
        PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
        PermissionEnum.UPDATE_PROJECT_PERMISSION,
    ],
    "overdue_invoice": [PermissionEnum.LIST_INVOICES],
}
ALL_KIND_PERMISSIONS = {p for ps in KIND_PERMISSIONS.values() for p in ps}


class TokenScopesTest(TokenAndNetworkTestBase):
    def test_signed_in_owner_has_one_of_every_kind(self):
        counts = self.counts(AccessContext(self.owner, client_ip=ALLOWED_IP))
        self.assertEqual(
            counts,
            {
                **dict.fromkeys(PendingActionKinds.values, 1),
                "consumer_order": 1,
                "expiring_role": 2,
            },
        )

    def test_token_with_every_permission_gets_every_kind(self):
        access = AccessContext(
            self.owner, client_ip=ALLOWED_IP, pat=self.pat(ALL_KIND_PERMISSIONS)
        )
        self.assertTrue(all(self.counts(access).values()))

    def test_token_without_a_kinds_permission_gets_none_of_it(self):
        for kind, permissions in KIND_PERMISSIONS.items():
            with self.subTest(kind=kind):
                scopes = ALL_KIND_PERMISSIONS - set(permissions)
                access = AccessContext(
                    self.owner, client_ip=ALLOWED_IP, pat=self.pat(scopes)
                )
                counts = self.counts(access)
                self.assertEqual(counts[kind], 0)
                others = [k for k in PendingActionKinds.values if k != kind]
                if kind in ("consumer_order", "provider_order"):
                    others = [k for k in others if not k.endswith("_order")]
                self.assertTrue(all(counts[k] for k in others), counts)

    def test_expiring_roles_follow_the_scope_the_token_may_change(self):
        only_projects = AccessContext(
            self.owner,
            client_ip=ALLOWED_IP,
            pat=self.pat(
                ALL_KIND_PERMISSIONS - {PermissionEnum.UPDATE_CUSTOMER_PERMISSION}
            ),
        )
        self.assertEqual(self.counts(only_projects)["expiring_role"], 1)

    def test_token_without_any_permission_gets_nothing(self):
        access = AccessContext(
            self.owner, client_ip=ALLOWED_IP, pat=self.pat([PermissionEnum.LIST_ORDERS])
        )
        self.assertEqual(
            self.counts(access), dict.fromkeys(PendingActionKinds.values, 0)
        )

    def test_kinds_left_out_are_named_with_the_reason(self):
        scopes = ALL_KIND_PERMISSIONS - {
            PermissionEnum.LIST_INVOICES,
            PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
        }
        result = self.tool.execute(
            AccessContext(self.owner, client_ip=ALLOWED_IP, pat=self.pat(scopes)), {}
        )
        omitted = {o["kind"]: o["reason"] for o in result["data"]["omitted_kinds"]}
        self.assertEqual(omitted["overdue_invoice"], "token_permission")
        self.assertEqual(omitted["expiring_role"], "token_permission_partial")
        self.assertNotIn("consumer_order", omitted)
        self.assertIn("overdue invoice (the access token lacks", result["summary"])

    def test_empty_result_with_kinds_left_out_does_not_say_nothing_waits(self):
        result = self.tool.execute(
            AccessContext(
                self.owner,
                client_ip=ALLOWED_IP,
                pat=self.pat([PermissionEnum.LIST_ORDERS]),
            ),
            {},
        )
        self.assertEqual(result["data"]["total"], 0)
        self.assertEqual(
            {o["kind"] for o in result["data"]["omitted_kinds"]},
            set(PendingActionKinds.values),
        )
        self.assertTrue(
            result["summary"].startswith(
                "Nothing is waiting on you in the kinds checked. Not checked in full:"
            )
        )

    def test_session_and_full_token_leave_out_nothing(self):
        for access in (
            AccessContext(self.owner, client_ip=ALLOWED_IP),
            AccessContext(
                self.owner,
                client_ip=ALLOWED_IP,
                pat=self.pat(
                    ALL_KIND_PERMISSIONS | {PermissionEnum.CREATE_PROJECT_PERMISSION}
                ),
            ),
        ):
            with self.subTest(token=access.pat is not None):
                result = self.tool.execute(access, {})
                self.assertEqual(result["data"]["omitted_kinds"], [])
                self.assertNotIn("Not checked", result["summary"])

    def test_join_requests_partial_only_for_scope_types_the_caller_holds(self):
        # The owner holds only an organization role: the organization and
        # project create permissions are all the token needs for join requests.
        scopes = ALL_KIND_PERMISSIONS | {PermissionEnum.CREATE_PROJECT_PERMISSION}
        result = self.tool.execute(
            AccessContext(self.owner, client_ip=ALLOWED_IP, pat=self.pat(scopes)), {}
        )
        self.assertEqual(result["data"]["omitted_kinds"], [])
        self.assertEqual(result["data"]["counts"]["join_request"], 1)
        # Without the project create permission, the project half is missing.
        result = self.tool.execute(
            AccessContext(
                self.owner, client_ip=ALLOWED_IP, pat=self.pat(ALL_KIND_PERMISSIONS)
            ),
            {},
        )
        self.assertEqual(
            result["data"]["omitted_kinds"],
            [{"kind": "join_request", "reason": "token_permission_partial"}],
        )

    def test_staff_token_reviews_join_requests_like_rest(self):
        self.owner.is_staff = True
        self.owner.save(update_fields=["is_staff"])
        pat = self.pat([PermissionEnum.STAFF_ACCESS])
        access = AccessContext(self.owner, client_ip=ALLOWED_IP, pat=pat)
        result = self.tool.execute(access, {"kinds": ["join_request"]})
        self.assertEqual(result["data"]["omitted_kinds"], [])
        self.assertEqual(result["data"]["counts"]["join_request"], 1)

    def test_bound_token_leaves_out_every_kind(self):
        pat = _create_pat(
            self.owner,
            [p.value for p in ALL_KIND_PERMISSIONS],
            [self.fixture.customer],
        )
        result = self.tool.execute(
            AccessContext(self.owner, client_ip=ALLOWED_IP, pat=pat), {}
        )
        self.assertEqual(
            result["data"]["counts"], dict.fromkeys(PendingActionKinds.values, 0)
        )
        self.assertEqual(
            result["data"]["omitted_kinds"],
            [
                {"kind": kind, "reason": "token_bound"}
                for kind in PendingActionKinds.values
            ],
        )
        self.assertIn("bound to particular objects", result["summary"])


class PortalNetworkTest(TokenAndNetworkTestBase):
    """The organization limits portal access to some networks."""

    def setUp(self):
        super().setUp()
        AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )

    def test_nothing_of_the_organization_outside_the_allowed_networks(self):
        # The owner is also the offering's provider. As on REST, an order is
        # hidden with its resource, and the provider's view of the resource
        # keeps to no network rule, so both approvals of this order stay;
        # everything else the organization's restriction covers goes. The
        # order rules on their own are tested in OrderNetworkTest.
        for access in (
            AccessContext(self.owner, client_ip=DENIED_IP),
            AccessContext(
                self.owner, client_ip=DENIED_IP, pat=self.pat(ALL_KIND_PERMISSIONS)
            ),
        ):
            with self.subTest(token=access.pat is not None):
                self.assertEqual(
                    self.counts(access),
                    {
                        **dict.fromkeys(PendingActionKinds.values, 0),
                        "consumer_order": 1,
                        "provider_order": 1,
                    },
                )

    def test_proposal_tasks_keep_to_the_network_of_their_call(self):
        call = self.proposal.round.call
        tasks = [
            # The proposal's own call, found through the proposal.
            my_tasks.Task(
                key="proposal-only",
                needed=my_tasks.Needs.REVIEW,
                target=my_tasks.Targets.REVIEW,
                proposal=self.proposal,
            ),
            my_tasks.Task(
                key="call-only",
                needed=my_tasks.Needs.ANSWER_ASSIGNMENT,
                target=my_tasks.Targets.ASSIGNMENTS,
                call=call,
            ),
            # Tied to no organization, as filter_queryset_by_user_ip keeps it.
            my_tasks.Task(
                key="no-call",
                needed=my_tasks.Needs.ANSWER_INVITATION,
                target=my_tasks.Targets.INVITATIONS,
            ),
        ]
        with mock.patch.object(
            list_my_pending_actions.my_tasks, "tasks_of", return_value=tasks
        ):
            for ip, keys in (
                (DENIED_IP, {"no-call"}),
                (ALLOWED_IP, {"proposal-only", "call-only", "no-call"}),
            ):
                with self.subTest(ip=ip):
                    result = self.tool.execute(
                        AccessContext(self.owner, client_ip=ip),
                        {"kinds": ["proposal_task"]},
                    )
                    self.assertEqual(
                        {item["uuid"] for item in result["data"]["items"]}, keys
                    )

    def test_everything_inside_the_allowed_networks(self):
        access = AccessContext(
            self.owner, client_ip=ALLOWED_IP, pat=self.pat(ALL_KIND_PERMISSIONS)
        )
        self.assertTrue(all(self.counts(access).values()))


class OrderNetworkTest(PendingActionsTestBase):
    """Orders keep to the network rules of the REST order list."""

    def setUp(self):
        super().setUp()
        self.provider = CustomerFixture()
        self.offering = marketplace_factories.OfferingFactory(
            customer=self.provider.customer,
            plugin_options={"conceal_subnet_restricted_resources": True},
        )
        resource = marketplace_factories.ResourceFactory(
            project=self.fixture.project, offering=self.offering
        )
        self.consumer_order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            resource=resource,
            state=OrderStates.PENDING_CONSUMER,
        )
        self.provider_order = marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.offering,
            resource=resource,
            state=OrderStates.PENDING_PROVIDER,
        )

    def tool_uuids(self, user, ip, kind):
        result = self.tool.execute(AccessContext(user, client_ip=ip), {"kinds": [kind]})
        self.assertEqual(result["type"], "success", result)
        return {item["uuid"] for item in result["data"]["items"]}

    def rest_uuids(self, user, ip, **params):
        self.client.force_authenticate(user)
        response = self.client.get(
            marketplace_factories.OrderFactory.get_list_url(),
            {"page_size": 100, **params},
            HTTP_X_FORWARDED_FOR=ip,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {UUID(str(o["uuid"])).hex for o in response.data}

    def assert_matches_rest(self, user, ip, kind, expected):
        flag = {
            "consumer_order": "can_approve_as_consumer",
            "provider_order": "can_approve_as_provider",
        }[kind]
        tool = self.tool_uuids(user, ip, kind)
        self.assertEqual(tool, self.rest_uuids(user, ip, **{flag: True}))
        self.assertEqual(tool, expected)

    def test_consumer_approval_hidden_outside_the_offerings_subnets(self):
        subnet = AccessSubnet.objects.create(
            customer=self.fixture.customer, inet=f"{ALLOWED_IP}/32"
        )
        AccessSubnetOfferingScope.objects.create(
            access_subnet=subnet, offering=self.offering
        )
        order = {self.consumer_order.uuid.hex}
        for ip, expected in ((DENIED_IP, set()), (ALLOWED_IP, order)):
            with self.subTest(ip=ip):
                self.assert_matches_rest(
                    self.fixture.owner, ip, "consumer_order", expected
                )

    def test_provider_approval_listed_outside_the_providers_portal_networks(self):
        AccessSubnet.objects.create(
            customer=self.provider.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )
        order = {self.provider_order.uuid.hex}
        for ip in (DENIED_IP, ALLOWED_IP):
            with self.subTest(ip=ip):
                self.assert_matches_rest(
                    self.provider.owner, ip, "provider_order", order
                )

    def test_consumer_approval_hidden_outside_the_consumers_portal_networks(self):
        AccessSubnet.objects.create(
            customer=self.fixture.customer,
            inet=f"{ALLOWED_IP}/32",
            applies_to_portal=True,
        )
        order = {self.consumer_order.uuid.hex}
        for ip, expected in ((DENIED_IP, set()), (ALLOWED_IP, order)):
            with self.subTest(ip=ip):
                self.assert_matches_rest(
                    self.fixture.owner, ip, "consumer_order", expected
                )


@override_config(**ASSISTANT_FOR_ALL)
class TokenNetworkTest(TokenAndNetworkTestBase):
    """A token limited to some networks is refused from any other."""

    def call(self, ip):
        pat = self.pat(ALL_KIND_PERMISSIONS, allowed_networks=[f"{ALLOWED_IP}/32"])
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))
        return self.client.post(
            reverse("chat-tools-execute-tool"),
            {"tool": ToolName.LIST_MY_PENDING_ACTIONS.value, "arguments": {}},
            format="json",
            HTTP_X_FORWARDED_FOR=ip,
        )

    def test_token_from_a_disallowed_network_gets_nothing(self):
        response = self.call(DENIED_IP)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertNotIn("data", response.data)

    def test_token_from_an_allowed_network_gets_its_items(self):
        response = self.call(ALLOWED_IP)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(all(response.data["data"]["counts"].values()))
