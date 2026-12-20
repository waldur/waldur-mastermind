import uuid

from waldur_core.core.enums import CoreStates
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack import models as openstack_models
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests.fixtures import OpenStackFixture

from .utils import BaseOpenStackTest


class SnapshotRestoreMarketplaceResourceTest(BaseOpenStackTest):
    """The restore action creates the restored volume's marketplace resource
    with a call, not through a ``ResourceImported`` subscriber."""

    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.url = openstack_factories.SnapshotFactory.get_url(
            snapshot=self.fixture.snapshot, action="restore"
        )
        self.client.force_authenticate(self.fixture.owner)

    def test_restored_volume_gets_a_marketplace_resource_in_the_volume_offering(
        self,
    ):
        offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_VOLUME_OFFERING
        )

        response = self.client.post(self.url, {"name": "restored"})

        self.assertEqual(response.status_code, 201, response.data)
        volume = openstack_models.Volume.objects.get(uuid=response.data["uuid"])
        resource = marketplace_models.Resource.objects.get(scope=volume)
        self.assertEqual(resource.offering, offering)
        self.assertEqual(resource.project, self.fixture.project)

    def test_volume_is_restored_without_a_volume_offering(self):
        response = self.client.post(self.url, {"name": "restored"})

        self.assertEqual(response.status_code, 201, response.data)
        volume = openstack_models.Volume.objects.get(uuid=response.data["uuid"])
        self.assertFalse(
            marketplace_models.Resource.objects.filter(scope=volume).exists()
        )


class BackupRestoreMarketplaceResourceTest(BaseOpenStackTest):
    """The restore action creates the restored instance's marketplace
    resource with a call, and creating it links the instance's volumes."""

    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.client.force_authenticate(self.fixture.staff)

        backup = self.fixture.backup
        backup.state = CoreStates.OK
        backup.save()
        for volume in backup.instance.volumes.all():
            backup.snapshots.add(
                openstack_factories.SnapshotFactory(
                    project=self.fixture.project,
                    tenant=self.fixture.tenant,
                    state=CoreStates.OK,
                    source_volume=volume,
                    size=volume.size,
                )
            )
        self.url = openstack_factories.BackupFactory.get_url(backup, "restore")

        settings = self.fixture.settings
        settings.options = {"external_network_id": uuid.uuid4().hex}
        settings.save()
        flavor = self.fixture.flavor
        flavor.disk = backup.instance.volumes.get(bootable=True).size + 10
        flavor.save()
        self.payload = {
            "name": "restored",
            "flavor": openstack_factories.FlavorFactory.get_url(flavor),
            "ports": [
                {
                    "subnet": openstack_factories.SubNetFactory.get_url(
                        self.fixture.subnet
                    )
                }
            ],
        }

    def test_restored_instance_and_its_volumes_get_marketplace_resources(self):
        instance_offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_INSTANCE_OFFERING
        )
        volume_offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_VOLUME_OFFERING
        )

        response = self.client.post(self.url, self.payload)

        self.assertEqual(response.status_code, 201, response.data)
        instance = openstack_models.Instance.objects.get(uuid=response.data["uuid"])
        resource = marketplace_models.Resource.objects.get(scope=instance)
        self.assertEqual(resource.offering, instance_offering)
        self.assertEqual(
            marketplace_models.Resource.objects.filter(
                offering=volume_offering
            ).count(),
            instance.volumes.count(),
        )
