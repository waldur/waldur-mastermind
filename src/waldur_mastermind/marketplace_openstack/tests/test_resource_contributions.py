"""What marketplace, OpenStack and Rancher show on OpenStack resources costs
the same for any page size, nested volumes of a page of instances included.

The fields are contributions (``waldur_core.core.contributions``): the
marketplace resource behind each plugin resource, a nested volume's
marketplace resource, a router's external IPs, a floating IP's instance and
an instance's Rancher cluster.
"""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import test

from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_openstack.tests import factories as openstack_factories
from waldur_openstack.tests import fixtures as openstack_fixtures
from waldur_rancher.tests import factories as rancher_factories

MARKETPLACE_FIELDS = (
    "marketplace_offering_uuid",
    "marketplace_offering_name",
    "marketplace_offering_type",
    "marketplace_offering_plugin_options",
    "marketplace_category_uuid",
    "marketplace_category_name",
    "marketplace_resource_uuid",
    "marketplace_plan_uuid",
    "marketplace_resource_state",
    "is_usage_based",
    "is_limit_based",
)


class OpenStackResourceContributionsTest(test.APITestCase):
    PAGE_SIZES = (2, 6)

    def setUp(self):
        self.fixture = openstack_fixtures.OpenStackFixture()
        tenant = self.fixture.tenant
        project = self.fixture.project
        self.offering = marketplace_factories.OfferingFactory(
            scope=self.fixture.settings
        )
        plan = marketplace_factories.PlanFactory(offering=self.offering)
        marketplace_factories.ResourceFactory(
            scope=tenant, offering=self.offering, project=project
        )
        openstack_factories.ExternalSubnetFactory(
            network=openstack_factories.ExternalNetworkFactory(
                settings=self.fixture.settings
            ),
            cidr="10.0.0.0/24",
            public_ip_range="200.200.200.0/24",
        )
        cluster = rancher_factories.ClusterFactory(tenant=tenant, project=project)
        self.cluster_resource = marketplace_factories.ResourceFactory(
            scope=cluster, offering=self.offering, project=project
        )
        self.instance_resources = {}
        self.volume_resources = {}
        self.volume_expected_instance_resources = {}
        self.snapshot_expected_volume_resources = {}
        self.backup_expected_instance_resources = {}
        self.node_expected_instance_resources = {}
        for i in range(max(self.PAGE_SIZES)):
            instance = openstack_factories.InstanceFactory(
                project=project, tenant=tenant, name=f"instance-{i}"
            )
            self.instance_resource = marketplace_factories.ResourceFactory(
                scope=instance, offering=self.offering, plan=plan, project=project
            )
            self.instance_resources[instance.uuid.hex] = self.instance_resource
            node = rancher_factories.NodeFactory(cluster=cluster, instance=instance)
            self.node_expected_instance_resources[node.uuid.hex] = (
                self.instance_resource
            )
            backup = openstack_factories.BackupFactory(
                project=project, tenant=tenant, instance=instance
            )
            self.backup_expected_instance_resources[backup.uuid.hex] = (
                self.instance_resource
            )
            for j in range(2):
                volume = openstack_factories.VolumeFactory(
                    project=project, tenant=tenant, instance=instance
                )
                volume_resource = marketplace_factories.ResourceFactory(
                    scope=volume, offering=self.offering, project=project
                )
                self.volume_resources[volume.uuid.hex] = volume_resource
                self.volume_expected_instance_resources[volume.uuid.hex] = (
                    self.instance_resource
                )
                if j == 0:
                    snapshot = openstack_factories.SnapshotFactory(
                        project=project, tenant=tenant, source_volume=volume
                    )
                    self.snapshot_expected_volume_resources[snapshot.uuid.hex] = (
                        volume_resource
                    )
            openstack_factories.RouterFactory(
                tenant=tenant, project=project, fixed_ips=[f"10.0.0.{i + 1}"]
            )
            port = openstack_factories.PortFactory(
                tenant=tenant, project=project, instance=instance
            )
            openstack_factories.FloatingIPFactory(
                tenant=tenant,
                project=project,
                port=port,
                backend_id=f"fip-{i}",
                address=f"192.168.0.{i + 1}",
            )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def get(self, url, fields, page_size):
        params = [("page_size", page_size), ("field", "uuid")]
        params += [("field", name) for name in fields]
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url, params)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data), page_size)
        return response.data, len(queries)

    def assert_page_size_costs_nothing(self, url, fields):
        self.get(url, fields, 1)  # warm the caches a first request fills
        _, small = self.get(url, fields, self.PAGE_SIZES[0])
        _, large = self.get(url, fields, self.PAGE_SIZES[1])
        self.assertEqual(small, large)

    def test_each_endpoint_costs_the_same_for_any_page_size(self):
        cases = {
            "/api/openstack-volumes/": (
                "instance_marketplace_uuid",
                *MARKETPLACE_FIELDS,
            ),
            "/api/openstack-snapshots/": ("source_volume_marketplace_uuid",),
            "/api/openstack-backups/": ("instance_marketplace_uuid",),
            "/api/openstack-instances/": (
                "volumes",
                "rancher_cluster",
                *MARKETPLACE_FIELDS,
            ),
            "/api/openstack-routers/": ("offering_external_ips",),
            "/api/openstack-floating-ips/": (
                "instance_uuid",
                "instance_name",
                "instance_url",
            ),
        }
        for url, fields in cases.items():
            with self.subTest(url=url):
                self.assert_page_size_costs_nothing(url, fields)

    def test_rancher_nodes_marketplace_uuid_is_batched(self):
        # Warm caches, then verify Resource lookup count stays constant (1 query)
        # between small and large page sizes.
        self.client.get("/api/rancher-nodes/", {"page_size": 1})
        counts = []
        last_rows = []
        for page_size in self.PAGE_SIZES:
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(
                    "/api/rancher-nodes/", {"page_size": page_size}
                )
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(len(response.data), page_size)
            resource_queries = [
                q["sql"] for q in queries if "marketplace_resource" in q["sql"]
            ]
            counts.append(len(resource_queries))
            last_rows = response.data
        self.assertEqual(counts[0], 1)
        self.assertEqual(counts[0], counts[1])
        for row in last_rows:
            expected = self.node_expected_instance_resources[row["uuid"]]
            self.assertEqual(row["instance_marketplace_uuid"], expected.uuid.hex)

    def test_related_marketplace_uuid_values(self):
        response = self.client.get(
            "/api/openstack-volumes/",
            [
                ("page_size", 50),
                ("field", "uuid"),
                ("field", "instance_marketplace_uuid"),
            ],
        )
        self.assertEqual(response.status_code, 200, response.data)
        by_uuid = {row["uuid"]: row for row in response.data}
        for vol_uuid, expected in self.volume_expected_instance_resources.items():
            self.assertEqual(
                by_uuid[vol_uuid]["instance_marketplace_uuid"], expected.uuid.hex
            )

        snapshots, _ = self.get(
            "/api/openstack-snapshots/",
            ("source_volume_marketplace_uuid",),
            self.PAGE_SIZES[0],
        )
        for row in snapshots:
            expected = self.snapshot_expected_volume_resources[row["uuid"]]
            self.assertEqual(row["source_volume_marketplace_uuid"], expected.uuid.hex)

        backups, _ = self.get(
            "/api/openstack-backups/",
            ("instance_marketplace_uuid",),
            self.PAGE_SIZES[0],
        )
        for row in backups:
            expected = self.backup_expected_instance_resources[row["uuid"]]
            self.assertEqual(row["instance_marketplace_uuid"], expected.uuid.hex)

    def test_instance_values(self):
        rows, _ = self.get(
            "/api/openstack-instances/",
            ("volumes", "rancher_cluster", *MARKETPLACE_FIELDS),
            1,
        )
        row = rows[0]

        self.assertEqual(row["marketplace_offering_uuid"], self.offering.uuid.hex)
        self.assertEqual(row["marketplace_resource_state"], "Creating")
        self.assertIsNotNone(row["marketplace_plan_uuid"])
        self.assertIsNotNone(row["rancher_cluster"])
        self.assertEqual(
            row["rancher_cluster"]["marketplace_uuid"],
            self.cluster_resource.uuid.hex,
        )
        # InstanceFactory adds its own system and data volumes, which have no
        # marketplace resource.
        for volume in row["volumes"]:
            resource = self.volume_resources.get(str(volume["uuid"]))
            self.assertEqual(
                volume["marketplace_resource_uuid"],
                resource.uuid.hex if resource else None,
            )
        self.assertTrue(
            any(volume["marketplace_resource_uuid"] for volume in row["volumes"])
        )

    def test_router_and_floating_ip_values(self):
        routers, _ = self.get(
            "/api/openstack-routers/", ("fixed_ips", "offering_external_ips"), 1
        )
        self.assertEqual(
            routers[0]["offering_external_ips"],
            ["200.200.200." + routers[0]["fixed_ips"][0].rsplit(".", 1)[1]],
        )

        fips, _ = self.get(
            "/api/openstack-floating-ips/", ("instance_name", "instance_url"), 1
        )
        self.assertTrue(fips[0]["instance_name"].startswith("instance-"))
        self.assertIn("/api/openstack-instances/", fips[0]["instance_url"])
