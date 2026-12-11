from ddt import data, ddt
from django.contrib.contenttypes.models import ContentType
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.models import Role
from waldur_core.permissions.utils import add_user
from waldur_core.structure.models import ProjectBillingVisibility
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models
from waldur_mastermind.invoices.tests import factories, fixtures
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.tests import factories as policy_factories


@ddt
class ProjectBillingVisibilityTest(test.APITestCase):
    """An organization decides which of a project's own users see the
    project's costs: nobody, managers and administrators, or everyone. Credit
    is hidden only from non-managers under "managers": hiding costs never hid
    a project's credit. Roles on the organization are not affected."""

    def setUp(self):
        self.fixture = fixtures.InvoiceFixture()
        self.customer = self.fixture.customer
        self.project = self.fixture.project
        self.invoice_item = self.fixture.invoice_item
        factories.CustomerCreditFactory(customer=self.customer)
        self.project_credit = factories.ProjectCreditFactory(project=self.project)
        self.transaction = models.CreditTransaction.objects.create(
            project_credit=self.project_credit,
            amount=-10,
            transaction_type=models.CreditTransaction.Types.COMPENSATION,
            comment="drawdown",
        )
        self.policy = policy_factories.ProjectEstimatedCostPolicyFactory(
            scope=self.project
        )

    def set_visibility(self, visibility):
        self.customer.project_billing_visibility = visibility
        self.customer.save(update_fields=["project_billing_visibility"])

    def list_uuids(self, user, url):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [row["uuid"] for row in response.data]

    def sees_items(self, user):
        return self.invoice_item.uuid.hex in self.list_uuids(
            user, factories.InvoiceItemFactory.get_list_url()
        )

    def sees_credit(self, user):
        return self.project_credit.uuid.hex in self.list_uuids(
            user, factories.ProjectCreditFactory.get_list_url()
        )

    def sees_transactions(self, user):
        return self.transaction.uuid.hex in self.list_uuids(
            user, "http://testserver" + reverse("credit-transaction-list")
        )

    def sees_cost_policy(self, user):
        return self.policy.uuid.hex in self.list_uuids(
            user, policy_factories.ProjectEstimatedCostPolicyFactory.get_list_url()
        )

    def project_data(self, user):
        self.client.force_authenticate(
            user if not isinstance(user, str) else getattr(self.fixture, user)
        )
        response = self.client.get(
            structure_factories.ProjectFactory.get_url(self.project)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def project_list_row(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(structure_factories.ProjectFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return next(
            row for row in response.data if row["uuid"] == self.project.uuid.hex
        )

    @data("member", "manager", "admin")
    def test_everyone_in_project_sees_costs_by_default(self, user):
        self.assertTrue(self.sees_items(user))
        self.assertTrue(self.sees_credit(user))
        self.assertTrue(self.sees_transactions(user))
        self.assertTrue(self.sees_cost_policy(user))
        row = self.project_data(user)
        self.assertIn("billing_price_estimate", row)
        self.assertIn("project_credit", row)

    def test_member_does_not_see_costs_when_shown_to_managers(self):
        self.set_visibility(ProjectBillingVisibility.MANAGERS)

        self.assertFalse(self.sees_items("member"))
        self.assertFalse(self.sees_credit("member"))
        self.assertFalse(self.sees_transactions("member"))
        self.assertFalse(self.sees_cost_policy("member"))
        for row in (self.project_data("member"), self.project_list_row("member")):
            self.assertNotIn("billing_price_estimate", row)
            self.assertNotIn("project_credit", row)

    @data("manager", "admin")
    def test_manager_and_admin_see_costs_when_shown_to_managers(self, user):
        self.set_visibility(ProjectBillingVisibility.MANAGERS)

        self.assertTrue(self.sees_items(user))
        self.assertTrue(self.sees_credit(user))
        self.assertTrue(self.sees_transactions(user))
        self.assertTrue(self.sees_cost_policy(user))
        for row in (self.project_data(user), self.project_list_row(user)):
            self.assertIn("billing_price_estimate", row)
            self.assertIn("project_credit", row)

    @data("member", "manager", "admin")
    def test_nobody_in_project_sees_costs_when_hidden(self, user):
        self.set_visibility(ProjectBillingVisibility.NONE)

        self.assertFalse(self.sees_items(user))
        self.assertFalse(self.sees_cost_policy(user))
        self.assertNotIn("billing_price_estimate", self.project_data(user))

    @data("member", "manager", "admin")
    def test_credit_stays_visible_when_costs_hidden(self, user):
        self.set_visibility(ProjectBillingVisibility.NONE)

        self.assertTrue(self.sees_credit(user))
        self.assertTrue(self.sees_transactions(user))
        self.assertIn("project_credit", self.project_data(user))

    @data(ProjectBillingVisibility.MANAGERS, ProjectBillingVisibility.NONE)
    def test_resource_role_does_not_see_project_costs(self, visibility):
        self.set_visibility(visibility)
        resource = marketplace_factories.ResourceFactory(project=self.project)
        role = Role.objects.create(
            name="Cluster Admin",
            content_type=ContentType.objects.get_for_model(marketplace_models.Resource),
            is_system_role=False,
        )
        user = structure_factories.UserFactory()
        add_user(resource, user, role)

        row = self.project_data(user)

        self.assertNotIn("billing_price_estimate", row)
        if visibility == ProjectBillingVisibility.MANAGERS:
            self.assertNotIn("project_credit", row)

    @data("owner", "staff")
    def test_organization_roles_see_costs_when_hidden(self, user):
        self.set_visibility(ProjectBillingVisibility.NONE)

        self.assertTrue(self.sees_items(user))
        self.assertTrue(self.sees_credit(user))
        self.assertIn("billing_price_estimate", self.project_data(user))

    def test_member_who_is_also_owner_sees_costs(self):
        self.set_visibility(ProjectBillingVisibility.MANAGERS)
        self.customer.add_user(self.fixture.member, CustomerRole.OWNER)
        # As permissions.yaml grants it; the test role starts empty.
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_INVOICES)

        self.assertTrue(self.sees_items("member"))
        self.assertIn("billing_price_estimate", self.project_data("member"))

    def test_project_exposes_visibility(self):
        self.set_visibility(ProjectBillingVisibility.MANAGERS)

        row = self.project_data("member")

        self.assertEqual(row["customer_project_billing_visibility"], "managers")
        self.assertTrue(row["customer_display_billing_info_in_projects"])

    def test_project_costs_action_follows_visibility(self):
        self.set_visibility(ProjectBillingVisibility.MANAGERS)
        url = factories.ProjectCreditFactory.get_url(
            self.project_credit, "earlier_invoices"
        )

        self.client.force_authenticate(self.fixture.manager)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)
        self.client.force_authenticate(self.fixture.member)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)


