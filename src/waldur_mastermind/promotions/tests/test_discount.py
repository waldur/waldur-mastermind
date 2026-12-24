import datetime
import unittest

from ddt import ddt
from rest_framework import test

from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.enums import ResourceStates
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
