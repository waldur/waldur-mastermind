import contextlib
import threading
from dataclasses import replace
from functools import partial
from unittest import mock
from unittest.mock import patch

from ddt import data, ddt
from novaclient import exceptions as nova_exceptions
from rest_framework import status, test

from waldur_core.core.enums import CoreStates
from waldur_core.core.tests.concurrency import run_concurrently
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    BillingTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests.factories import OfferingFactory
from waldur_mastermind.marketplace_openstack import (
    STORAGE_MODE_DYNAMIC,
    STORAGE_MODE_FIXED,
    utils,
)
from waldur_mastermind.marketplace_openstack.tests.mocks import (
    MOCK_FLAVOR,
    MOCK_IMAGE,
    MOCK_INSTANCE,
    MOCK_LIMITS,
    MOCK_TENANT,
    MOCK_VOLUME,
    MockVolume,
)
from waldur_mastermind.policy.tests.factories import (
    CustomerEstimatedCostPolicyFactory,
)
from waldur_openstack import models
from waldur_openstack.exceptions import OpenStackBackendError
from waldur_openstack.tests.factories import (
    InstanceFactory,
    TenantFactory,
    VolumeFactory,
)
from waldur_openstack.tests.fixtures import (
    OpenStackFixture,
    mock_session,
)
from waldur_openstack.tests.test_tenant import BaseTenantActionsTest
from waldur_openstack.tests.unittests.test_backend import BaseBackendTestCase

from .mocks import MockTenant
from .utils import BaseOpenStackTest


class ImportAsMarketplaceResourceTest(BaseOpenStackTest):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()

        self.mock_limits = {
            "vcpu": 10,
            "ram": 20480,
            "storage": 100,
        }

        self.get_limits_patcher = patch(
            "waldur_openstack.backend.OpenStackBackend.get_tenant_limits"
        )
        self.mock_get_limits = self.get_limits_patcher.start()
        self.mock_get_limits.return_value = self.mock_limits

    def tearDown(self):
        self.get_limits_patcher.stop()
        super().tearDown()

    def test_import_volume_as_marketplace_resource(self):
        volume = self.fixture.volume
        marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_VOLUME_OFFERING
        )

        utils.create_marketplace_resource_for_imported_resources(volume)

        self.assertTrue(
            marketplace_models.Resource.objects.filter(scope=volume).exists()
        )

    def test_import_instance_as_marketplace_resource(self):
        instance = self.fixture.instance
        marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_INSTANCE_OFFERING
        )

        utils.create_marketplace_resource_for_imported_resources(instance)

        self.assertTrue(
            marketplace_models.Resource.objects.filter(scope=instance).exists()
        )

    def test_import_tenant_as_marketplace_resource(self):
        tenant = self.fixture.tenant

        self.import_tenant(tenant)

        # The offering does not set storage_mode, whose default is fixed.
        self.mock_get_limits.assert_called_once_with(tenant, True)

        self.assertTrue(
            marketplace_models.Resource.objects.filter(scope=tenant).exists()
        )

        resource = marketplace_models.Resource.objects.get(scope=tenant)
        self.assertEqual(resource.limits, self.mock_limits)

    def test_when_tenant_is_imported_volume_and_instance_offerings_are_created(self):
        tenant = self.fixture.tenant
        self.import_tenant(tenant)
        self.assertTrue(
            marketplace_models.Offering.objects.filter(
                type=OPENSTACK_INSTANCE_OFFERING
            ).exists()
        )
        self.assertTrue(
            marketplace_models.Offering.objects.filter(
                type=OPENSTACK_VOLUME_OFFERING
            ).exists()
        )

    def import_tenant(self, tenant):
        marketplace_factories.OfferingFactory(
            scope=tenant.service_settings, type=OPENSTACK_TENANT_OFFERING
        )

        utils.create_marketplace_resource_for_imported_resources(tenant)


class BaseInstanceImportTest(BaseBackendTestCase, BaseOpenStackTest):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant,
            type=OPENSTACK_INSTANCE_OFFERING,
            shared=False,
            customer=self.fixture.customer,
        )
        self.mocked_nova.servers.list.return_value = [MOCK_INSTANCE]
        self.mocked_nova.servers.get.return_value = MOCK_INSTANCE
        self.mocked_nova.flavors.get.return_value = MOCK_FLAVOR
        self.mocked_nova.volumes.get_server_volumes.return_value = []
        self.mocked_glance.images.get.return_value = MOCK_IMAGE


