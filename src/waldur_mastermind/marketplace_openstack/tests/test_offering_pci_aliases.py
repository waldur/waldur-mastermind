from django.urls import reverse
from rest_framework import test

from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack.tests import factories, fixtures


class OfferingPciAliasesTest(test.APITestCase):
    def setUp(self):
        for role in (CustomerRole.OWNER, OfferingRole.MANAGER):
            role.add_permission(PermissionEnum.UPDATE_OFFERING)
        self.fixture = fixtures.OpenStackFixture()
        # The provider is an organization without a role in the tenant's project.
        self.provider = structure_factories.CustomerFactory()
        self.provider_owner = structure_factories.UserFactory()
        self.provider.add_user(self.provider_owner, CustomerRole.OWNER)
        self.offering = self.create_offering(OPENSTACK_TENANT_OFFERING)
        flavor = factories.FlavorFactory(
            settings=self.fixture.settings, pci_aliases={"L40S_48G": 1}
        )
        flavor.tenants.add(self.fixture.tenant)
        # On no tenant yet.
        for count in (1, 2):
            factories.FlavorFactory(
                settings=self.fixture.settings, pci_aliases={"B200_180G": count}
            )
        factories.FlavorFactory(settings=self.fixture.settings)
        factories.FlavorFactory(pci_aliases={"OTHER_CLOUD": 1})

    def create_offering(self, offering_type):
        return marketplace_factories.OfferingFactory(
            type=offering_type, scope=self.fixture.settings, customer=self.provider
        )

    def get(self, user, offering=None):
        self.client.force_authenticate(user)
        return self.client.get(
            reverse(
                "marketplace-openstack-offering-pci-aliases-detail",
                kwargs={"uuid": (offering or self.offering).uuid.hex},
            )
        )

    def test_provider_sees_every_model_of_its_cloud(self):
        manager = structure_factories.UserFactory()
        self.offering.add_user(manager, OfferingRole.MANAGER)
        support = structure_factories.UserFactory(is_support=True)
        for user in (
            self.provider_owner,
            manager,
            self.fixture.staff,
            support,
        ):
            response = self.get(user)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["pci_aliases"], ["B200_180G", "L40S_48G"])

    def test_customers_do_not(self):
        for user in (self.fixture.owner, self.fixture.manager):
            self.assertIn(self.get(user).status_code, (403, 404))

    def test_only_tenant_offerings_have_it(self):
        offering = self.create_offering(OPENSTACK_INSTANCE_OFFERING)
        self.assertEqual(self.get(self.fixture.staff, offering).status_code, 404)

    def test_offering_without_a_cloud_has_none(self):
        self.offering.scope = None
        self.offering.save()
        self.assertEqual(self.get(self.fixture.staff).data["pci_aliases"], [])
