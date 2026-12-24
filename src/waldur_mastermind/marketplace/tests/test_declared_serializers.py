"""The request serializer named in the API schema is the one that runs (#1910)."""

from uuid import uuid4

from rest_framework import status, test

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.tests import factories


class RemoveFromOfferingTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)
        # Action, the field that names what to remove, and what must stay.
        self.cases = (
            (
                "remove_offering_component",
                "uuid",
                factories.OfferingComponentFactory(offering=self.offering, type="gpu"),
            ),
            (
                "remove_partition",
                "partition_uuid",
                factories.OfferingPartitionFactory(offering=self.offering),
            ),
            (
                "remove_qos",
                "qos_uuid",
                factories.SlurmOfferingQoSFactory(offering=self.offering),
            ),
            (
                "remove_software_catalog",
                "offering_catalog_uuid",
                factories.OfferingSoftwareCatalogFactory(offering=self.offering),
            ),
        )

    def post(self, action, body):
        return self.client.post(
            factories.OfferingFactory.get_url(self.offering, action), body
        )

    def assert_kept(self, item):
        self.assertTrue(type(item).objects.filter(pk=item.pk).exists())

    def test_declared_serializer_checks_the_uuid(self):
        self.client.force_authenticate(self.fixture.staff)

        for action, field, item in self.cases:
            for body in (
                {},
                *({field: value} for value in (None, "", "abc", [item.uuid.hex], {})),
            ):
                with self.subTest(action=action, body=body):
                    response = self.post(action, body)

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn(field, response.data)
            self.assert_kept(item)

    def test_declared_serializer_keeps_404_for_an_unknown_uuid(self):
        self.client.force_authenticate(self.fixture.staff)

        for action, field, item in self.cases:
            with self.subTest(action=action):
                response = self.post(action, {field: uuid4().hex})

                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self.assert_kept(item)

    def test_declared_serializer_does_not_come_before_the_permission(self):
        self.client.force_authenticate(self.fixture.member)

        for action, field, item in self.cases:
            with self.subTest(action=action):
                response = self.post(action, {field: "abc"})

                self.assertIn(
                    response.status_code,
                    (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                )
                self.assert_kept(item)