class InstanceImportableResourcesTest(BaseInstanceImportTest):
    def setUp(self):
        super().setUp()
        self.url = OfferingFactory.get_url(self.offering, "importable_resources")
        self.client.force_authenticate(self.fixture.staff)

    def test_importable_instances_are_returned(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "type": "OpenStack.Instance",
                    "name": "VM-1",
                    "backend_id": "1",
                    "description": "",
                    "extra": [
                        {"name": "Runtime state", "value": "active"},
                        {"name": "Flavor", "value": "Standard"},
                        {"name": "RAM (MBs)", "value": 4096},
                        {"name": "Cores", "value": 4},
                    ],
                }
            ],
        )
        self.mocked_nova.servers.list.assert_called()


class InstanceImportTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.mocked_keystone = mock.patch("keystoneclient.v3.client.Client").start()()
        self.mocked_nova = mock.patch("novaclient.v2.client.Client").start()()
        self.mocked_neutron = mock.patch("neutronclient.v2_0.client.Client").start()()
        self.mocked_cinder = mock.patch("cinderclient.v3.client.Client").start()()
        self.mocked_glance = mock.patch("glanceclient.v2.client.Client").start()()
        mock_session()
        self.fixture = OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant,
            type=OPENSTACK_INSTANCE_OFFERING,
            shared=False,
            customer=self.fixture.customer,
        )
        self.mocked_nova.servers.list.return_value = [MOCK_INSTANCE]
        self.mocked_nova.servers.get.return_value = replace(
            MOCK_INSTANCE, tenant_id=self.fixture.tenant.backend_id
        )
        self.mocked_nova.flavors.get.return_value = MOCK_FLAVOR
        self.mocked_nova.volumes.get_server_volumes.return_value = []
        self.mocked_glance.images.get.return_value = MOCK_IMAGE
        self.url = OfferingFactory.get_url(self.offering, "import_resource")
        self.client.force_authenticate(self.fixture.staff)
        CustomerRole.OWNER.add_permission(PermissionEnum.LIST_IMPORTABLE_RESOURCES)

    def tearDown(self):
        super().tearDown()
        mock.patch.stopall()

    def _get_payload(self, backend_id="backend_id"):
        return {
            "backend_id": backend_id,
            "project": self.fixture.project.uuid.hex,
        }

    @mock.patch("waldur_openstack.executors.InstancePullExecutor.execute")
    @mock.patch(
        "waldur_mastermind.marketplace_openstack.utils.update_external_addresses_of_resource"
    )
    def test_instance_can_be_imported(
        self,
        update_external_addresses_of_resource_mock,
        resource_import_execute_mock,
    ):
        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        resource_import_execute_mock.assert_called()
        resource = marketplace_models.Resource.objects.get()
        self.assertEqual(resource.backend_id, "1")
        update_external_addresses_of_resource_mock.assert_called_once_with(resource)

    def test_existing_instance_cannot_be_imported(self):
        InstanceFactory(
            tenant=self.fixture.tenant,
            backend_id=MOCK_INSTANCE.id,
        )
        payload = self._get_payload(MOCK_INSTANCE.id)

        response = self.client.post(self.url, payload)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_owner_can_import_an_instance_of_the_tenant(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.post(self.url, self._get_payload())
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_instance_of_another_openstack_project_is_refused(self):
        self.mocked_nova.servers.get.return_value = replace(
            MOCK_INSTANCE, tenant_id="another-project"
        )
        self.client.force_authenticate(self.fixture.owner)

        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("could not be found", str(response.data))
        self.assertFalse(models.Instance.objects.exists())

    def test_instance_missing_in_the_backend_is_refused_with_the_reason(self):
        self.mocked_nova.servers.get.side_effect = nova_exceptions.NotFound(
            404, "Instance backend_id could not be found."
        )

        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("could not be found", str(response.data))
        self.assertFalse(models.Instance.objects.exists())

    def test_instance_import_fails_when_offering_has_no_scope(self):
        self.offering.scope = None
        self.offering.save()

        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )


class BaseVolumeImportTest(BaseBackendTestCase, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.tenant,
            type=OPENSTACK_VOLUME_OFFERING,
            shared=False,
            customer=self.fixture.customer,
        )
        self.mocked_cinder.volumes.list.return_value = [MOCK_VOLUME]
        self.mocked_cinder.volumes.get.return_value = MOCK_VOLUME


