"""Query parameters with an unexpected value answer 400, not 500 (#1911)."""

from rest_framework import status, test

from waldur_openstack.tests import factories, fixtures


class IPAddressTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.OpenStackFixture()
        self.client.force_authenticate(self.fixture.staff)
        port = factories.PortFactory(
            instance=self.fixture.instance,
            subnet=self.fixture.subnet,
            network=self.fixture.network,
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
        )
        self.floating_ip = factories.FloatingIPFactory(
            tenant=self.fixture.tenant,
            project=self.fixture.project,
            service_settings=self.fixture.settings,
            address="192.0.2.7",
            port=port,
        )
        self.cases = (
            (
                factories.InstanceFactory.get_list_url(),
                "external_ip",
                self.fixture.instance,
            ),
            (factories.FloatingIPFactory.get_list_url(), "address", self.floating_ip),
        )

    def test_address_filters(self):
        for url, name, found in self.cases:
            for value, expected in (
                ("192.0.2.7", [found.uuid.hex]),
                ("192.0.2.8", []),
                ("2001:db8::1", []),
            ):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {name: value})

                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    self.assertEqual([item["uuid"] for item in response.data], expected)

    def test_bad_query_value_is_refused(self):
        for url, name, _found in self.cases:
            for value in ("garbage", "-1", "192.0.2", "99999999999999999999"):
                with self.subTest(url=url, value=value):
                    response = self.client.get(url, {name: value})

                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn(name, response.data)
