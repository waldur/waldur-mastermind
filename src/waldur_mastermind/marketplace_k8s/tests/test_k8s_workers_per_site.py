"""Kubernetes clusters ordered as a number of workers per site."""

import copy

from rest_framework import test
from rest_framework.exceptions import ValidationError

from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    OfferingStates,
)
from waldur_mastermind.marketplace.option_registry import validate_options
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace_k8s import sites as k8s_sites
from waldur_mastermind.proposal.utils import normalize_option_values
from waldur_openstack.tests import factories as openstack_factories

POLICY = {
    "node_configuration_mode": "workers_per_site",
    "min_workers_per_site": 1,
    "max_workers_per_site": 5,
}


def cluster(count=1, flavors=("m1.large",) * 3, uuids=None, sites=None):
    uuids = uuids or ["0" * 32] * len(flavors)
    return {
        "kubernetes_version": "1.30.0",
        "topology": "3-datacenter" if len(flavors) == 3 else "1-datacenter",
        "node_configuration": "workers_per_site",
        "install_longhorn": False,
        "datacenters": [
            {
                "id": f"datacenter-{index}",
                "name": f"Datacenter {index}",
                "openstack_infrastructure": {
                    "uuid": sites[index - 1].uuid.hex if sites else "f" * 32,
                    "name": f"Site {index}",
                },
                "node_groups": [
                    {
                        "id": f"dc{index}-workers",
                        "type": "worker",
                        "node_count": count,
                        "openstack_flavor": {"uuid": uuid, "name": flavor},
                        "disk_config": {"data_disk_size_gb": 100},
                    }
                ],
            }
            for index, (flavor, uuid) in enumerate(zip(flavors, uuids), 1)
        ],
    }


def validate(value, **overrides):
    return validate_options(
        {
            "cluster": {
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": {**POLICY, **overrides},
            }
        },
        {"cluster": value},
    )


class WorkersPerSiteSettingsTest(test.APISimpleTestCase):
    def serializer(self, **default_configs):
        return catalog_serializers.OptionFieldSerializer(
            data={
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": default_configs,
            }
        )

    def test_mode_and_bounds_are_kept(self):
        serializer = self.serializer(**POLICY)

        self.assertTrue(serializer.is_valid(), serializer.errors)
        configs = serializer.validated_data["default_configs"]
        self.assertEqual(configs["node_configuration_mode"], "workers_per_site")
        self.assertEqual(configs["max_workers_per_site"], 5)

    def test_maximum_below_the_minimum_is_refused(self):
        serializer = self.serializer(min_workers_per_site=3, max_workers_per_site=2)
        self.assertFalse(serializer.is_valid())
        self.assertIn("max_workers_per_site", str(serializer.errors))

    def test_unknown_mode_is_refused(self):
        self.assertFalse(self.serializer(node_configuration_mode="pools").is_valid())


class WorkersPerSiteShapeTest(test.APISimpleTestCase):
    def assertRefused(self, value, text="", **overrides):
        with self.assertRaises(ValidationError) as cm:
            validate(value, **overrides)
        self.assertIn(text, str(cm.exception.detail))

    def test_one_worker_group_per_site_is_accepted(self):
        validate(cluster(count=2))
        validate(cluster(count=1, flavors=("m1.large",)))

    def test_marker_must_match_the_offering(self):
        value = cluster()
        del value["node_configuration"]
        self.assertRefused(value, "workers per site")
        self.assertRefused(
            cluster(), "node groups", node_configuration_mode="node_groups"
        )
        # An offering without the setting takes node groups.
        with self.assertRaises(ValidationError):
            validate_options(
                {"cluster": {"type": "k8s_cluster_config", "label": "Cluster"}},
                {"cluster": cluster()},
            )

    def test_longhorn_is_refused(self):
        value = cluster()
        value["install_longhorn"] = True
        self.assertRefused(value, "Longhorn")

    def test_other_groups_are_refused(self):
        value = cluster()
        value["datacenters"][0]["node_groups"].append(
            copy.deepcopy(value["datacenters"][0]["node_groups"][0])
        )
        self.assertRefused(value, "one group of worker nodes")
        value = cluster()
        value["datacenters"][1]["node_groups"][0]["type"] = "storage"
        self.assertRefused(value, "one group of worker nodes")

    def test_count_must_be_the_same_whole_number_within_bounds(self):
        value = cluster(count=2)
        value["datacenters"][2]["node_groups"][0]["node_count"] = 3
        self.assertRefused(value, "same number of workers")
        self.assertRefused(cluster(count="2"), "whole number")
        self.assertRefused(cluster(count=True), "whole number")
        self.assertRefused(cluster(count=6), "between 1 and 5")
        self.assertRefused(cluster(count=1), "between 2 and 5", min_workers_per_site=2)

    def test_one_flavor_name_on_every_site(self):
        self.assertRefused(
            cluster(flavors=("m1.large", "m1.large", "m1.small")), "one flavor"
        )

    def test_node_groups_offering_is_unchanged(self):
        validate_options(
            {"cluster": {"type": "k8s_cluster_config", "label": "Cluster"}},
            {"cluster": {"kubernetes_version": "1.30.0"}},
        )


class WorkersPerSiteChosenSitesTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.project = self.fixture.project
        self.sites = []
        self.flavors = []
        for index in range(3):
            settings = openstack_factories.SettingsFactory()
            self.sites.append(
                factories.OfferingFactory(
                    type=OPENSTACK_TENANT_OFFERING,
                    scope=settings,
                    name=f"Site {index}",
                    shared=True,
                    state=OfferingStates.ACTIVE,
                )
            )
            self.flavors.append(
                {
                    "m1.large": openstack_factories.FlavorFactory(
                        settings=settings,
                        name="m1.large",
                        cores=4,
                        ram=8192 if index < 2 else 8192,
                    ),
                    "m1.odd": openstack_factories.FlavorFactory(
                        settings=settings,
                        name="m1.odd",
                        cores=8 if index == 2 else 4,
                        ram=4096,
                    ),
                }
            )

    def value(self, flavor="m1.large", sites=None, flavor_sites=None):
        sites = sites or self.sites
        flavor_sites = flavor_sites or range(3)
        return cluster(
            flavors=(flavor,) * 3,
            uuids=[self.flavors[index][flavor].uuid.hex for index in flavor_sites],
            sites=sites,
        )

    def check(self, value, **overrides):
        return k8s_sites.check_k8s_clusters(
            {
                "cluster": {
                    "type": "k8s_cluster_config",
                    "default_configs": {**POLICY, **overrides},
                }
            },
            {"cluster": value},
            self.project,
        )

    def assertRefused(self, value, text, **overrides):
        with self.assertRaises(ValidationError) as cm:
            self.check(value, **overrides)
        self.assertIn(text, str(cm.exception.detail))

    def test_each_sites_own_flavor_is_accepted(self):
        self.check(self.value())

    def test_flavor_of_another_site_is_refused(self):
        self.assertRefused(
            self.value(flavor_sites=[0, 0, 2]), "not available on site Site 1"
        )

    def test_flavor_of_different_sizes_is_refused(self):
        self.assertRefused(self.value(flavor="m1.odd"), "differs in size")

    def test_worker_limits_apply(self):
        self.assertRefused(self.value(), "above the maximum", maximal_worker_vcpus=2)

    def test_site_the_organization_cannot_order_is_refused(self):
        private = factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, shared=False, state=OfferingStates.ACTIVE
        )
        sites = [self.sites[0], private, self.sites[2]]
        self.assertRefused(
            self.value(sites=sites), "Datacenter 2 must use a site the organization"
        )

    def test_provider_fixed_sites_are_left_to_their_own_check(self):
        self.check(
            self.value(flavor_sites=[0, 0, 0]),
            infrastructure_mode="provider_fixed",
        )


class WorkersPerSiteReviewFixesTest(test.APITestCase):
    setUp = WorkersPerSiteChosenSitesTest.setUp
    value = WorkersPerSiteChosenSitesTest.value
    check = WorkersPerSiteChosenSitesTest.check
    assertRefused = WorkersPerSiteChosenSitesTest.assertRefused

    def test_value_without_datacenters_is_refused(self):
        with self.assertRaises(ValidationError) as cm:
            validate({"kubernetes_version": "1.30.0"})
        self.assertIn("workers per site", str(cm.exception.detail))
        with self.assertRaises(ValidationError):
            validate({"node_configuration": "workers_per_site"})

    def test_longhorn_given_as_text_is_refused(self):
        value = cluster()
        value["install_longhorn"] = "true"
        with self.assertRaises(ValidationError) as cm:
            validate(value)
        self.assertIn("Longhorn", str(cm.exception.detail))

    def test_one_site_for_two_datacenters_is_refused(self):
        sites = [self.sites[0], self.sites[0], self.sites[2]]
        self.assertRefused(
            self.value(sites=sites, flavor_sites=[0, 0, 2]),
            "Datacenter 2 uses a site another datacenter already uses",
        )

    def test_site_names_come_from_the_database(self):
        value = self.value()
        value["datacenters"][0]["openstack_infrastructure"]["name"] = "spoofed"

        checked = self.check(value)["cluster"]

        self.assertEqual(
            checked["datacenters"][0]["openstack_infrastructure"]["name"], "Site 0"
        )

    def test_order_placed_with_node_groups_is_left_to_its_own_mode(self):
        # The offering switched to workers per site after this order was
        # placed with node groups: its stored value is not held to the mode.
        value = self.value(flavor="m1.odd")
        del value["node_configuration"]

        self.check(value)

    def test_approval_does_not_apply_later_requirements(self):
        k8s_sites.check_k8s_clusters(
            {
                "cluster": {
                    "type": "k8s_cluster_config",
                    "default_configs": {**POLICY, "maximal_worker_vcpus": 2},
                }
            },
            {"cluster": self.value()},
            self.project,
            enforce_limits=False,
        )


class WorkersPerSiteOtherPathsTest(test.APITestCase):
    OPTIONS = {
        "order": ["cluster"],
        "options": {
            "cluster": {
                "type": "k8s_cluster_config",
                "label": "Cluster",
                "default_configs": POLICY,
            }
        },
    }

    def test_it_cannot_be_a_resource_option(self):
        fixture = structure_fixtures.ProjectFixture()
        offering = factories.OfferingFactory(customer=fixture.customer)
        self.client.force_authenticate(fixture.staff)

        response = self.client.post(
            factories.OfferingFactory.get_url(offering, "update_resource_options"),
            {"resource_options": self.OPTIONS},
            format="json",
        )

        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("resource option", str(response.data))

    def test_fixed_sites_can_be_a_resource_option(self):
        self.assertEqual(
            k8s_sites.project_checked_options(
                {
                    "cluster": {
                        "type": "k8s_cluster_config",
                        "default_configs": {
                            **POLICY,
                            "infrastructure_mode": "provider_fixed",
                        },
                    }
                }
            ),
            [],
        )

    def test_it_cannot_be_requested_through_a_call(self):
        offering = factories.OfferingFactory(options=self.OPTIONS)

        with self.assertRaises(ValidationError) as cm:
            normalize_option_values({"cluster": cluster()}, offering)

        self.assertIn("cannot be requested through a call", str(cm.exception.detail))
