"""Listing invoices costs the same however many invoices and items there are."""

from decimal import Decimal

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices.tests import factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


class InvoiceListQueriesTest(test.APITestCase):
    PAGE_SIZES = (2, 6)

    def setUp(self):
        self.url = factories.InvoiceFactory.get_list_url()
        for _ in range(max(self.PAGE_SIZES)):
            customer = structure_factories.CustomerFactory()
            project = structure_factories.ProjectFactory(customer=customer)
            credit = factories.CustomerCreditFactory(customer=customer, value=100)
            invoice = factories.InvoiceFactory(customer=customer)
            resource = marketplace_factories.ResourceFactory(project=project)
            plan_component = marketplace_factories.PlanComponentFactory()
            for name, unit_price, item_credit, details in (
                ("b-usage", Decimal(10), None, {}),
                ("a-usage", Decimal(5), None, {}),
                ("c-discount", Decimal(-2), None, {"is_discount": True}),
                ("d-credit", Decimal(-3), credit, {}),
            ):
                factories.InvoiceItemFactory(
                    invoice=invoice,
                    project=project,
                    project_name=project.name,
                    resource=resource,
                    plan_component=plan_component,
                    name=name,
                    quantity=2,
                    unit_price=unit_price,
                    credit=item_credit,
                    details=details,
                )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def get(self, page_size, **params):
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(self.url, {"page_size": page_size, **params})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(context)

    def test_query_count_does_not_depend_on_page_size(self):
        self.get(1)
        small, large = (self.get(size)[1] for size in self.PAGE_SIZES)
        self.assertEqual(small, large)

    def test_items_are_not_loaded_unless_a_field_reads_them(self):
        with CaptureQueriesContext(connection) as context:
            self.client.get(self.url, {"field": ["uuid", "number"]})
        self.assertFalse(
            [q for q in context if 'FROM "invoices_invoiceitem"' in q["sql"]]
        )

    def test_item_totals_alone_do_not_load_the_items(self):
        with CaptureQueriesContext(connection) as context:
            response = self.client.get(self.url, {"field": ["compensations"]})

        self.assertEqual(response.data[0], {"compensations": Decimal(-6)})
        queries = [q["sql"] for q in context if "invoices_invoiceitem" in q["sql"]]
        self.assertEqual(len(queries), 1)
        self.assertIn("GROUP BY", queries[0])

    def test_an_invoice_without_items_totals_zero(self):
        invoice = factories.InvoiceFactory()

        response = self.client.get(factories.InvoiceFactory.get_url(invoice))

        for field in ("compensations", "incurred_costs", "volume_discounts"):
            self.assertEqual(response.data[field], 0)

    def test_totals_and_order_of_items(self):
        for invoice in self.get(2)[0]:
            self.assertEqual(
                [item["name"] for item in invoice["items"]],
                ["a-usage", "b-usage", "c-discount", "d-credit"],
            )
            self.assertEqual(invoice["compensations"], Decimal(-6))
            self.assertEqual(invoice["incurred_costs"], Decimal(26))
            self.assertEqual(invoice["volume_discounts"], Decimal(-4))
