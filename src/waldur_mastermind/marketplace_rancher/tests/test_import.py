import contextlib
import threading
import uuid
from unittest import TestCase, mock

from django.test import override_settings
from rest_framework import status, test

from waldur_core.core.tests.concurrency import run_concurrently
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests.factories import ProjectFactory, UserFactory
from waldur_mastermind.marketplace.enums import RANCHER_OFFERING
from waldur_mastermind.marketplace.models import Resource
from waldur_mastermind.marketplace.tests.factories import OfferingFactory, PlanFactory
from waldur_mastermind.marketplace_rancher import (
    const,
)
from waldur_openstack.tests import factories as os_factories
from waldur_rancher import models
from waldur_rancher.backend import RancherBackend
from waldur_rancher.exceptions import RancherException
from waldur_rancher.tests import factories, fixtures

MOCK_CLUSTER = {
    "id": "new_cluster_id",
    "name": "customer-app",
    "description": "",
    "created": "2019-09-11T12:37:57Z",
    "state": "active",
    "appliedSpec": {
        "rancherKubernetesEngineConfig": {
            "nodes": [
                {
                    "address": "10.0.2.15",
                    "nodeId": "new_cluster_id:m-dcd22bd33bfc",
                    "role": ["etcd", "controlplane", "worker"],
                }
            ]
        }
    },
    "version": {"gitVersion": "v1.31.7+rke2r1"},
    "capacity": {"cpu": "24", "memory": "49125240Ki", "pods": "330"},
    "requested": {"cpu": "1450m", "memory": "884Mi", "pods": "13"},
}

MOCK_NODES = [
    {"id": "new_cluster_id:m-dcd22bd33bfc", "requestedHostname": "k8s-node-00"}
]


class ClusterImportMixin(TestCase):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.RancherFixture()
        self.offering = OfferingFactory(
            scope=self.fixture.settings,
            type=RANCHER_OFFERING,
            shared=False,
            customer=self.fixture.customer,
        )
        self.mocked_client = mock.MagicMock()
        self.client_patcher = mock.patch.object(
            RancherBackend,
            "client",
            new_callable=mock.PropertyMock,
            return_value=self.mocked_client,
        )
        self.client_patcher.start()
        self.addCleanup(self.client_patcher.stop)


class BaseClusterImportTest(ClusterImportMixin, test.APITestCase):
    pass


class ClusterImportableResourcesTest(BaseClusterImportTest):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.staff)
        self.url = OfferingFactory.get_url(self.offering, "importable_resources")

    def test_importable_clusters_are_returned(self):
        self.mocked_client.list_clusters.return_value = [MOCK_CLUSTER]
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data,
            [
                {
                    "type": "Rancher.Cluster",
                    "name": "customer-app",
                    "backend_id": "new_cluster_id",
                    "extra": [
                        {"name": "Description", "value": ""},
                        {"name": "Number of nodes", "value": 1},
                        {"name": "Created at", "value": "2019-09-11T12:37:57Z"},
                    ],
                }
            ],
        )


class ClusterImportResourceTest(BaseClusterImportTest):
    def setUp(self):
        super().setUp()
        self.url = OfferingFactory.get_url(self.offering, "import_resource")
        self.client.force_authenticate(self.fixture.staff)
        self.mocked_client.get_cluster.return_value = MOCK_CLUSTER

    def test_backend_cluster_is_imported(self):
        backend_id = "backend_id"

        payload = {
            "backend_id": backend_id,
            "project": self.fixture.project.uuid,
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_imported_cluster_gets_a_marketplace_resource_in_the_offering(self):
        plan = PlanFactory(offering=self.offering)
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
            "plan": plan.uuid.hex,
        }

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        resource = Resource.objects.get(offering=self.offering)
        self.assertIsInstance(resource.scope, models.Cluster)
        self.assertEqual(resource.plan, plan)
        self.assertEqual(resource.project, self.fixture.project)
        self.assertEqual(response.json()["uuid"], resource.uuid.hex)

    def test_backend_cluster_is_imported_when_additional_details_is_null(self):
        # The schema allows null; it used to reach **additional_details as None.
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
            "additional_details": None,
        }

        response = self.client.post(self.url, payload, format="json")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_backend_cluster_cannot_be_imported_if_it_is_registered_in_waldur(self):
        cluster = factories.ClusterFactory(
            settings=self.fixture.settings,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
        )

        payload = {
            "backend_id": cluster.backend_id,
            "project": self.fixture.project.uuid,
        }

        response = self.client.post(self.url, payload)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cluster_import_fails_when_offering_has_no_scope(self):
        self.offering.scope = None
        self.offering.save()

        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
        }

        response = self.client.post(self.url, payload)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_cluster_import_ignores_unknown_and_colliding_additional_details_keys(self):
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
            "additional_details": {
                "unexpected": "value",
                "backend_id": "other",
                "project": "other",
            },
        }

        response = self.client.post(self.url, payload, format="json")

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_cluster_import_rejects_non_dict_additional_details(self):
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
            "additional_details": ["not", "a", "dict"],
        }

        response = self.client.post(self.url, payload, format="json")

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )

    def test_cluster_import_translates_rancher_exception_to_validation_error(self):
        self.mocked_client.get_cluster.return_value = {
            **MOCK_CLUSTER,
            "state": "provisioning",
        }
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
        }

        response = self.client.post(self.url, payload)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("non-active state", str(response.data))

    def test_import_that_fails_while_pulling_the_cluster_leaves_nothing_behind(self):
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
        }

        with mock.patch.object(
            RancherBackend, "pull_cluster", side_effect=RancherException("Pull failed")
        ):
            response = self.client.post(self.url, payload)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertFalse(
            models.Cluster.objects.filter(backend_id="backend_id").exists()
        )

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)


