"""billing_price_estimate on a provider's consumers, its offerings and the
estimated cost policies costs the same for any page size, and a policy shows
the estimate of its own scope.

Each is a contribution of billing (``waldur_core.core.contributions``).
"""

from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.policy.tests import factories as policy_factories


class PriceEstimateContributionsTest(test.APITestCase):
    PAGE_SIZES = (2, 5)

    def setUp(self):
        provider_customer = structure_factories.CustomerFactory()
        self.provider = marketplace_factories.ServiceProviderFactory(
            customer=provider_customer
        )
        self.consumer = structure_factories.CustomerFactory()
        invoices = {}
        for i in range(max(self.PAGE_SIZES)):
            offering = marketplace_factories.OfferingFactory(
                customer=provider_customer, shared=True, name=f"offering-{i}"
            )
            project = structure_factories.ProjectFactory(customer=self.consumer)
            other = structure_factories.CustomerFactory()
            for scope_project in (
                project,
                structure_factories.ProjectFactory(customer=other),
            ):
                resource = marketplace_factories.ResourceFactory(
                    project=scope_project, offering=offering, state=ResourceStates.OK
                )
                customer = scope_project.customer
                if customer.pk not in invoices:
                    invoices[customer.pk] = invoices_factories.InvoiceFactory(
                        customer=customer
                    )
                invoices_factories.InvoiceItemFactory(
                    invoice=invoices[customer.pk],
                    project=scope_project,
                    resource=resource,
                    unit_price=Decimal(10),
                    quantity=1,
                )
            policy_factories.ProjectEstimatedCostPolicyFactory(scope=project)
            policy_factories.CustomerEstimatedCostPolicyFactory(scope=other)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        service_provider = (
            f"/api/marketplace-service-providers/{self.provider.uuid.hex}"
        )
        self.urls = {
            "customers": (f"{service_provider}/customers/", []),
            "customer_projects": (
                f"{service_provider}/customer_projects/",
                [("project_customer_uuid", self.consumer.uuid.hex)],
            ),
            "offerings": (f"{service_provider}/offerings/", []),
            "project_policies": (
                "/api/marketplace-project-estimated-cost-policies/",
                [],
            ),
            "customer_policies": (
                "/api/marketplace-customer-estimated-cost-policies/",
                [],
            ),
        }

    def get(self, name, page_size, fields=("billing_price_estimate",)):
        url, params = self.urls[name]
        params = [("page_size", page_size), *params]
        if not name.endswith("policies"):
            params += [("field", "uuid"), *(("field", f) for f in fields)]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def test_provider_lists_cost_the_same_for_any_page_size(self):
        for name in ("customers", "customer_projects", "offerings"):
            with self.subTest(name=name):
                self.get(name, 1)  # warm the caches a first request fills
                _, small = self.get(name, self.PAGE_SIZES[0])
                _, large = self.get(name, self.PAGE_SIZES[1])
                self.assertEqual(small, large)

    def test_provider_lists_sum_the_resources_of_each_row(self):
        size = self.PAGE_SIZES[1]
        # setUp creates self.consumer (one resource per offering) plus `size`
        # other organizations (one resource each), so all `size + 1` rows fit
        # on one page regardless of random Faker name ordering.
        customers, _ = self.get("customers", size + 1)
        self.assertEqual(
            sorted(row["billing_price_estimate"]["current"] for row in customers),
            sorted(["10.00"] * size + [f"{10 * size}.00"]),
        )
        for name, expected in (
            ("customer_projects", "10.00"),
            # An offering's resources are in two organizations.
            ("offerings", "20.00"),
        ):
            with self.subTest(name=name):
                rows, _ = self.get(name, size)
                for row in rows:
                    self.assertEqual(row["billing_price_estimate"]["current"], expected)

    def test_policies_show_the_estimate_of_their_scope(self):
        for name in ("project_policies", "customer_policies"):
            with self.subTest(name=name):
                rows, _ = self.get(name, 1)
                self.assertEqual(
                    Decimal(rows[0]["billing_price_estimate"]["total"]), Decimal(10)
                )
