"""The Django admin writes offerings through the catalog commands (#1493)."""

from unittest import mock

from django.contrib import admin
from django.test import TestCase

from waldur_mastermind.marketplace import admin as marketplace_admin
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import services as catalog_services
from waldur_mastermind.marketplace.tests import factories


class OfferingAdminWritesTest(TestCase):
    def setUp(self):
        self.admin = marketplace_admin.OfferingAdmin(models.Offering, admin.site)
        self.offering = factories.OfferingFactory(name="Before")

    def test_a_change_form_save_goes_through_the_command(self):
        self.offering.name = "After"

        with mock.patch.object(
            catalog_services,
            "save_offering_from_admin",
            wraps=catalog_services.save_offering_from_admin,
        ) as save:
            self.admin.save_model(None, self.offering, form=None, change=True)

        save.assert_called_once_with(offering=self.offering)
        self.offering.refresh_from_db()
        self.assertEqual(self.offering.name, "After")

    def test_a_delete_goes_through_the_command(self):
        with mock.patch.object(
            catalog_services,
            "delete_offering_from_admin",
            wraps=catalog_services.delete_offering_from_admin,
        ) as delete:
            self.admin.delete_model(None, self.offering)

        delete.assert_called_once_with(offering=self.offering)
        self.assertFalse(models.Offering.objects.filter(pk=self.offering.pk).exists())

    def test_deleting_the_selection_goes_through_the_command(self):
        other = factories.OfferingFactory()
        selected = models.Offering.objects.filter(pk__in=[self.offering.pk, other.pk])

        with mock.patch.object(
            catalog_services,
            "delete_offerings_from_admin",
            wraps=catalog_services.delete_offerings_from_admin,
        ) as delete:
            self.admin.delete_queryset(None, selected)

        delete.assert_called_once()
        self.assertFalse(
            models.Offering.objects.filter(pk__in=[self.offering.pk, other.pk]).exists()
        )
