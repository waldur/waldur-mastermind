"""Kubernetes clusters ordered into the project's existing VPCs."""

import copy
from typing import Any, cast

from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
    OfferingStates,
    OrderStates,
)
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_k8s import sites as k8s_sites
from waldur_mastermind.proposal.utils import normalize_option_values
from waldur_openstack.tests import factories as openstack_factories

OPTIONS: dict[str, Any] = {
    "cluster": {
        "type": "k8s_cluster_config",
        "label": "Cluster",
        "default_configs": {
            "infrastructure_mode": "customer_vpc",
            "available_kubernetes_versions": "1.30.0",
            "minimal_worker_vcpus": 4,
        },
    }
}


class CustomerVpcMixin:
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.site = self.make_site("Site A")

    def make_site(self, name="Site"):
        settings = openstack_factories.SettingsFactory()
        site = factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, name=name, scope=settings
        )
        cast(Any, site).test_flavors = {
            "m1.large": openstack_factories.FlavorFactory(
                settings=settings, name="m1.large", cores=4, ram=8192
            ),
            "m1.small": openstack_factories.FlavorFactory(
                settings=settings, name="m1.small", cores=1, ram=1024
            ),
        }
        return site

    def make_vpc(self, project=None, state=models.Resource.States.OK, site=None):
        project = project or self.project
        site = site or self.site
        tenant = openstack_factories.TenantFactory(project=project)
        vpc = factories.ResourceFactory(
            offering=site,
            project=project,
            scope=tenant,
            state=state,
            backend_id=f"tenant-{tenant.pk}",
        )
        network = openstack_factories.NetworkFactory(tenant=tenant, is_external=False)
        subnet = openstack_factories.SubNetFactory(
            network=network, tenant=tenant, cidr="10.0.0.0/24"
        )
        offerings = {
            offering_type: factories.OfferingFactory(
                type=offering_type,
                parent=site,
                project=project,
                customer=project.customer,
                scope=tenant,
            )
            for offering_type in (
                OPENSTACK_INSTANCE_OFFERING,
                OPENSTACK_VOLUME_OFFERING,
            )
        }
        return vpc, network, subnet, offerings

    def group(self, site=None, flavor="m1.large", group_type="worker"):
        site = site or self.site
        return {
            "id": "g",
            "type": group_type,
            "node_count": 1,
            "openstack_flavor": {
                "uuid": site.test_flavors[flavor].uuid.hex,
                "name": flavor,
            },
            "disk_config": {"data_disk_size_gb": 100, "virtual_san_disk_size_gb": 500},
        }

    def cluster(self, *datacenters):
        return {
            "kubernetes_version": "1.30.0",
            "topology": "1-datacenter" if len(datacenters) == 1 else "3-datacenter",
            "datacenters": [
                {
                    "id": f"datacenter-{position}",
                    "name": f"Datacenter {position}",
                    "node_groups": [self.group()],
                    **datacenter,
                }
                for position, datacenter in enumerate(datacenters, 1)
            ],
        }

    def picked(self, vpc, network=None, subnet=None):
        datacenter = {"vpc": {"uuid": vpc.uuid.hex}}
        if network:
            datacenter["network"] = {"uuid": network.uuid.hex}
        if subnet:
            datacenter["subnet"] = {"uuid": subnet.uuid.hex}
        return datacenter