class VolumeImportableResourcesTest(BaseVolumeImportTest):
    def setUp(self):
        super().setUp()
        self.url = OfferingFactory.get_url(self.offering, "importable_resources")
        self.client.force_authenticate(self.fixture.staff)

    def test_importable_volumes_are_returned(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "type": "OpenStack.Volume",
                    "name": "ssd-volume",
                    "backend_id": "1",
                    "description": "",
                    "extra": [
                        {"name": "Is bootable", "value": False},
                        {"name": "Size", "value": 102400},
                        {"name": "Device", "value": ""},
                        {"name": "Runtime state", "value": "available"},
                    ],
                }
            ],
        )

    def test_volumes_cinder_is_deleting_are_not_importable(self):
        deleting = MockVolume(name="system-volume", id="2", size=100)
        deleting.status = "deleting"
        self.mocked_cinder.volumes.list.return_value = [MOCK_VOLUME, deleting]

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([item["backend_id"] for item in response.data], ["1"])

    def test_volumes_known_to_waldur_are_not_importable(self):
        VolumeFactory(
            service_settings=self.fixture.tenant.service_settings,
            tenant=self.fixture.tenant,
            backend_id=MOCK_VOLUME.id,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])


class VolumeImportTest(BaseVolumeImportTest):
    def setUp(self):
        super().setUp()
        self.url = OfferingFactory.get_url(self.offering, "import_resource")
        self.client.force_authenticate(self.fixture.staff)

    def test_backend_volume_is_imported(self):
        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        instance = marketplace_models.Resource.objects.get()
        self.assertEqual(instance.backend_id, "1")

    def test_backend_volume_cannot_be_imported_if_it_is_registered_in_waldur(self):
        volume = VolumeFactory(tenant=self.fixture.tenant, project=self.fixture.project)

        response = self.client.post(self.url, self._get_payload(volume.backend_id))

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_volume_import_fails_when_offering_has_no_scope(self):
        self.offering.scope = None
        self.offering.save()

        response = self.client.post(self.url, self._get_payload())

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def _get_payload(self, backend_id="backend_id"):
        return {
            "backend_id": backend_id,
            "project": self.fixture.project.uuid.hex,
        }


