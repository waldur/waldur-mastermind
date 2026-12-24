"""Updating feature flags checks the whole request before it saves (#1909)."""

from django.core.cache import cache
from rest_framework import status, test

from waldur_core.core.models import Feature
from waldur_core.structure.tests.factories import UserFactory

URL = "/api/feature-values/"


class FeatureValuesWrongTypeTest(test.APITestCase):
    def setUp(self):
        Feature.objects.all().delete()
        cache.set("API_CONFIGURATION", "cached")
        self.addCleanup(cache.delete, "API_CONFIGURATION")
        self.client.force_authenticate(UserFactory(is_staff=True))

    def post(self, body):
        return self.client.post(URL, body, format="json")

    def test_wrong_type_saves_nothing(self):
        for body in (
            {"marketplace": {"conceal_prices": True, "catalogue_only": "garbage"}},
            {"user": {"ssh_keys": True}, "marketplace": {"conceal_prices": [1]}},
            {"user": {"ssh_keys": True}, "marketplace": {"conceal_prices": None}},
            {"user": {"ssh_keys": True}, "marketplace": []},
            {"user": {"ssh_keys": True}, "marketplace": None},
            {"user": {"ssh_keys": True}, "marketplace": "x"},
            [],
        ):
            with self.subTest(body=body):
                response = self.post(body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertFalse(Feature.objects.exists())

    def test_wrong_type_names_the_feature(self):
        response = self.post({"marketplace": {"conceal_prices": "garbage"}})

        self.assertIn("conceal_prices", response.data["marketplace"])

    def test_valid_values_are_saved_and_the_configuration_is_reset(self):
        response = self.post(
            {"user": {"ssh_keys": True}, "marketplace": {"conceal_prices": False}}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, "2 features are updated.")
        self.assertEqual(
            dict(Feature.objects.values_list("key", "value")),
            {"user.ssh_keys": True, "marketplace.conceal_prices": False},
        )
        self.assertIsNone(cache.get("API_CONFIGURATION"))

    def test_wrong_type_from_a_user_who_is_not_staff_is_forbidden(self):
        self.client.force_authenticate(UserFactory())

        response = self.post({"marketplace": []})

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
