"""Credit fields on estimated cost policies are batched via field contributions.

``project_credit`` and ``customer_credit`` execute a constant number of queries
regardless of page size, and ``customer_credit`` on project policies is omitted
for callers without organization owner access (within PAT bindings) or
``VIEW_CUSTOMER_ACCOUNTING``.
"""

from decimal import Decimal

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import create_pat
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.permissions.models import Role
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.policy.tests import factories as policy_factories


class PolicyCreditContributionsTest(test.APITestCase):
    PAGE_SIZES = (2, 6)

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.member = structure_factories.UserFactory()
        self.project_policies = []
        self.customer_policies = []

        for i in range(max(self.PAGE_SIZES)):
            customer = structure_factories.CustomerFactory()
            project = structure_factories.ProjectFactory(customer=customer)
            project.add_user(self.member, ProjectRole.MEMBER)
            if i % 2 == 0:
                invoices_factories.CustomerCreditFactory(
                    customer=customer, value=Decimal(f"{(i + 1) * 100}.00")
                )
                invoices_factories.ProjectCreditFactory(
                    project=project, value=Decimal(f"{(i + 1) * 50}.00")
                )
            self.project_policies.append(
                policy_factories.ProjectEstimatedCostPolicyFactory(scope=project)
            )
            self.customer_policies.append(
                policy_factories.CustomerEstimatedCostPolicyFactory(scope=customer)
            )

        self.project_list_url = (
            policy_factories.ProjectEstimatedCostPolicyFactory.get_list_url()
        )
        self.customer_list_url = (
            policy_factories.CustomerEstimatedCostPolicyFactory.get_list_url()
        )

    def _list_with_queries(self, url, page_size, fields):
        params = [("page_size", page_size), ("field", "uuid")] + [
            ("field", f) for f in fields
        ]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def test_project_policy_credit_queries_are_constant_for_staff(self):
        self.client.force_authenticate(self.staff)
        for fields in (
            ("project_credit",),
            ("customer_credit",),
            ("project_credit", "customer_credit"),
        ):
            with self.subTest(fields=fields):
                self._list_with_queries(self.project_list_url, 1, fields)
                _, small = self._list_with_queries(
                    self.project_list_url, self.PAGE_SIZES[0], fields
                )
                _, large = self._list_with_queries(
                    self.project_list_url, self.PAGE_SIZES[1], fields
                )
                self.assertEqual(small, large)

    def test_project_policy_credit_queries_are_constant_for_project_member(self):
        self.client.force_authenticate(self.member)
        fields = ("project_credit", "customer_credit")
        self._list_with_queries(self.project_list_url, 1, fields)
        rows_small, small = self._list_with_queries(
            self.project_list_url, self.PAGE_SIZES[0], fields
        )
        rows_large, large = self._list_with_queries(
            self.project_list_url, self.PAGE_SIZES[1], fields
        )
        self.assertEqual(small, large)
        for row in (*rows_small, *rows_large):
            self.assertIn("project_credit", row)
            self.assertNotIn("customer_credit", row)

    def test_customer_policy_credit_queries_are_constant(self):
        self.client.force_authenticate(self.staff)
        fields = ("customer_credit",)
        self._list_with_queries(self.customer_list_url, 1, fields)
        _, small = self._list_with_queries(
            self.customer_list_url, self.PAGE_SIZES[0], fields
        )
        rows, large = self._list_with_queries(
            self.customer_list_url, self.PAGE_SIZES[1], fields
        )
        self.assertEqual(small, large)
        by_uuid = {row["uuid"]: row["customer_credit"] for row in rows}
        self.assertEqual(by_uuid[self.customer_policies[0].uuid.hex], Decimal("100.00"))
        self.assertIsNone(by_uuid[self.customer_policies[1].uuid.hex])

    def test_project_policy_credit_values_and_absent_defaults(self):
        self.client.force_authenticate(self.staff)
        rows, _ = self._list_with_queries(
            self.project_list_url,
            self.PAGE_SIZES[1],
            ("project_credit", "customer_credit"),
        )
        by_uuid = {row["uuid"]: row for row in rows}
        self.assertEqual(
            by_uuid[self.project_policies[0].uuid.hex]["project_credit"],
            Decimal("50.00"),
        )
        self.assertEqual(
            by_uuid[self.project_policies[0].uuid.hex]["customer_credit"],
            Decimal("100.00"),
        )
        self.assertIsNone(by_uuid[self.project_policies[1].uuid.hex]["project_credit"])
        self.assertIsNone(by_uuid[self.project_policies[1].uuid.hex]["customer_credit"])

    def test_project_policy_customer_credit_concealment_on_list_and_detail(self):
        policy = self.project_policies[0]
        customer = policy.scope.customer
        accountant_role = Role.objects.create(
            name="CUSTOMER.CREDIT_VIEWER",
            content_type=ContentType.objects.get_for_model(Customer),
        )
        accountant_role.add_permission(PermissionEnum.VIEW_CUSTOMER_ACCOUNTING)
        accountant = structure_factories.UserFactory()
        customer.add_user(accountant, accountant_role)

        detail_url = policy_factories.ProjectEstimatedCostPolicyFactory.get_url(policy)

        # Project member: customer_credit omitted on both list and detail.
        self.client.force_authenticate(self.member)
        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
        self.assertNotIn("customer_credit", detail_resp.data)
        self.assertEqual(detail_resp.data["project_credit"], Decimal("50.00"))

        # Accountant with VIEW_CUSTOMER_ACCOUNTING: sees customer_credit on both.
        self.client.force_authenticate(accountant)
        list_resp = self.client.get(self.project_list_url)
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_resp.data), 1)
        self.assertEqual(list_resp.data[0]["customer_credit"], Decimal("100.00"))

        detail_resp = self.client.get(detail_url)
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(detail_resp.data["customer_credit"], Decimal("100.00"))

    @override_config(PAT_ENABLED=True)
    def test_project_bound_owner_pat_does_not_see_customer_credit(self):
        policy = self.project_policies[0]
        project = policy.scope
        customer = project.customer
        owner = structure_factories.UserFactory(can_use_personal_access_tokens=True)
        customer.add_user(owner, CustomerRole.OWNER)
        _, token = create_pat(
            owner,
            scopes=[PermissionEnum.LIST_PROJECTS.value],
            allowed_scopes=[
                {
                    "content_type_id": ContentType.objects.get_for_model(project).id,
                    "object_id": project.id,
                }
            ],
        )
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")

        detail_resp = self.client.get(
            policy_factories.ProjectEstimatedCostPolicyFactory.get_url(policy)
        )
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
        self.assertNotIn("customer_credit", detail_resp.data)
        self.assertEqual(detail_resp.data["project_credit"], Decimal("50.00"))

        list_resp = self.client.get(self.project_list_url)
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        self.assertEqual(len(list_resp.data), 1)
        self.assertNotIn("customer_credit", list_resp.data[0])