@ddt
class TenantImportableResourcesTest(BaseBackendTestCase, BaseTenantActionsTest):
    def setUp(self):
        super().setUp()
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.settings,
            type=OPENSTACK_TENANT_OFFERING,
            project=self.fixture.project,
            customer=self.fixture.customer,
        )
        self.url = OfferingFactory.get_url(self.offering, "importable_resources")

    def test_user_can_list_importable_resources(self):
        self.client.force_authenticate(self.fixture.staff)
        self.mocked_keystone.projects.list.return_value = [
            MockTenant(name="First Tenant", id="1"),
            MockTenant(name="Second Tenant", id="2"),
        ]

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            response.data,
            [
                {
                    "type": "OpenStack.Tenant",
                    "name": "First Tenant",
                    "description": "",
                    "backend_id": "1",
                },
                {
                    "type": "OpenStack.Tenant",
                    "name": "Second Tenant",
                    "description": "",
                    "backend_id": "2",
                },
            ],
        )

    @data("admin", "manager", "owner")
    def test_user_does_not_have_permissions_to_list_resources(self, user):
        self.client.force_authenticate(getattr(self.fixture, user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@ddt
class TenantImportTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.mocked_keystone = mock.patch("keystoneclient.v3.client.Client").start()()
        self.mocked_nova = mock.patch("novaclient.v2.client.Client").start()()
        self.mocked_neutron = mock.patch("neutronclient.v2_0.client.Client").start()()
        self.mocked_cinder = mock.patch("cinderclient.v3.client.Client").start()()
        self.mocked_glance = mock.patch("glanceclient.v2.client.Client").start()()
        mock_session()
        self.fixture = OpenStackFixture()
        self.backend_tenant = TenantFactory.build(
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.settings,
            type=OPENSTACK_TENANT_OFFERING,
            project=self.fixture.project,
            customer=self.fixture.customer,
        )

    def tearDown(self):
        super().tearDown()
        mock.patch.stopall()

    def test_tenant_is_imported(self):
        response = self.import_tenant()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["backend_id"], self.backend_tenant.backend_id)
        self.assertTrue(
            models.Tenant.objects.filter(
                backend_id=self.backend_tenant.backend_id
            ).exists()
        )

    def test_imported_tenant_gets_a_marketplace_resource_in_the_offering(self):
        response = self.import_tenant()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        tenant = models.Tenant.objects.get(backend_id=self.backend_tenant.backend_id)
        resource = marketplace_models.Resource.objects.get(scope=tenant)
        self.assertEqual(resource.offering, self.offering)
        self.assertEqual(response.data["uuid"], resource.uuid.hex)

    @data({}, {"storage_mode": STORAGE_MODE_FIXED})
    def test_tenant_gets_storage_limit_in_fixed_mode_which_is_the_default(
        self, plugin_options
    ):
        self.assertEqual(
            self.import_limits(plugin_options),
            {"ram": 1024, "cores": 2, "storage": 10 * 1024},
        )

    def test_tenant_gets_volume_type_limits_in_dynamic_mode(self):
        self.assertEqual(
            self.import_limits({"storage_mode": STORAGE_MODE_DYNAMIC}),
            {"ram": 1024, "cores": 2, **MOCK_LIMITS._info},
        )

    @patch("waldur_core.logging.event_logger.emit")
    def test_event_is_emitted(self, logger_mock: mock.Mock):
        self.import_tenant()

        expected = "Resource {resource_full_name} has been imported."
        actual_messages = [call[0][0] for call in logger_mock.call_args_list]
        self.assertIn(expected, actual_messages)

    @data("admin", "manager", "owner")
    def test_user_cannot_import_tenant(self, user):
        response = self.import_tenant(user)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)

    def test_tenant_cannot_be_imported_if_backend_id_exists_already(self):
        self.backend_tenant.save()
        response = self.import_tenant()
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_imported_tenant_has_user_password_and_username(self):
        response = self.import_tenant()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["backend_id"], self.backend_tenant.backend_id)

        tenant = models.Tenant.objects.get(backend_id=self.backend_tenant.backend_id)
        self.assertIsNotNone(tenant.user_username)
        self.assertIsNotNone(tenant.user_password)

    @mock.patch("waldur_mastermind.marketplace_openstack.handlers.tasks")
    def test_import_instances_and_volumes_if_tenant_has_been_imported(self, mock_tasks):
        marketplace_factories.CategoryFactory(default_vm_category=True)
        marketplace_factories.CategoryFactory(default_volume_category=True)
        response = self.import_tenant()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        mock_tasks.sync_instances_and_volumes_of_tenant.delay.assert_called_once()

    def test_tenant_import_ignores_additional_details(self):
        response = self.import_tenant(additional_details={"unexpected": "value"})

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_tenant_import_fails_when_offering_has_no_scope(self):
        self.offering.scope = None
        self.offering.save()

        response = self.import_tenant()

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_tenant_import_translates_backend_error_to_validation_error(self):
        self.mocked_keystone.projects.get.side_effect = OpenStackBackendError(
            "Tenant lookup failed"
        )
        self.client.force_authenticate(self.fixture.staff)
        url = OfferingFactory.get_url(self.offering, "import_resource")

        response = self.client.post(
            url,
            {
                "backend_id": self.backend_tenant.backend_id,
                "project": self.fixture.project.uuid.hex,
            },
        )

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("Tenant lookup failed", str(response.data))

    @patch("waldur_openstack.executors.TenantImportExecutor.execute")
    def test_refused_import_leaves_nothing_behind_and_can_be_repeated(
        self, mock_execute
    ):
        plan = self.create_priced_plan()
        policy = CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, limit_cost=1, has_fired=True
        )

        response = self.import_tenant(plan=plan)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("prohibited", str(response.data))
        self.assert_nothing_is_imported()
        mock_execute.assert_not_called()

        policy.delete()
        response = self.import_tenant(plan=plan)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        tenant = models.Tenant.objects.get(backend_id=self.backend_tenant.backend_id)
        self.assertTrue(
            marketplace_models.Resource.objects.filter(scope=tenant, plan=plan).exists()
        )
        mock_execute.assert_called_once_with(tenant)

    def test_import_that_fails_on_reading_limits_leaves_nothing_behind(self):
        with patch(
            "waldur_openstack.backend.OpenStackBackend.get_tenant_limits",
            side_effect=OpenStackBackendError("Quota lookup failed"),
        ):
            response = self.import_tenant()

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("Quota lookup failed", str(response.data))
        self.assert_nothing_is_imported()

        response = self.import_tenant()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def create_priced_plan(self):
        plan = marketplace_factories.PlanFactory(offering=self.offering)
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="support", billing_type=BillingTypes.FIXED
        )
        marketplace_factories.PlanComponentFactory(
            plan=plan, component=component, amount=1, price=100
        )
        return plan

    def assert_nothing_is_imported(self):
        self.assertFalse(
            models.Tenant.objects.filter(
                backend_id=self.backend_tenant.backend_id
            ).exists()
        )
        self.assertFalse(
            marketplace_models.Resource.objects.filter(offering=self.offering).exists()
        )

    def import_limits(self, plugin_options):
        self.offering.plugin_options = plugin_options
        self.offering.save(update_fields=["plugin_options"])
        response = self.import_tenant()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return marketplace_models.Resource.objects.get(
            uuid=response.data["uuid"]
        ).limits

    def import_tenant(self, user="staff", additional_details=None, plan=None):
        self.client.force_authenticate(getattr(self.fixture, user))
        payload = {
            "backend_id": self.backend_tenant.backend_id,
            "project": self.fixture.project.uuid.hex,
        }
        if additional_details is not None:
            payload["additional_details"] = additional_details
        if plan is not None:
            payload["plan"] = plan.uuid.hex
        url = OfferingFactory.get_url(self.offering, "import_resource")
        self.mocked_keystone.projects.get.return_value = MOCK_TENANT
        self.mocked_nova.quotas.get.return_value = MOCK_LIMITS
        self.mocked_cinder.quotas.get.return_value = MOCK_LIMITS

        return self.client.post(url, payload, format="json")


