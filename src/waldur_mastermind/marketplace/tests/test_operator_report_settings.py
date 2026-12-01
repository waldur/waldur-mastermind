import yaml
from django.urls import reverse
from rest_framework import status, test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.tests import factories, fixtures

OPTION = "include_purchase_orders_in_operator_report"


class OperatorReportPurchaseOrderToggleTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)

    def _update(self, user, plugin_options):
        self.client.force_authenticate(user)
        url = factories.OfferingFactory.get_url(self.offering, "update_integration")
        return self.client.post(url, {"plugin_options": plugin_options})

    def test_staff_can_enable_operator_report_po_toggle(self):
        response = self._update(self.fixture.staff, {OPTION: True})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertIs(self.offering.plugin_options[OPTION], True)

    def test_owner_cannot_enable_operator_report_po_toggle(self):
        response = self._update(self.fixture.owner, {OPTION: True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("plugin_options", response.data)
        self.offering.refresh_from_db()
        self.assertNotIn(OPTION, self.offering.plugin_options)

    def test_owner_update_keeping_existing_value_is_allowed(self):
        self.offering.plugin_options[OPTION] = True
        self.offering.save()

        response = self._update(
            self.fixture.owner, {OPTION: True, "enable_purchase_order_upload": True}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class OperatorReportEmailsSettingTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(structure_fixtures.ProjectFixture().staff)

    def test_operator_report_emails_rejects_malformed(self):
        response = self.client.post(
            "/api/override-settings/",
            {"OPERATOR_REPORT_EMAILS": "finance@example.com, not-an-email"},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("not-an-email", str(response.data["OPERATOR_REPORT_EMAILS"]))

    def test_operator_report_max_email_size_must_be_positive(self):
        response = self.client.post(
            "/api/override-settings/",
            {"OPERATOR_REPORT_MAX_EMAIL_SIZE_MB": 0},
            format="json",
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("OPERATOR_REPORT_MAX_EMAIL_SIZE_MB", response.data)


class OperatorReportPurchaseOrderToggleImportTest(test.APITestCase):
    """An offering import replaces plugin_options too, so it is held to the
    same staff-only rule as update_integration."""

    def setUp(self):
        # Same setup as test_offering_export_import, which owners can import with.
        self.fixture = fixtures.MarketplaceFixture()
        self.customer = self.fixture.customer
        factories.ServiceProviderFactory(customer=self.customer)
        self.customer.add_user(self.fixture.owner, CustomerRole.OWNER)
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_OFFERING)
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        # Overwriting an offering takes what update_overview takes.
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.category = factories.CategoryFactory(title="Storage")
        self.offering = self.fixture.offering
        self.offering.name = "Storage"
        self.offering.category = self.category
        self.offering.customer = self.customer
        self.offering.state = models.Offering.States.DRAFT
        self.offering.save()
        self.offering.add_user(self.fixture.owner, OfferingRole.MANAGER)

    def _import(self, user, plugin_options, overwrite=True):
        self.client.force_authenticate(user)
        return self.client.post(
            reverse("marketplace-provider-offering-import-offering"),
            {
                "customer": self.customer.uuid.hex,
                "category": self.category.title,
                "overwrite_existing": overwrite,
                "offering_data": yaml.safe_dump(
                    {
                        "offering": {"name": "Storage"},
                        "plugin_options": plugin_options,
                    }
                ),
            },
        )

    def test_owner_cannot_set_toggle_by_import(self):
        response = self._import(self.fixture.owner, {OPTION: True})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.offering.refresh_from_db()
        self.assertNotIn(OPTION, self.offering.plugin_options)

    def test_owner_import_without_key_keeps_staff_set_toggle(self):
        self.offering.plugin_options = {OPTION: True}
        self.offering.save()

        response = self._import(
            self.fixture.owner, {"enable_purchase_order_upload": True}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertIs(self.offering.plugin_options[OPTION], True)

    def test_staff_can_set_toggle_by_import(self):
        response = self._import(self.fixture.staff, {OPTION: True})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertIs(self.offering.plugin_options[OPTION], True)
