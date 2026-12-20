"""What other apps show on an organization costs the same for any page size.

Each field below is contributed to ``CustomerSerializer`` by the app that owns
its data (``waldur_core.core.contributions``) and loaded once per page.
"""

from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.proposal.tests import factories as proposal_factories
from waldur_mastermind.support import models as support_models

CONTRIBUTED_FIELDS = (
    "billing_price_estimate",
    "call_managing_organization_uuid",
    "customer_credit",
    "customer_unallocated_credit",
    "has_active_helpdesk",
    "has_affiliate_links",
    "is_service_provider",
    "payment_profiles",
    "service_provider",
    "service_provider_uuid",
)


@override_config(AFFILIATES_ENABLED=True, WALDUR_SUPPORT_PROVIDER_ROUTING_ENABLED=True)
class CustomerContributionsTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.customers = []
        for i in range(max(self.PAGE_SIZES)):
            customer = structure_factories.CustomerFactory(name=f"customer-{i:02d}")
            provider = marketplace_factories.ServiceProviderFactory(customer=customer)
            support_models.ProviderHelpdesk.objects.create(
                service_provider=provider, is_active=True
            )
            proposal_factories.CallManagingOrganisationFactory(customer=customer)
            invoices_factories.PaymentProfileFactory(organization=customer)
            invoices_factories.CustomerCreditFactory(
                customer=customer, value=Decimal(100)
            )
            project = structure_factories.ProjectFactory(customer=customer)
            invoices_models.ProjectCredit.objects.create(
                project=project, value=Decimal(30)
            )
            invoices_models.CustomerAffiliate.objects.create(
                customer=structure_factories.CustomerFactory(name=f"referred-{i:02d}"),
                affiliate=customer,
                fee_percent=Decimal(5),
            )
            self.customers.append(customer)

    def get(self, page_size, fields=CONTRIBUTED_FIELDS):
        params = [("page_size", page_size), ("o", "name"), ("field", "uuid")]
        params += [("field", name) for name in fields]
        url = structure_factories.CustomerFactory.get_list_url()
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

    def test_staff_page_costs_the_same_for_any_size(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.assert_page_size_costs_nothing()

    def test_owner_page_costs_the_same_for_any_size(self):
        owner = structure_factories.UserFactory()
        for customer in self.customers:
            customer.add_user(owner, CustomerRole.OWNER)
        self.client.force_authenticate(owner)
        self.assert_page_size_costs_nothing()

    def test_each_field_alone_costs_the_same_for_any_size(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        for name in CONTRIBUTED_FIELDS:
            with self.subTest(field=name):
                self.assert_page_size_costs_nothing((name,))

    def test_values(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        row = self.get(1)[0][0]

        self.assertTrue(row["is_service_provider"])
        self.assertTrue(row["service_provider"].endswith("/"))
        self.assertEqual(len(row["service_provider_uuid"]), 32)
        self.assertEqual(len(row["call_managing_organization_uuid"]), 32)
        self.assertTrue(row["has_active_helpdesk"])
        self.assertTrue(row["has_affiliate_links"])
        self.assertEqual(len(row["payment_profiles"]), 1)
        self.assertEqual(Decimal(row["customer_credit"]), Decimal(100))
        self.assertEqual(Decimal(row["customer_unallocated_credit"]), Decimal(70))
        self.assertEqual(
            set(row["billing_price_estimate"]),
            {"total", "current", "tax", "tax_current"},
        )

    @override_config(AFFILIATES_ENABLED=False)
    def test_a_disabled_feature_shows_its_default(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        row = self.get(1, ("has_affiliate_links",))[0][0]

        self.assertFalse(row["has_affiliate_links"])

    def test_an_organization_without_credit_shows_none(self):
        invoices_models.CustomerCredit.objects.filter(
            customer=self.customers[0]
        ).delete()
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        row = self.get(1, ("customer_credit", "customer_unallocated_credit"))[0][0]

        self.assertIsNone(row["customer_credit"])
        self.assertIsNone(row["customer_unallocated_credit"])
