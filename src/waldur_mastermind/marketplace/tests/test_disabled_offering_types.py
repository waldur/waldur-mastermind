from unittest import mock

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.configuration.testing import override_config
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog.serializers import OfferingCreateSerializer
from waldur_mastermind.marketplace.enums import BASIC_OFFERING
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings


class DisabledOfferingTypesTest(test.APITestCase):
    def test_disabled_offering_type_is_filtered_from_listing(self):
        self.assertIn(BASIC_OFFERING, plugins.manager.get_offering_types())
        with override_config(DISABLED_OFFERING_TYPES=[BASIC_OFFERING]):
            self.assertNotIn(BASIC_OFFERING, plugins.manager.get_offering_types())

    def test_the_default_applies_without_a_database(self):
        # As while the OpenAPI schema is generated.
        with mock.patch.object(
            OfferingAccessSettings, "load", side_effect=ImproperlyConfigured
        ):
            self.assertIn(BASIC_OFFERING, plugins.manager.get_offering_types())

    def test_validate_type_rejects_disabled_offering_type(self):
        with override_config(DISABLED_OFFERING_TYPES=[BASIC_OFFERING]):
            serializer = OfferingCreateSerializer()
            with self.assertRaises(ValidationError):
                serializer.validate_type(BASIC_OFFERING)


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
