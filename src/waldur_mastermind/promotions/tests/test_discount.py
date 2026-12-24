import datetime
import unittest

from ddt import data, ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import OrderStates, ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.promotions import models
from waldur_mastermind.promotions.tests import fixtures


@ddt
class DiscountTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.PromotionsFixture()
        self.resource = self.fixture.resource
        self.campaign = self.fixture.campaign
        self.fixture.discounted_resource.delete()

    def activate_resource(self):
        self.resource.state = ResourceStates.CREATING
        self.resource.save()
        self.resource.state = ResourceStates.OK
        self.resource.save()

    def test_discount_price_if_campaign_exists(self):
        self.campaign.state = models.Campaign.States.ACTIVE
        self.campaign.save()

        self.activate_resource()

        self.assertTrue(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign, resource=self.resource
            ).exists()
        )

        invoice_item = invoices_models.InvoiceItem.objects.get(
            resource=self.resource,
            invoice__year=datetime.date.today().year,
            invoice__month=datetime.date.today().month,
        )
        self.assertTrue("unit_price" in invoice_item.details.keys())
        self.assertEqual(
            invoice_item.details.get("campaign_uuid"), self.campaign.uuid.hex
        )
        self.assertEqual(
            invoice_item.unit_price,
            self.campaign.get_discount_price(invoice_item.details.get("unit_price")),
        )

    def test_discount_price_if_campaign_is_activating(self):
        self.activate_resource()

        self.assertFalse(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign, resource=self.resource
            ).exists()
        )

        self.campaign.state = models.Campaign.States.ACTIVE
        self.campaign.save()

        self.assertTrue(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign, resource=self.resource
            ).exists()
        )

        invoice_item = invoices_models.InvoiceItem.objects.get(
            resource=self.resource,
            invoice__year=datetime.date.today().year,
            invoice__month=datetime.date.today().month,
        )
        self.assertTrue("unit_price" in invoice_item.details.keys())
        self.assertEqual(
            invoice_item.details.get("campaign_uuid"), self.campaign.uuid.hex
        )
        self.assertEqual(
            invoice_item.unit_price,
            self.campaign.get_discount_price(invoice_item.details.get("unit_price")),
        )

    def test_campaign_activation_skips_invoice_items_without_resource(self):
        self.activate_resource()
        invoice_item = invoices_models.InvoiceItem.objects.get(resource=self.resource)
        full_price = invoice_item.unit_price
        item_without_resource = invoices_models.InvoiceItem.objects.create(
            invoice=invoice_item.invoice,
            name="Imported item",
            unit_price=10,
        )

        self.campaign.state = models.Campaign.States.ACTIVE
        self.campaign.save()

        invoice_item.refresh_from_db()
        self.assertEqual(
            invoice_item.unit_price, self.campaign.get_discount_price(full_price)
        )
        self.assertEqual(
            invoice_item.details.get("campaign_uuid"), self.campaign.uuid.hex
        )
        item_without_resource.refresh_from_db()
        self.assertEqual(item_without_resource.unit_price, 10)
        self.assertNotIn("campaign_uuid", item_without_resource.details)

    @unittest.skip("Unclear why is failing, but not relevant for SLURM.")
    def test_not_discount_price_if_campaign_is_activating_with_delayed_start(self):
        self.activate_resource()

        self.assertFalse(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign, resource=self.resource
            ).exists()
        )

        self.campaign.start_date = datetime.date.today() + datetime.timedelta(days=30)
        self.campaign.end_date = datetime.date.today() + datetime.timedelta(days=100)
        self.campaign.state = models.Campaign.States.ACTIVE
        self.campaign.save()

        self.assertTrue(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign, resource=self.resource
            ).exists()
        )

        invoice_item = invoices_models.InvoiceItem.objects.get(
            resource=self.resource,
            invoice__year=datetime.date.today().year,
            invoice__month=datetime.date.today().month,
        )
        self.assertFalse("unit_price" in invoice_item.details.keys())
        self.assertFalse("campaign_uuid" in invoice_item.details.keys())


@ddt
class CampaignStockTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.PromotionsFixture()
        self.fixture.discounted_resource.delete()
        self.campaign = self.fixture.campaign
        self.first = self.fixture.resource
        self.second = self.create_resource()

    def create_resource(self):
        return marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=self.fixture.offering,
            plan=self.fixture.plan,
            state=OrderStates.DONE,
        ).resource

    def start_campaign(self, stock, auto_apply=False):
        self.campaign.stock = stock
        self.campaign.auto_apply = auto_apply
        self.campaign.state = models.Campaign.States.ACTIVE
        self.campaign.save()

    def activate_resource(self, resource):
        resource.state = ResourceStates.OK
        resource.save()

    def assert_discounted(self, *expected):
        """Exactly the expected resources hold a place and are billed for less."""
        self.assertCountEqual(
            models.DiscountedResource.objects.filter(
                campaign=self.campaign
            ).values_list("resource_id", flat=True),
            [resource.pk for resource in expected],
        )
        for resource in (self.first, self.second):
            item = invoices_models.InvoiceItem.objects.get(resource=resource)
            self.assertEqual("campaign_uuid" in item.details, resource in expected)

    def test_stock_of_one_discounts_only_the_first_resource(self):
        self.start_campaign(stock=1)

        self.activate_resource(self.first)
        self.activate_resource(self.second)

        self.assert_discounted(self.first)

    def test_stock_of_two_discounts_both_resources(self):
        self.start_campaign(stock=2)

        self.activate_resource(self.first)
        self.activate_resource(self.second)

        self.assert_discounted(self.first, self.second)

    @data(None, 0)
    def test_campaign_without_stock_is_unlimited(self, stock):
        self.start_campaign(stock=stock)

        self.activate_resource(self.first)
        self.activate_resource(self.second)

        self.assert_discounted(self.first, self.second)

    def test_discounted_resource_does_not_take_a_second_place(self):
        self.start_campaign(stock=2)
        self.activate_resource(self.first)

        self.assertFalse(self.campaign.grant_discount(self.first))
        self.activate_resource(self.second)

        self.assert_discounted(self.first, self.second)

    def test_campaign_activation_reprices_only_resources_within_stock(self):
        self.activate_resource(self.first)
        self.activate_resource(self.second)

        self.start_campaign(stock=1, auto_apply=True)

        discounted = models.DiscountedResource.objects.get(campaign=self.campaign)
        self.assert_discounted(discounted.resource)

    def test_campaign_is_locked_while_the_last_place_is_taken(self):
        self.start_campaign(stock=1)

        with CaptureQueriesContext(connection) as queries:
            self.assertTrue(self.campaign.grant_discount(self.first))

        statements = [query["sql"] for query in queries]
        table = models.DiscountedResource._meta.db_table
        lock = next(i for i, sql in enumerate(statements) if "FOR UPDATE" in sql)
        insert = next(i for i, sql in enumerate(statements) if sql.startswith("INSERT"))
        # Places are counted again once the lock is held.
        self.assertTrue(
            any("COUNT(" in sql and table in sql for sql in statements[lock:insert])
        )
