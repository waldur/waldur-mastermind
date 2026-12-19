from rest_framework import test

from waldur_core.core import events as domain_events
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_vmware import handlers
from waldur_vmware import events as vmware_events
from waldur_vmware.tests.fixtures import VMwareFixture


class HandlersTest(test.APITestCase):
    def setUp(self):
        self.fixture = VMwareFixture()
        self.vm = self.fixture.virtual_machine
        self.resource = marketplace_factories.ResourceFactory(
            scope=self.vm, project=self.fixture.project
        )

    def test_when_vm_is_updated_marketplace_resource_limits_are_updated(self):
        # Arrange
        self.vm.cores = 10
        self.vm.ram = 10240

        # Act
        domain_events.publish(vmware_events.VirtualMachineUpdated(vm=self.vm))

        # Assert
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.limits["cpu"], self.vm.cores)
        self.assertEqual(self.resource.limits["ram"], self.vm.ram)

    def test_limits_follow_the_vm_in_the_transaction(self):
        self.assertIn(
            (
                handlers.update_marketplace_resource_limits_when_vm_is_updated,
                domain_events.Tier.IN_TRANSACTION,
            ),
            [
                (s.handler, s.tier)
                for s in domain_events.subscriptions(
                    vmware_events.VirtualMachineUpdated
                )
            ],
        )
