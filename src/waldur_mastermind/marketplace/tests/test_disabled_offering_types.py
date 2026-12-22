from django.conf import settings
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.configuration.testing import override_config
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog.serializers import OfferingCreateSerializer


class DisabledOfferingTypesTest(test.APITestCase):
    def setUp(self):
        self._original_backends = dict(plugins.manager.backends)
        plugins.manager.register(plugins.PluginSpec(offering_type="Test.Dummy"))

    def tearDown(self):
        plugins.manager.backends = self._original_backends

    def test_disabled_offering_type_is_filtered_from_listing(self):
        self.assertIn("Test.Dummy", plugins.manager.get_offering_types())
        with override_config(DISABLED_OFFERING_TYPES=["Test.Dummy"]):
            self.assertNotIn("Test.Dummy", plugins.manager.get_offering_types())

    def test_validate_type_rejects_disabled_offering_type(self):
        with override_config(DISABLED_OFFERING_TYPES=["Test.Dummy"]):
            serializer = OfferingCreateSerializer()
            with self.assertRaises(ValidationError):
                serializer.validate_type("Test.Dummy")


class DisabledOfferingTypesChoicesTest(test.APITestCase):
    def test_every_registered_offering_type_can_be_disabled(self):
        choices = {
            value
            for value, _ in settings.CONSTANCE_CONFIG_CHOICES["DISABLED_OFFERING_TYPES"]
        }

        self.assertEqual(set(plugins.manager.backends) - choices, set())

    def test_openportal_lexis_and_the_legacy_site_agent_name_are_accepted(self):
        self.client.force_login(UserFactory(is_staff=True))
        types = [
            "Marketplace.OpenPortal",
            "Marketplace.OpenPortalRemote",
            "LEXIS",
            "Marketplace.Slurm",
        ]

        response = self.client.post(
            "/api/override-settings/", {"DISABLED_OFFERING_TYPES": types}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
