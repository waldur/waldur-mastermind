"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from rest_framework import status, test

from waldur_core.structure.tests.factories import UserFactory
from waldur_digitalocean.tests import factories


class ExternalIPTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(UserFactory(is_staff=True))
        self.url = factories.DropletFactory.get_list_url()

    def test_address_filters(self):
        droplet = factories.DropletFactory(ip_address="192.0.2.7")
        factories.DropletFactory(ip_address="192.0.2.8")

        response = self.client.get(self.url, {"external_ip": "192.0.2.7"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item["uuid"] for item in response.data], [droplet.uuid.hex])

    def test_bad_query_value_is_refused(self):
        for value in ("garbage", "-1", "99999999999999999999"):
            with self.subTest(value=value):
                response = self.client.get(self.url, {"external_ip": value})

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("external_ip", response.data)