@ddt
class DeprecatedDisplayBillingFlagTest(test.APITestCase):
    """Clients written for the on/off flag keep working: false hides costs
    from everyone in the project, true shows them unless they are already
    shown to managers."""

    def setUp(self):
        self.fixture = fixtures.InvoiceFixture()
        self.customer = self.fixture.customer
        self.url = structure_factories.CustomerFactory.get_url(self.customer)

    def patch(self, user, payload):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.patch(self.url, payload)
        self.customer.refresh_from_db()
        return response

    @data(
        ("all", False, "none"),
        ("managers", False, "none"),
        ("none", True, "all"),
        ("managers", True, "managers"),
        ("all", True, "all"),
    )
    def test_flag_maps_onto_visibility(self, case):
        before, flag, after = case
        self.customer.project_billing_visibility = before
        self.customer.save(update_fields=["project_billing_visibility"])

        response = self.patch("staff", {"display_billing_info_in_projects": flag})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.customer.project_billing_visibility, after)
        self.assertEqual(response.data["display_billing_info_in_projects"], flag)

    def test_visibility_wins_over_flag(self):
        response = self.patch(
            "staff",
            {
                "display_billing_info_in_projects": False,
                "project_billing_visibility": "managers",
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.customer.project_billing_visibility, "managers")

    @data(
        {"project_billing_visibility": "none"},
        {"display_billing_info_in_projects": False},
    )
    def test_owner_cannot_change_visibility(self, payload):
        response = self.patch("owner", payload)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self.customer.project_billing_visibility, "all")
