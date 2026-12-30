from unittest import mock

from ddt import data, ddt, unpack
from django.test import SimpleTestCase, TestCase
from rest_framework import test

from waldur_openstack import models
from waldur_openstack.backend import OpenStackBackend, parse_pci_aliases
from waldur_openstack.tests import factories, fixtures
from waldur_openstack.tests.fixtures import mock_session


@ddt
class ParsePciAliasesTest(SimpleTestCase):
    @data(
        ({}, {}),
        ({"pci_passthrough:alias": "B200:1"}, {"B200": 1}),
        ({"pci_passthrough:alias": "B200:2, L40S:1,B200:1"}, {"B200": 3, "L40S": 1}),
        ({"pci_passthrough:alias": "B200"}, None),
        (None, None),
    )
    @unpack
    def test_parse(self, extra_specs, expected):
        self.assertEqual(parse_pci_aliases(extra_specs), expected)


class FlavorPciAliasesPullTest(TestCase):
    def setUp(self):
        mock_session()
        self.addCleanup(mock.patch.stopall)
        self.tenant = fixtures.OpenStackFixture().tenant
        self.nova = mock.patch("waldur_openstack.backend.get_nova_client").start()
        self.backend = OpenStackBackend(self.tenant.service_settings)

    def pull(self, method, **attributes):
        flavor = mock.Mock(
            spec=["id", "name", "vcpus", "ram", "disk", *attributes],
            id="gpu",
            vcpus=2,
            ram=2048,
            disk=10,
            **attributes,
        )
        flavor.name = "gpu.b200.1"
        self.nova.return_value.flavors.list.return_value = [flavor]
        self.nova.return_value.flavors.findall.return_value = [flavor]
        method()
        return models.Flavor.objects.get(backend_id="gpu").pci_aliases

    def pull_tenant(self):
        self.backend.pull_tenant_flavors(self.tenant)

    def test_pull_stores_aliases(self):
        specs = {"pci_passthrough:alias": "B200_180G:1"}
        for method in (self.pull_tenant, self.backend.pull_global_flavors):
            models.Flavor.objects.all().delete()
            self.assertEqual(self.pull(method, extra_specs=specs), {"B200_180G": 1})

    def test_alias_removed_in_nova_is_cleared(self):
        self.pull(
            self.pull_tenant, extra_specs={"pci_passthrough:alias": "B200_180G:1"}
        )
        self.assertEqual(self.pull(self.pull_tenant, extra_specs={}), {})

    def test_hidden_extra_specs_keep_the_known_aliases(self):
        self.pull(
            self.backend.pull_global_flavors,
            extra_specs={"pci_passthrough:alias": "B200_180G:1"},
        )
        self.assertEqual(self.pull(self.pull_tenant), {"B200_180G": 1})


class FlavorPciAliasesApiTest(test.APITestCase):
    def test_flavor_shows_its_devices(self):
        fixture = fixtures.OpenStackFixture()
        flavor = factories.FlavorFactory(
            settings=fixture.settings, pci_aliases={"B200_180G": 2}
        )
        self.client.force_authenticate(fixture.staff)
        response = self.client.get(factories.FlavorFactory.get_url(flavor))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["pci_aliases"], {"B200_180G": 2})