class SimultaneousTenantImportTest(test.APITransactionTestCase):
    # APITransactionTestCase required: the requests run in separate threads.
    def setUp(self):
        super().setUp()
        self.addCleanup(mock.patch.stopall)
        keystone = mock.patch("keystoneclient.v3.client.Client").start()()
        nova = mock.patch("novaclient.v2.client.Client").start()()
        mock.patch("neutronclient.v2_0.client.Client").start()
        cinder = mock.patch("cinderclient.v3.client.Client").start()()
        mock.patch("glanceclient.v2.client.Client").start()
        mock_session()
        nova.quotas.get.return_value = MOCK_LIMITS
        cinder.quotas.get.return_value = MOCK_LIMITS
        keystone.projects.get.side_effect = self.get_tenant
        # Both requests read the tenant before either goes on, unless a lock
        # keeps the second one out.
        self.both = threading.Barrier(2)
        self.fixture = OpenStackFixture()

    def get_tenant(self, *args, **kwargs):
        with contextlib.suppress(threading.BrokenBarrierError):
            self.both.wait(timeout=2)
        return MOCK_TENANT

    def create_offering(self):
        return marketplace_factories.OfferingFactory(
            scope=self.fixture.settings,
            type=OPENSTACK_TENANT_OFFERING,
            customer=self.fixture.customer,
        )

    def test_second_import_is_refused_even_through_another_offering(self):
        urls = [
            OfferingFactory.get_url(self.create_offering(), "import_resource")
            for _ in range(2)
        ]
        staff = self.fixture.staff
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
        }
        responses = []

        def import_tenant(url):
            client = test.APIClient()
            client.force_authenticate(staff)
            responses.append(client.post(url, payload))

        run_concurrently(*[partial(import_tenant, url) for url in urls])

        self.assertEqual(
            sorted(response.status_code for response in responses),
            [status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST],
        )
        refused = next(r for r in responses if r.status_code == 400)
        self.assertIn("imported already", str(refused.data))
        self.assertEqual(
            models.Tenant.objects.filter(backend_id="backend_id").count(), 1
        )


class ImportedInstanceVolumesTest(BaseOpenStackTest):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        for offering_type in (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING):
            OfferingFactory(type=offering_type, scope=self.fixture.tenant)
        self.instance = self.fixture.instance

    def attach_volume(self, state):
        return VolumeFactory(
            project=self.fixture.project,
            tenant=self.fixture.tenant,
            instance=self.instance,
            state=state,
            runtime_state="in-use",
            backend_id=f"volume-{state}",
        )

    def resource_of(self, scope):
        return marketplace_models.Resource.objects.get(scope=scope)

    def test_attached_volume_takes_the_state_of_the_openstack_volume(self):
        volume = self.attach_volume(CoreStates.OK)

        utils.create_marketplace_resource_for_imported_resources(self.instance)

        resource = self.resource_of(volume)
        self.assertEqual(resource.state, ResourceStates.OK)
        self.assertEqual(resource.backend_id, volume.backend_id)

    def test_attached_volume_stays_ok_when_pulled_unchanged(self):
        volume = self.attach_volume(CoreStates.OK)
        utils.create_marketplace_resource_for_imported_resources(self.instance)

        volume.refresh_from_db()
        volume.runtime_state = "available"
        volume.save()

        self.assertEqual(self.resource_of(volume).state, ResourceStates.OK)

    def test_erred_attached_volume_is_erred(self):
        volume = self.attach_volume(CoreStates.ERRED)

        utils.create_marketplace_resource_for_imported_resources(self.instance)

        self.assertEqual(self.resource_of(volume).state, ResourceStates.ERRED)
