from ddt import data, ddt
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test
from rest_framework.reverse import reverse

from waldur_core.configuration.testing import override_config
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import BOOKING_OFFERING, SUPPORT_OFFERING
from waldur_mastermind.marketplace.tests import factories


class SupplierDetailsTest(test.APITestCase):
    def setUp(self):
        self.provider_customer = structure_factories.CustomerFactory(
            name="Supplier Ltd",
            address="Main street 1, Tartu",
            street="Main street",
            house_nr="1",
            city="Tartu",
            postal="50090",
            country="EE",
            phone_number="+372 5555 5555",
            email="billing@supplier.example.com",
            vat_code="EE123456789",
            registration_code="12345678",
            contact_details="Fax: +372 1111 1111\nDepartment: Finance",
        )
        self.service_provider = factories.ServiceProviderFactory(
            customer=self.provider_customer
        )
        self.offering = factories.OfferingFactory(
            customer=self.provider_customer, shared=True
        )
        factories.PlanFactory(offering=self.offering)

        # A consumer in another organization.
        self.consumer = structure_fixtures.ProjectFixture()
        self.resource = factories.ResourceFactory(
            offering=self.offering, project=self.consumer.project
        )
        self.client.force_authenticate(self.consumer.admin)

    def enable(self):
        self.service_provider.show_supplier_details = True
        self.service_provider.save(update_fields=["show_supplier_details"])

    def get_public_offering(self):
        response = self.client.get(
            factories.OfferingFactory.get_public_url(self.offering)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["supplier_details"]

    def get_resource_offering(self):
        response = self.client.get(
            factories.ResourceFactory.get_url(self.resource, action="offering")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["supplier_details"]

    def test_disabled_by_default(self):
        self.assertFalse(self.service_provider.show_supplier_details)
        self.assertIsNone(self.get_public_offering())
        self.assertIsNone(self.get_resource_offering())

    def test_disabled_in_public_offering_list(self):
        response = self.client.get(factories.OfferingFactory.get_public_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = [r for r in response.data if r["uuid"] == self.offering.uuid.hex]
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0]["supplier_details"])

    def test_enabled_shows_all_set_fields(self):
        self.enable()
        expected = {
            "name": "Supplier Ltd",
            "address": "Main street 1, Tartu",
            "street": "Main street",
            "house_nr": "1",
            "city": "Tartu",
            "postal": "50090",
            "country": "EE",
            "phone_number": "+372 5555 5555",
            "email": "billing@supplier.example.com",
            "vat_code": "EE123456789",
            "registration_code": "12345678",
            "contact_details": "Fax: +372 1111 1111\nDepartment: Finance",
        }
        self.assertEqual(self.get_public_offering(), expected)
        self.assertEqual(self.get_resource_offering(), expected)

    def test_enabled_in_public_offering_list(self):
        self.enable()
        response = self.client.get(factories.OfferingFactory.get_public_list_url())
        rows = [r for r in response.data if r["uuid"] == self.offering.uuid.hex]
        self.assertEqual(rows[0]["supplier_details"]["name"], "Supplier Ltd")

    def test_empty_fields_are_left_out(self):
        self.enable()
        self.provider_customer.address = ""
        self.provider_customer.street = ""
        self.provider_customer.house_nr = ""
        self.provider_customer.phone_number = ""
        self.provider_customer.contact_details = ""
        self.provider_customer.vat_code = ""
        self.provider_customer.registration_code = ""
        self.provider_customer.save()
        expected = {
            "name": "Supplier Ltd",
            "city": "Tartu",
            "postal": "50090",
            "country": "EE",
            "email": "billing@supplier.example.com",
        }
        self.assertEqual(self.get_public_offering(), expected)
        self.assertEqual(self.get_resource_offering(), expected)

    @override_config(ANONYMOUS_USER_CAN_VIEW_OFFERINGS=True)
    def test_hidden_from_anonymous_visitors(self):
        self.enable()
        self.client.force_authenticate(None)
        response = self.client.get(
            factories.OfferingFactory.get_public_url(self.offering)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["supplier_details"])

    def test_offering_without_service_provider(self):
        offering = factories.OfferingFactory(shared=True)
        factories.PlanFactory(offering=offering)
        response = self.client.get(factories.OfferingFactory.get_public_url(offering))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data["supplier_details"])


@ddt
class SupplierDetailsToggleTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.service_provider = factories.ServiceProviderFactory(
            customer=self.fixture.customer
        )
        self.url = factories.ServiceProviderFactory.get_url(self.service_provider)

    @data("staff", "owner")
    def test_provider_editor_can_toggle(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.patch(self.url, {"show_supplier_details": True})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["show_supplier_details"])
        self.service_provider.refresh_from_db()
        self.assertTrue(self.service_provider.show_supplier_details)

    @data("user", "admin", "manager", "customer_support")
    def test_others_can_not_toggle(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.patch(self.url, {"show_supplier_details": True})
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.service_provider.refresh_from_db()
        self.assertFalse(self.service_provider.show_supplier_details)

    def test_unrelated_owner_can_not_toggle(self):
        other = structure_fixtures.CustomerFixture()
        self.client.force_authenticate(other.owner)
        response = self.client.patch(self.url, {"show_supplier_details": True})
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(
            models.ServiceProvider.objects.get(
                pk=self.service_provider.pk
            ).show_supplier_details
        )


class SupplierDetailsQueryCountTest(test.APITestCase):
    """Showing supplier details costs no query per listed offering."""

    def setUp(self):
        self.consumer = structure_fixtures.ProjectFixture()
        self.client.force_authenticate(self.consumer.admin)

    def add_offerings(self, count, offering_type):
        for _ in range(count):
            service_provider = factories.ServiceProviderFactory(
                show_supplier_details=True
            )
            offering = factories.OfferingFactory(
                customer=service_provider.customer, shared=True, type=offering_type
            )
            factories.PlanFactory(offering=offering)

    def provider_queries(self, url):
        """Rows listed, and the queries reading service providers on their own."""
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(all(row["supplier_details"] for row in response.data))
        provider_reads = [
            q
            for q in queries.captured_queries
            if 'FROM "marketplace_serviceprovider"' in q["sql"]
        ]
        return len(response.data), len(provider_reads)

    def assert_no_extra_queries(self, url, offering_type=SUPPORT_OFFERING):
        self.add_offerings(1, offering_type)
        rows, few = self.provider_queries(url)
        self.assertEqual(rows, 1)
        self.add_offerings(3, offering_type)
        rows, many = self.provider_queries(url)
        self.assertEqual(rows, 4)
        self.assertEqual(few, many)

    def test_public_offering_list(self):
        self.assert_no_extra_queries(factories.OfferingFactory.get_public_list_url())

    def test_booking_offering_list(self):
        # Booking offerings are listed to their owners and to staff.
        self.client.force_authenticate(self.consumer.staff)
        self.assert_no_extra_queries(
            "http://testserver" + reverse("booking-offering-list"), BOOKING_OFFERING
        )