class CheckCustomerVpcsTest(CustomerVpcMixin, test.APITestCase):
    def check(self, value, options=OPTIONS):
        return k8s_sites.check_k8s_clusters(options, {"cluster": value}, self.project)

    def assertRefused(self, value):
        with self.assertRaises(ValidationError) as cm:
            self.check(value)
        self.assertIn("cluster", cm.exception.detail)

    def test_vpc_network_and_subnet_are_resolved(self):
        vpc, network, subnet, offerings = self.make_vpc()

        [datacenter] = self.check(self.cluster(self.picked(vpc, network, subnet)))[
            "cluster"
        ]["datacenters"]

        self.assertEqual(
            datacenter["vpc"],
            {
                "uuid": vpc.uuid.hex,
                "name": vpc.name,
                "backend_id": vpc.backend_id,
                "tenant_uuid": vpc.scope.uuid.hex,
            },
        )
        self.assertEqual(
            datacenter["openstack_infrastructure"],
            {"uuid": self.site.uuid.hex, "name": "Site A"},
        )
        self.assertEqual(
            datacenter["network"], {"uuid": network.uuid.hex, "name": network.name}
        )
        self.assertEqual(
            datacenter["subnet"],
            {"uuid": subnet.uuid.hex, "name": subnet.name, "cidr": "10.0.0.0/24"},
        )
        self.assertEqual(
            datacenter["instance_offering"]["uuid"],
            offerings[OPENSTACK_INSTANCE_OFFERING].uuid.hex,
        )
        self.assertEqual(
            datacenter["volume_offering"]["uuid"],
            offerings[OPENSTACK_VOLUME_OFFERING].uuid.hex,
        )

    def test_network_and_subnet_are_optional(self):
        vpc, *_ = self.make_vpc()

        [datacenter] = self.check(self.cluster(self.picked(vpc)))["cluster"][
            "datacenters"
        ]

        self.assertNotIn("network", datacenter)
        self.assertNotIn("subnet", datacenter)

    def test_client_names_are_replaced(self):
        vpc, network, *_ = self.make_vpc()
        picked = self.picked(vpc, network)
        picked["vpc"]["name"] = "spoofed"
        picked["vpc"]["tenant_uuid"] = "0" * 32
        picked["openstack_infrastructure"] = {"uuid": "x", "name": "spoofed"}
        picked["instance_offering"] = {"uuid": "x", "name": "spoofed"}

        [datacenter] = self.check(self.cluster(picked))["cluster"]["datacenters"]

        self.assertEqual(datacenter["vpc"]["name"], vpc.name)
        self.assertEqual(datacenter["vpc"]["tenant_uuid"], vpc.scope.uuid.hex)
        self.assertEqual(datacenter["openstack_infrastructure"]["name"], "Site A")
        self.assertNotEqual(datacenter["instance_offering"]["name"], "spoofed")

    def test_another_projects_vpc_is_refused(self):
        vpc, *_ = self.make_vpc(project=structure_factories.ProjectFactory())
        self.assertRefused(self.cluster(self.picked(vpc)))

    def test_vpc_not_in_state_ok_is_refused(self):
        vpc, *_ = self.make_vpc(state=models.Resource.States.TERMINATED)
        self.assertRefused(self.cluster(self.picked(vpc)))

    def test_resource_that_is_not_a_vpc_is_refused(self):
        other = factories.ResourceFactory(project=self.project)
        self.assertRefused(self.cluster(self.picked(other)))

    def test_missing_or_malformed_vpc_is_refused(self):
        self.assertRefused(self.cluster({}))
        self.assertRefused(self.cluster({"vpc": "abc"}))
        self.assertRefused(self.cluster({"vpc": {"uuid": "not-a-uuid"}}))
        self.assertRefused({"kubernetes_version": "1.30.0"})
        self.assertRefused({"kubernetes_version": "1.30.0", "datacenters": ["x"]})

    def test_network_of_another_vpc_is_refused(self):
        vpc, *_ = self.make_vpc()
        _, other_network, *_ = self.make_vpc()
        self.assertRefused(self.cluster(self.picked(vpc, other_network)))

    def test_subnet_of_another_network_is_refused(self):
        vpc, network, *_ = self.make_vpc()
        _, _, other_subnet, _ = self.make_vpc()
        self.assertRefused(self.cluster(self.picked(vpc, network, other_subnet)))

    def test_subnet_without_network_is_refused(self):
        vpc, _, subnet, _ = self.make_vpc()
        self.assertRefused(self.cluster(self.picked(vpc, subnet=subnet)))

    def test_same_vpc_for_two_datacenters_is_refused(self):
        vpc, *_ = self.make_vpc()
        self.assertRefused(self.cluster(self.picked(vpc), self.picked(vpc)))

    def test_vpcs_on_different_sites_are_accepted(self):
        sites = [self.make_site(f"Site {index}") for index in range(3)]
        vpcs = [self.make_vpc(site=site)[0] for site in sites]

        value = self.check(
            self.cluster(
                *(
                    {**self.picked(vpc), "node_groups": [self.group(site)]}
                    for vpc, site in zip(vpcs, sites)
                )
            )
        )

        self.assertEqual(
            [dc["vpc"]["uuid"] for dc in value["cluster"]["datacenters"]],
            [vpc.uuid.hex for vpc in vpcs],
        )

    def test_other_modes_are_left_as_sent(self):
        options = {
            "cluster": {
                "type": "k8s_cluster_config",
                "default_configs": {"infrastructure_mode": "customer_choice"},
            }
        }
        value = self.cluster({"vpc": {"uuid": "anything"}})

        self.assertEqual(self.check(value, options), {"cluster": value})

    def test_submitted_attributes_are_not_mutated(self):
        vpc, *_ = self.make_vpc()
        attributes = {"cluster": self.cluster(self.picked(vpc))}

        k8s_sites.check_k8s_clusters(OPTIONS, attributes, self.project)

        self.assertNotIn("instance_offering", attributes["cluster"]["datacenters"][0])


