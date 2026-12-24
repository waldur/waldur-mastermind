"""What other apps show on a project costs the same for any page size, and
the costs an organization keeps from a project's users stay out of it.

Each field below is contributed to ``ProjectSerializer`` by the app that owns
its data (``waldur_core.core.contributions``) and loaded once per page.
"""

from decimal import Decimal
from typing import Any, cast

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure import models as structure_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.tests import factories as proposal_factories

CONTRIBUTED_FIELDS = (
    "awarded_proposal",
    "billing_price_estimate",
    "has_metrics",
    "marketplace_resource_count",
    "project_credit",
    "resources_count",
)
FINANCIAL_FIELDS = ("billing_price_estimate", "project_credit")
# An organization that shows costs to nobody in the project keeps the price
# estimate from them; credit is kept only where costs are shown to managers
# (structure.managers.get_credit_concealed_project_ids).
COSTS = ("billing_price_estimate",)


class ProjectContributionsTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.customer = structure_factories.CustomerFactory()
        invoices_models.CustomerCredit.objects.create(
            customer=self.customer, value=Decimal(1000)
        )
        offering = marketplace_factories.OfferingFactory(customer=self.customer)
        self.projects = []
        for i in range(max(self.PAGE_SIZES)):
            project = structure_factories.ProjectFactory(
                customer=self.customer, name=f"project-{i:02d}"
            )
            marketplace_factories.ResourceFactory(
                project=project, offering=offering, state=ResourceStates.OK
            )
            invoices_models.ProjectCredit.objects.create(
                project=project, value=Decimal(10)
            )
            proposal_factories.ProposalFactory(project=project)
            self.projects.append(project)

    def get(self, page_size, fields=CONTRIBUTED_FIELDS):
        params = [("page_size", page_size), ("o", "name"), ("field", "uuid")]
        params += [("field", name) for name in fields]
        url = structure_factories.ProjectFactory.get_list_url()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def assert_page_size_costs_nothing(self, fields=CONTRIBUTED_FIELDS):
        self.get(1, fields)  # warm the caches a first request fills
        _, small = self.get(self.PAGE_SIZES[0], fields)
        _, large = self.get(self.PAGE_SIZES[1], fields)
        self.assertEqual(small, large)

    def as_project_manager(self, billing_visibility):
        self.customer.project_billing_visibility = billing_visibility
        self.customer.save(update_fields=["project_billing_visibility"])
        manager = structure_factories.UserFactory()
        for project in self.projects:
            project.add_user(manager, ProjectRole.MANAGER)
        self.client.force_authenticate(manager)

    def test_staff_page_costs_the_same_for_any_size(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.assert_page_size_costs_nothing()
        for name in CONTRIBUTED_FIELDS:
            with self.subTest(field=name):
                self.assert_page_size_costs_nothing((name,))

    def test_concealed_page_costs_the_same_for_any_size(self):
        self.as_project_manager(structure_models.ProjectBillingVisibility.NONE)
        self.assert_page_size_costs_nothing()

    def test_values(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        row = self.get(1)[0][0]

        self.assertEqual(row["resources_count"], 1)
        self.assertEqual(sum(row["marketplace_resource_count"].values()), 1)
        self.assertEqual(
            row["awarded_proposal"]["proposal_uuid"],
            cast(Any, self.projects[0]).proposal_set.get().uuid.hex,
        )
        self.assertFalse(row["has_metrics"])
        self.assertEqual(Decimal(row["project_credit"]), Decimal(10))
        self.assertEqual(
            set(row["billing_price_estimate"]),
            {"total", "current", "tax", "tax_current"},
        )

    def test_costs_kept_from_the_project_are_left_out(self):
        self.as_project_manager(structure_models.ProjectBillingVisibility.NONE)

        row = self.get(1)[0][0]

        for name in COSTS:
            self.assertNotIn(name, row)
        self.assertIn("project_credit", row)
        self.assertEqual(row["resources_count"], 1)

    def test_costs_shown_to_managers_are_kept(self):
        self.as_project_manager(structure_models.ProjectBillingVisibility.MANAGERS)

        row = self.get(1)[0][0]

        for name in FINANCIAL_FIELDS:
            self.assertIn(name, row)

    def test_detail_view_leaves_concealed_costs_out(self):
        self.as_project_manager(structure_models.ProjectBillingVisibility.NONE)

        response = self.client.get(
            structure_factories.ProjectFactory.get_url(self.projects[0])
        )

        self.assertEqual(response.status_code, 200)
        for name in COSTS:
            self.assertNotIn(name, response.data)