class SimultaneousClusterImportTest(ClusterImportMixin, test.APITransactionTestCase):
    # APITransactionTestCase required: the requests run in separate threads.
    def test_cluster_is_imported_once(self):
        # Both requests read the cluster before either goes on, unless a lock
        # keeps the second one out.
        both = threading.Barrier(2)

        def get_cluster(backend_id):
            with contextlib.suppress(threading.BrokenBarrierError):
                both.wait(timeout=2)
            return {**MOCK_CLUSTER, "id": backend_id}

        self.mocked_client.get_cluster.side_effect = get_cluster
        url = OfferingFactory.get_url(self.offering, "import_resource")
        staff = self.fixture.staff
        payload = {
            "backend_id": "backend_id",
            "project": self.fixture.project.uuid.hex,
        }
        responses = []

        def import_cluster():
            client = test.APIClient()
            client.force_authenticate(staff)
            responses.append(client.post(url, payload))

        run_concurrently(import_cluster, import_cluster)

        self.assertEqual(
            sorted(response.status_code for response in responses),
            [status.HTTP_201_CREATED, status.HTTP_400_BAD_REQUEST],
        )
        refused = next(r for r in responses if r.status_code == 400)
        self.assertIn("imported already", str(refused.data))
        cluster = models.Cluster.objects.get(backend_id="backend_id")
        self.assertEqual(Resource.objects.get(offering=self.offering).scope, cluster)


class ClusterImportTenantTest(BaseClusterImportTest):
    def setUp(self):
        super().setUp()
        self.mocked_client.get_cluster.return_value = MOCK_CLUSTER
        self.mocked_client.get_cluster_nodes.return_value = []
        for permission in (
            PermissionEnum.LIST_IMPORTABLE_RESOURCES,
            PermissionEnum.LIST_PROJECTS,
            PermissionEnum.LIST_RESOURCES,
        ):
            CustomerRole.OWNER.add_permission(permission)
        self.other_tenant = os_factories.TenantFactory()

    def import_cluster(self, user, tenant_uuid):
        self.client.force_authenticate(user)
        return self.client.post(
            OfferingFactory.get_url(self.offering, "import_resource"),
            {
                "backend_id": MOCK_CLUSTER["id"],
                "project": self.fixture.project.uuid.hex,
                "additional_details": {"tenant_uuid": tenant_uuid},
            },
            format="json",
        )

    def assertImported(self, response, tenant):
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        cluster = models.Cluster.objects.get(backend_id=MOCK_CLUSTER["id"])
        self.assertEqual(cluster.tenant, tenant)

    def assertRefused(self, response, reason="OpenStack tenant is not found."):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn(reason, str(response.data))
        self.assertFalse(
            models.Cluster.objects.filter(backend_id=MOCK_CLUSTER["id"]).exists()
        )

    def test_owner_can_name_a_tenant_of_the_organization(self):
        tenant = self.fixture.tenant
        self.assertImported(
            self.import_cluster(self.fixture.owner, tenant.uuid.hex), tenant
        )

    def test_tenant_the_user_has_no_access_to_is_refused(self):
        self.assertRefused(
            self.import_cluster(self.fixture.owner, self.other_tenant.uuid.hex)
        )

    def test_unknown_tenant_gets_the_same_answer(self):
        self.assertRefused(self.import_cluster(self.fixture.owner, uuid.uuid4().hex))

    def test_managed_tenant_of_another_organization_is_refused(self):
        owner = self.fixture.owner
        self.other_tenant.project.add_user(owner, ProjectRole.ADMIN)

        self.assertRefused(self.import_cluster(owner, self.other_tenant.uuid.hex))

    def create_project_admin(self, **kwargs):
        """An administrator of the project the cluster is imported into, and
        a tenant in another project of the organization."""
        for permission in (
            PermissionEnum.LIST_IMPORTABLE_RESOURCES,
            PermissionEnum.LIST_PROJECTS,
            PermissionEnum.LIST_RESOURCES,
        ):
            ProjectRole.ADMIN.add_permission(permission)
        self.offering.project = self.fixture.project
        self.offering.save()
        user = UserFactory(**kwargs)
        self.fixture.project.add_user(user, ProjectRole.ADMIN)
        tenant = os_factories.TenantFactory(
            project=ProjectFactory(customer=self.fixture.customer)
        )
        return user, tenant

    def test_member_of_the_project_of_the_tenant_is_refused(self):
        user, tenant = self.create_project_admin()
        tenant.project.add_user(user, ProjectRole.MEMBER)
        self.client.force_authenticate(user)
        self.assertEqual(
            self.client.get(os_factories.TenantFactory.get_url(tenant)).status_code,
            status.HTTP_200_OK,
        )

        self.assertRefused(self.import_cluster(user, tenant.uuid.hex))

    def test_support_user_who_does_not_manage_the_tenant_is_refused(self):
        user, tenant = self.create_project_admin(is_support=True)

        self.assertRefused(self.import_cluster(user, tenant.uuid.hex))

    def test_administrator_of_both_projects_can_name_the_tenant(self):
        user, tenant = self.create_project_admin()
        tenant.project.add_user(user, ProjectRole.ADMIN)

        self.assertImported(self.import_cluster(user, tenant.uuid.hex), tenant)

    def test_staff_can_name_a_tenant_of_another_organization(self):
        self.assertImported(
            self.import_cluster(self.fixture.staff, self.other_tenant.uuid.hex),
            self.other_tenant,
        )

    def test_invalid_uuid_is_refused(self):
        self.assertRefused(
            self.import_cluster(self.fixture.owner, "not-a-uuid"), "valid UUID"
        )