class CustomerVpcOrderTest(CustomerVpcMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.offering = factories.OfferingFactory(
            state=OfferingStates.ACTIVE,
            type="Support.OfferingTemplate",
            options={"order": ["cluster"], "options": OPTIONS},
        )
        self.plan = factories.PlanFactory(offering=self.offering)

    def create_order(self, value):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.post(
            factories.OrderFactory.get_list_url(),
            {
                "project": structure_factories.ProjectFactory.get_url(self.project),
                "offering": factories.OfferingFactory.get_public_url(self.offering),
                "plan": factories.PlanFactory.get_public_url(self.plan),
                "attributes": {"name": "cluster-1", "cluster": value},
            },
        )

    def test_order_stores_the_resolved_vpc(self):
        vpc, network, subnet, _ = self.make_vpc()

        response = self.create_order(self.cluster(self.picked(vpc, network, subnet)))

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        order = models.Order.objects.get(uuid=response.data["uuid"])
        [datacenter] = order.attributes["cluster"]["datacenters"]
        self.assertEqual(datacenter["vpc"]["uuid"], vpc.uuid.hex)
        self.assertEqual(datacenter["subnet"]["cidr"], "10.0.0.0/24")
        self.assertIsNotNone(datacenter["instance_offering"])

    def test_order_with_another_projects_vpc_is_refused(self):
        vpc, *_ = self.make_vpc(project=structure_factories.ProjectFactory())

        response = self.create_order(self.cluster(self.picked(vpc)))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cluster", str(response.data))


class CustomerVpcReviewFixesTest(CustomerVpcMixin, test.APITestCase):
    def check(self, value):
        return k8s_sites.check_k8s_clusters(OPTIONS, {"cluster": value}, self.project)

    def assertRefused(self, value):
        with self.assertRaises(ValidationError) as cm:
            self.check(value)
        self.assertIn("cluster", cm.exception.detail)

    def test_flavor_of_another_site_is_refused(self):
        vpc, *_ = self.make_vpc()
        other = self.make_site("Other")
        self.assertRefused(
            self.cluster({**self.picked(vpc), "node_groups": [self.group(other)]})
        )

    def test_worker_flavor_below_the_minimum_is_refused(self):
        vpc, *_ = self.make_vpc()
        for group_type in ("worker", "combined"):
            self.assertRefused(
                self.cluster(
                    {
                        **self.picked(vpc),
                        "node_groups": [
                            self.group(flavor="m1.small", group_type=group_type)
                        ],
                    }
                )
            )

    def test_worker_flavor_above_the_maximum_is_refused(self):
        vpc, *_ = self.make_vpc()
        options = {
            "cluster": {
                **OPTIONS["cluster"],
                "default_configs": {
                    **OPTIONS["cluster"]["default_configs"],
                    "maximal_worker_vcpus": 2,
                },
            }
        }
        with self.assertRaises(ValidationError) as cm:
            k8s_sites.check_k8s_clusters(
                options, {"cluster": self.cluster(self.picked(vpc))}, self.project
            )
        self.assertIn("above the maximum", str(cm.exception.detail))
        # The same cluster within the maximum is accepted.
        options["cluster"]["default_configs"]["maximal_worker_vcpus"] = 4
        k8s_sites.check_k8s_clusters(
            options, {"cluster": self.cluster(self.picked(vpc))}, self.project
        )

    def test_storage_group_may_use_a_small_flavor(self):
        vpc, *_ = self.make_vpc()
        self.check(
            self.cluster(
                {
                    **self.picked(vpc),
                    "node_groups": [
                        self.group(),
                        self.group(flavor="m1.small", group_type="storage"),
                    ],
                }
            )
        )

    def test_malformed_node_groups_are_refused(self):
        vpc, *_ = self.make_vpc()
        for groups in ([], "x", [{"type": "gpu"}], [{"type": "worker"}]):
            self.assertRefused(
                self.cluster({**self.picked(vpc), "node_groups": groups})
            )

    def test_vpc_without_its_offerings_is_refused(self):
        vpc, _, _, offerings = self.make_vpc()
        offerings[OPENSTACK_VOLUME_OFFERING].delete()
        self.assertRefused(self.cluster(self.picked(vpc)))

    def test_offerings_left_in_another_project_still_count(self):
        vpc, _, _, offerings = self.make_vpc()
        other_project = structure_factories.ProjectFactory(
            customer=self.project.customer
        )
        for offering in offerings.values():
            offering.project = other_project
            offering.save(update_fields=["project"])

        [datacenter] = self.check(self.cluster(self.picked(vpc)))["cluster"][
            "datacenters"
        ]

        self.assertEqual(
            datacenter["instance_offering"]["uuid"],
            offerings[OPENSTACK_INSTANCE_OFFERING].uuid.hex,
        )


class CustomerVpcOtherPathsTest(CustomerVpcMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.fixture.staff)

    def test_offering_may_not_have_it_as_a_resource_option(self):
        offering = factories.OfferingFactory(customer=self.fixture.customer)
        url = factories.OfferingFactory.get_url(offering, "update_resource_options")

        response = self.client.post(
            url,
            {"resource_options": {"order": ["cluster"], "options": OPTIONS}},
            format="json",
        )

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("resource option", str(response.data))

    def test_call_request_may_not_carry_it(self):
        offering = factories.OfferingFactory(
            options={"order": ["cluster"], "options": OPTIONS}
        )
        vpc, *_ = self.make_vpc()

        with self.assertRaises(ValidationError) as cm:
            normalize_option_values(
                {"cluster": self.cluster(self.picked(vpc))}, offering
            )

        self.assertIn("cluster", str(cm.exception.detail))

    def pending_order(self, cluster):
        offering = factories.OfferingFactory(
            options={"order": ["cluster"], "options": OPTIONS},
            customer=self.fixture.customer,
        )
        resource = factories.ResourceFactory(offering=offering, project=self.project)
        return factories.OrderFactory(
            offering=offering,
            project=self.project,
            resource=resource,
            state=OrderStates.PENDING_PROVIDER,
            attributes={"cluster": cluster},
        )

    def approve(self, order):
        return self.client.post(
            factories.OrderFactory.get_url(order, "approve_by_provider"),
            {},
            format="json",
        )

    def test_provider_cannot_approve_a_cluster_in_another_projects_vpc(self):
        vpc, *_ = self.make_vpc(project=structure_factories.ProjectFactory())
        order = self.pending_order(self.cluster(self.picked(vpc)))

        response = self.approve(order)

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("project's VPCs", str(response.data))
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

    def test_requirements_set_after_ordering_do_not_block_approval(self):
        vpc, *_ = self.make_vpc()
        order = self.pending_order(self.cluster(self.picked(vpc)))
        options = copy.deepcopy(order.offering.options)
        options["options"]["cluster"]["default_configs"]["maximal_worker_vcpus"] = 2
        order.offering.options = options
        order.offering.save(update_fields=["options"])

        response = self.approve(order)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_provider_approves_a_cluster_in_the_projects_vpc(self):
        vpc, *_ = self.make_vpc()
        order = self.pending_order(self.cluster(self.picked(vpc)))

        response = self.approve(order)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_edit_of_a_pending_order_is_checked(self):
        vpc, *_ = self.make_vpc(project=structure_factories.ProjectFactory())
        order = self.pending_order(self.cluster(self.picked(self.make_vpc()[0])))
        order.state = OrderStates.PENDING_CONSUMER
        order.created_by = self.fixture.staff
        order.save(update_fields=["state", "created_by"])

        response = self.client.patch(
            factories.OrderFactory.get_url(order),
            {"attributes": {"cluster": self.cluster(self.picked(vpc))}},
            format="json",
        )

        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn("project's VPCs", str(response.data))


class CustomerVpcWorkersPerSiteTest(CustomerVpcMixin, test.APITestCase):
    OPTIONS = {
        "cluster": {
            **OPTIONS["cluster"],
            "default_configs": {
                **OPTIONS["cluster"]["default_configs"],
                "node_configuration_mode": "workers_per_site",
            },
        }
    }

    def value(self, picks):
        cluster = self.cluster(
            *(
                {**self.picked(vpc), "node_groups": [self.group(site, flavor)]}
                for vpc, site, flavor in picks
            )
        )
        cluster["node_configuration"] = "workers_per_site"
        return cluster

    def test_one_flavor_on_every_vpc_site_is_accepted(self):
        sites = [self.make_site(f"Site {index}") for index in range(3)]
        picks = [(self.make_vpc(site=site)[0], site, "m1.large") for site in sites]

        k8s_sites.check_k8s_clusters(
            self.OPTIONS, {"cluster": self.value(picks)}, self.project
        )

    def test_flavor_of_different_sizes_is_refused(self):
        sites = [self.make_site(f"Site {index}") for index in range(3)]
        # m1.large on the last site is bigger than on the others.
        sites[2].test_flavors["m1.large"].cores = 8
        sites[2].test_flavors["m1.large"].save(update_fields=["cores"])
        picks = [(self.make_vpc(site=site)[0], site, "m1.large") for site in sites]

        with self.assertRaises(ValidationError) as cm:
            k8s_sites.check_k8s_clusters(
                self.OPTIONS, {"cluster": self.value(picks)}, self.project
            )
        self.assertIn("differs in size", str(cm.exception.detail))
