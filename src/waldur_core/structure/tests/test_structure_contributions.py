"""Constant query-count and value tests for structure serializer contributions.

Pins the batch-loading behavior migrated in #1762:
- CustomerSerializer: vat_percent, vat_rule (invoices.customer_vat)
- PermissionProjectSerializer: resource_count (marketplace.project_resource_count)
- UserSerializer: has_passkey, passkey_count (passkeys.user_passkeys)
- AccessSubnetSerializer: scoped_offerings / offerings (marketplace.access_subnet_scoped_offerings)
"""

from django.conf import settings
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.passkeys.tests.factories import PasskeyCredentialFactory
from waldur_core.passkeys.tests.helpers import enable_passkeys
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.invoices import models as invoices_models
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories


@override_settings(
    WALDUR_INVOICES={
        **settings.WALDUR_INVOICES,
        "ISSUER_DETAILS": {"country_code": "EE"},
    }
)
class CustomerVatContributionTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        invoices_models.VATRate.objects.update_or_create(
            country="EE", defaults={"rate": 24}
        )
        for i in range(max(self.PAGE_SIZES)):
            structure_factories.CustomerFactory(
                name=f"vat-customer-{i:02d}",
                country="EE",
            )

    def _get(self, page_size, fields=("vat_percent", "vat_rule")):
        params = [("page_size", page_size), ("o", "name"), ("field", "uuid")]
        params += [("field", name) for name in fields]
        url = structure_factories.CustomerFactory.get_list_url()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    @override_config(VAT_TAXATION_ENABLED=True, VAT_OSS_ENABLED=False)
    def test_vat_fields_cost_the_same_for_any_page_size(self):
        self.client.force_authenticate(self.staff)
        self._get(1)
        small_rows, small_q = self._get(self.PAGE_SIZES[0])
        large_rows, large_q = self._get(self.PAGE_SIZES[1])
        self.assertEqual(small_q, large_q)
        for row in large_rows:
            self.assertEqual(row["vat_percent"], "24.00")
            self.assertIsNotNone(row["vat_rule"])

    @override_config(VAT_TAXATION_ENABLED=False)
    def test_vat_fields_return_none_when_disabled(self):
        self.client.force_authenticate(self.staff)
        rows, _ = self._get(self.PAGE_SIZES[0])
        for row in rows:
            self.assertIsNone(row["vat_percent"])
            self.assertIsNone(row["vat_rule"])


class PermissionProjectResourceCountContributionTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.customer = structure_factories.CustomerFactory(name="proj-customer")
        self.offering = marketplace_factories.OfferingFactory()
        self.projects = []
        self.expected_counts = {}
        for i in range(max(self.PAGE_SIZES)):
            project = structure_factories.ProjectFactory(
                customer=self.customer, name=f"p-{i:02d}"
            )
            active_count = (i % 3) + 1
            for _ in range(active_count):
                marketplace_factories.ResourceFactory(
                    project=project,
                    offering=self.offering,
                    state=ResourceStates.OK,
                )
            # Terminated resource must not be counted.
            marketplace_factories.ResourceFactory(
                project=project,
                offering=self.offering,
                state=ResourceStates.TERMINATED,
            )
            self.projects.append(project)
            self.expected_counts[project.uuid.hex] = active_count

    def _serialize(self, page_size):
        from rest_framework.request import Request
        from rest_framework.test import APIRequestFactory

        from waldur_core.structure.serializers import PermissionProjectSerializer

        django_request = APIRequestFactory().get("/")
        django_request.user = self.staff
        request = Request(django_request)
        with CaptureQueriesContext(connection) as queries:
            data = PermissionProjectSerializer(
                self.projects[:page_size],
                many=True,
                context={"request": request},
            ).data
        return data, len(queries)

    def test_permission_project_resource_count_is_constant_across_page_sizes(self):
        self._serialize(1)
        _, small_q = self._serialize(self.PAGE_SIZES[0])
        large_rows, large_q = self._serialize(self.PAGE_SIZES[1])
        self.assertEqual(small_q, large_q)
        self.assertEqual(len(large_rows), self.PAGE_SIZES[1])
        for row in large_rows:
            self.assertEqual(row["resource_count"], self.expected_counts[row["uuid"]])


class UserPasskeyContributionTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.staff = structure_factories.UserFactory(
            is_staff=True, username="z-staff-passkey"
        )
        self.expected = {}
        for i in range(max(self.PAGE_SIZES)):
            user = structure_factories.UserFactory(username=f"a-passkey-user-{i:02d}")
            active_count = i % 3
            for _ in range(active_count):
                PasskeyCredentialFactory(user=user, is_active=True)
            # Revoked passkey must not be counted.
            PasskeyCredentialFactory(user=user, is_active=False)
            self.expected[user.uuid.hex] = active_count

    def _get(self, page_size):
        params = [
            ("page_size", page_size),
            ("o", "username"),
            ("field", "uuid"),
            ("field", "has_passkey"),
            ("field", "passkey_count"),
        ]
        url = structure_factories.UserFactory.get_list_url()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    @enable_passkeys()
    def test_user_passkey_fields_cost_the_same_for_any_page_size(self):
        self.client.force_authenticate(self.staff)
        self._get(1)
        _, small_q = self._get(self.PAGE_SIZES[0])
        large_rows, large_q = self._get(self.PAGE_SIZES[1])
        self.assertEqual(small_q, large_q)
        for row in large_rows:
            expected_count = self.expected[row["uuid"]]
            self.assertEqual(row["passkey_count"], expected_count)
            self.assertEqual(row["has_passkey"], expected_count > 0)

    @enable_passkeys()
    def test_user_me_endpoint_exposes_passkey_fields(self):
        user = structure_factories.UserFactory(username="me-passkey-user")
        PasskeyCredentialFactory(user=user, is_active=True)
        PasskeyCredentialFactory(user=user, is_active=True)
        self.client.force_authenticate(user)
        response = self.client.get("/api/users/me/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["has_passkey"])
        self.assertEqual(response.data["passkey_count"], 2)

    @override_waldur_core_settings(AUTHENTICATION_METHODS=["LOCAL_SIGNIN"])
    def test_passkey_fields_return_defaults_without_query_when_disabled(self):
        self.client.force_authenticate(self.staff)
        self._get(1)
        with CaptureQueriesContext(connection) as queries:
            rows, _ = self._get(self.PAGE_SIZES[1])
        self.assertFalse(any("passkeys_passkeycredential" in q["sql"] for q in queries))
        for row in rows:
            self.assertFalse(row["has_passkey"])
            self.assertEqual(row["passkey_count"], 0)


class AccessSubnetScopedOfferingsContributionTest(test.APITestCase):
    PAGE_SIZES = (2, 8)

    def setUp(self):
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.live_offering = marketplace_factories.OfferingFactory(name="Live Offering")
        self.dormant_offering = marketplace_factories.OfferingFactory(
            name="Dormant Offering"
        )
        for i in range(max(self.PAGE_SIZES)):
            customer = structure_factories.CustomerFactory(
                name=f"subnet-customer-{i:02d}"
            )
            project = structure_factories.ProjectFactory(customer=customer)
            marketplace_factories.ResourceFactory(
                project=project,
                offering=self.live_offering,
                state=ResourceStates.OK,
            )
            marketplace_factories.ResourceFactory(
                project=project,
                offering=self.dormant_offering,
                state=ResourceStates.TERMINATED,
            )
            subnet = structure_factories.AccessSubnetFactory(
                customer=customer, inet=f"10.0.{i}.1/32"
            )
            catalog_models.AccessSubnetOfferingScope.objects.create(
                access_subnet=subnet, offering=self.live_offering
            )
            catalog_models.AccessSubnetOfferingScope.objects.create(
                access_subnet=subnet, offering=self.dormant_offering
            )

    def _get(self, page_size):
        url = structure_factories.AccessSubnetFactory.get_list_url()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, {"page_size": page_size})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def test_access_subnet_scoped_offerings_cost_the_same_for_any_page_size(self):
        self.client.force_authenticate(self.staff)
        self._get(1)
        _, small_q = self._get(self.PAGE_SIZES[0])
        large_rows, large_q = self._get(self.PAGE_SIZES[1])
        self.assertEqual(small_q, large_q)
        for row in large_rows:
            self.assertEqual(
                set(row["offerings"]),
                {self.live_offering.uuid.hex, self.dormant_offering.uuid.hex},
            )
            by_uuid = {item["uuid"]: item for item in row["scoped_offerings"]}
            self.assertTrue(by_uuid[self.live_offering.uuid.hex]["has_live_resources"])
            self.assertFalse(
                by_uuid[self.dormant_offering.uuid.hex]["has_live_resources"]
            )
