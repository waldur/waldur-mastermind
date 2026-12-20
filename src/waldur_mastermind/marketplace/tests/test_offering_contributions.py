"""What other domains show on an offering's details costs the same for any
page size, keeps its place in the API, and the provider's integration status
stays off the public details.

The fields are contributions (``waldur_core.core.contributions``): software
catalogs, SLURM partitions and QoS profiles (slots in catalog's Meta.fields),
integration status, OpenStack's config_drive default and promotion campaigns.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.core import contributions
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.booking import serializers as booking_serializers
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import OfferingStates
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.promotions import models as promotions_models
from waldur_mastermind.promotions.tests import factories as promotions_factories

PROVIDER_FIELDS = (
    "software_catalogs",
    "partitions",
    "qos_profiles",
    "integration_status",
)
PUBLIC_FIELDS = (
    "software_catalogs",
    "partitions",
    "qos_profiles",
    "config_drive_default",
    "promotion_campaigns",
)


class OfferingContributionsTest(test.APITransactionTestCase):
    PAGE_SIZES = (2, 5)

    def setUp(self):
        customer = structure_factories.CustomerFactory()
        provider = factories.ServiceProviderFactory(customer=customer)
        campaign = promotions_factories.CampaignFactory(
            service_provider=provider, state=promotions_models.Campaign.States.ACTIVE
        )
        for i in range(max(self.PAGE_SIZES)):
            offering = factories.OfferingFactory(
                customer=customer,
                shared=True,
                billable=True,
                state=OfferingStates.ACTIVE,
                name=f"offering-{i:02d}",
            )
            for _ in range(2):
                factories.OfferingSoftwareCatalogFactory(offering=offering)
            qos = factories.SlurmOfferingQoSFactory(offering=offering)
            partition = factories.OfferingPartitionFactory(offering=offering)
            factories.SlurmPartitionQoSFactory(partition=partition, qos=qos)
            factories.IntegrationStatusFactory(offering=offering)
            campaign.offerings.add(offering)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def get(self, url, fields, page_size):
        params = [("page_size", page_size), ("o", "name"), ("field", "uuid")]
        params += [("field", name) for name in fields]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def assert_page_size_costs_nothing(self, url, fields):
        self.get(url, fields, 1)  # warm the caches a first request fills
        _, small = self.get(url, fields, self.PAGE_SIZES[0])
        _, large = self.get(url, fields, self.PAGE_SIZES[1])
        self.assertEqual(small, large)

    def test_offering_lists_cost_the_same_for_any_page_size(self):
        for url, fields in (
            ("/api/marketplace-provider-offerings/", PROVIDER_FIELDS),
            ("/api/marketplace-public-offerings/", PUBLIC_FIELDS),
        ):
            with self.subTest(url=url):
                self.assert_page_size_costs_nothing(url, fields)

    def test_values(self):
        rows, _ = self.get("/api/marketplace-provider-offerings/", PROVIDER_FIELDS, 1)
        row = rows[0]
        self.assertEqual(len(row["software_catalogs"]), 2)
        self.assertEqual(row["software_catalogs"][0]["package_count"], 0)
        self.assertEqual(len(row["partitions"]), 1)
        self.assertEqual(len(row["qos_profiles"]), 1)
        self.assertEqual(len(row["integration_status"]), 1)

        rows, _ = self.get("/api/marketplace-public-offerings/", PUBLIC_FIELDS, 1)
        self.assertEqual(len(rows[0]["promotion_campaigns"]), 1)
        self.assertFalse(rows[0]["config_drive_default"])

    def test_slots_keep_their_place(self):
        response = self.client.get(
            "/api/marketplace-provider-offerings/", {"page_size": 1}
        )
        keys = list(response.data[0])
        listed = catalog_serializers.ProviderOfferingDetailsSerializer.Meta.fields
        for name in ("software_catalogs", "partitions", "qos_profiles"):
            before = listed[listed.index(name) - 1]
            self.assertEqual(keys[keys.index(name) - 1], before)

    def test_integration_status_stays_off_the_public_details(self):
        provider = self.client.get(
            "/api/marketplace-provider-offerings/", {"page_size": 1}
        )
        public = self.client.get("/api/marketplace-public-offerings/", {"page_size": 1})
        self.assertIn("integration_status", provider.data[0])
        self.assertNotIn("integration_status", public.data[0])

    def test_public_only_fields_stay_off_subclasses(self):
        # booking's offering extends the public details, as the signal never
        # reached it.
        bound = {
            name
            for name, _, _ in contributions.registry.bound_fields(
                booking_serializers.OfferingSerializer
            )
        }
        self.assertTrue({"software_catalogs", "partitions"} <= bound)
        self.assertFalse(
            {"config_drive_default", "promotion_campaigns", "integration_status"}
            & bound
        )
