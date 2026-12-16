"""An offering component's unit_factor is refused below 1.

The site agent multiplies limits by it and divides usage by it, so 0 writes
zero limits or divides by zero.
"""

from rest_framework import status, test

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import SUPPORT_OFFERING, BillingTypes
from waldur_mastermind.marketplace.tests import factories


class UnitFactorTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        self.component = factories.OfferingComponentFactory(
            offering=self.offering,
            type="cpu",
            billing_type=BillingTypes.USAGE,
            unit_factor=1,
        )
        self.client.force_authenticate(self.fixture.staff)

    def post(self, action, payload):
        return self.client.post(
            factories.OfferingFactory.get_url(self.offering, action), payload
        )

    def create_component(self, **fields):
        return self.post(
            "create_offering_component",
            {
                "type": "gpu",
                "name": "GPU",
                "measured_unit": "hours",
                "billing_type": BillingTypes.USAGE,
                **fields,
            },
        )

    def update_component(self, **fields):
        return self.post(
            "update_offering_component", {"uuid": self.component.uuid.hex, **fields}
        )

    def test_create_refuses_zero(self):
        response = self.create_component(unit_factor=0)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unit_factor", response.data)
        self.assertFalse(self.offering.components.filter(type="gpu").exists())

    def test_update_refuses_a_negative_factor(self):
        response = self.update_component(unit_factor=-1)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unit_factor", response.data)
        self.component.refresh_from_db()
        self.assertEqual(self.component.unit_factor, 1)

    def test_create_accepts_a_factor_of_one_or_more(self):
        response = self.create_component(unit_factor=60)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.offering.components.get(type="gpu").unit_factor, 60)

    def test_update_accepts_a_factor_of_one_or_more(self):
        response = self.update_component(unit_factor=60)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.component.refresh_from_db()
        self.assertEqual(self.component.unit_factor, 60)

    def test_create_defaults_to_one(self):
        response = self.create_component()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.offering.components.get(type="gpu").unit_factor, 1)

    def test_a_stored_zero_does_not_block_an_update_that_leaves_it_out(self):
        models.OfferingComponent.objects.filter(pk=self.component.pk).update(
            unit_factor=0
        )

        response = self.update_component(name="Cores")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.component.refresh_from_db()
        self.assertEqual(self.component.name, "Cores")
        self.assertEqual(self.component.unit_factor, 0)

    def test_offering_create_refuses_a_component_with_zero(self):
        factories.ServiceProviderFactory(customer=self.fixture.customer)

        response = self.client.post(
            factories.OfferingFactory.get_list_url(),
            {
                "name": "offering",
                "category": factories.CategoryFactory.get_url(),
                "customer": structure_factories.CustomerFactory.get_url(
                    self.fixture.customer
                ),
                "type": SUPPORT_OFFERING,
                "components": [
                    {
                        "type": "cores",
                        "name": "Cores",
                        "measured_unit": "hours",
                        "billing_type": BillingTypes.FIXED,
                        "unit_factor": 0,
                    }
                ],
            },
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("unit_factor", response.data["components"][0])
        self.assertFalse(models.Offering.objects.filter(name="offering").exists())