class ManagedClusterImportResourceTest(BaseClusterImportTest):
    def setUp(self):
        super().setUp()
        self.tenant = self.fixture.tenant

        self.offering.plugin_options["deployment_mode"] = const.DEPLOYMENT_MODE_MANAGED
        self.offering.save()

        self.url = OfferingFactory.get_url(self.offering, "import_resource")
        self.client.force_authenticate(self.fixture.staff)
        self.mocked_client.get_cluster.return_value = MOCK_CLUSTER
        self.mocked_client.get_cluster_nodes.return_value = MOCK_NODES

    @override_settings(task_always_eager=True)
    def test_managed_cluster_is_imported(self):
        backend_id = MOCK_CLUSTER["id"]

        payload = {
            "backend_id": backend_id,
            "project": self.fixture.project.uuid,
            "additional_details": {"tenant_uuid": self.tenant.uuid.hex},
        }

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(models.Cluster.objects.filter(backend_id=backend_id).exists())

    @override_settings(task_always_eager=True)
    def test_managed_cluster_is_imported_with_tenant(self):
        backend_id = MOCK_CLUSTER["id"]
        node_backend_id = MOCK_NODES[0]["id"]

        payload = {
            "backend_id": backend_id,
            "project": self.fixture.project.uuid,
            "additional_details": {"tenant_uuid": self.tenant.uuid.hex},
        }

        lb_instance = self.fixture.instance
        lb_instance.name = f"{const.OS_LB_PREFIX}-{lb_instance.name}"
        lb_instance.save()

        node_instance = os_factories.InstanceFactory(
            service_settings=self.fixture.settings,
            tenant=self.tenant,
            project=self.fixture.project,
            state=lb_instance.state,
            name="k8s-node-00",
        )

        port = os_factories.PortFactory(
            tenant=self.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            instance=lb_instance,
        )
        floating_ip = os_factories.FloatingIPFactory(
            tenant=self.tenant,
            service_settings=self.fixture.settings,
            project=self.fixture.project,
            port=port,
        )

        response = self.client.post(self.url, payload)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        cluster = models.Cluster.objects.get(backend_id=backend_id)
        self.assertEqual(cluster.tenant, self.tenant)

        self.assertTrue(models.ClusterPublicIP.objects.filter(cluster=cluster).exists())
        public_ip = models.ClusterPublicIP.objects.get(cluster=cluster)
        self.assertEqual(public_ip.floating_ip, floating_ip)

        self.assertTrue(cluster.node_set.filter(backend_id=node_backend_id).exists())
        cluster_node = cluster.node_set.get(backend_id=node_backend_id)
        self.assertEqual(cluster_node.instance, node_instance)
