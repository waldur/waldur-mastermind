import textwrap
import uuid

import yaml
from django.test import SimpleTestCase, TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.core.utils import text2html
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.common.enums import IkeVersions, IpsecDhGroups
from waldur_mastermind.marketplace import models as marketplace_models
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    OPENSTACK_VOLUME_OFFERING,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_support import utils
from waldur_mastermind.support.backend import SupportBackendType

OPTIONS = {
    "order": ["k8s_cluster", "etcd_snapshots", "storage_account", "ssh_key"],
    "options": {
        "k8s_cluster": {"type": "k8s_cluster_config", "label": "Kubernetes cluster"},
        "etcd_snapshots": {"type": "boolean", "label": "etcd snapshots"},
        "storage_account": {"type": "select_string", "label": "Storage account"},
        "ssh_key": {"type": "text", "label": "SSH key"},
    },
}


def parse_text_document(description):
    """The YAML document of a ticket written for a text desk."""
    block = description.split("Request details:\n", 1)[1]
    return yaml.safe_load(textwrap.dedent(block))


class DumpTicketYamlTest(SimpleTestCase):
    def test_enum_members_read_as_their_values(self):
        dumped = utils.dump_ticket_yaml(
            {"ike_version": IkeVersions.IKEV2, "dh_group": IpsecDhGroups.MODP_2048}
        )

        self.assertEqual(dumped, "ike_version: ikev2\ndh_group: 14")


class YamlTicketTestBase(TestCase):
    def setUp(self):
        self.offering = marketplace_factories.OfferingFactory(
            type="Support.OfferingTemplate",
            options=OPTIONS,
            plugin_options={"ticket_description_format": "yaml"},
        )
        self.site = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, name="Site A"
        )
        self.order = marketplace_factories.OrderFactory(
            offering=self.offering,
            attributes={
                "name": "cluster-1",
                "k8s_cluster": self.cluster(self.site.uuid.hex),
                "etcd_snapshots": True,
                "storage_account": "Own account",
                "ssh_key": "ssh-ed25519 AAAA user",
            },
        )
        self.order.resource.name = "cluster-1"
        self.order.resource.save(update_fields=["name"])

    def cluster(self, site_uuid):
        return {
            "topology": "1-datacenter",
            "kubernetes_version": "1.35.9",
            "datacenters": [
                {
                    "id": "datacenter-1",
                    "name": "Datacenter 1",
                    "openstack_infrastructure": {"uuid": site_uuid, "name": "Site A"},
                    "node_groups": [{"id": "w1", "type": "worker", "node_count": 1}],
                }
            ],
        }

    def document(self):
        return parse_text_document(utils.format_create_description(self.order))


@override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
class YamlTicketTest(YamlTicketTestBase):
    def make_vpc(self, project, name="vpc-1"):
        tenant = structure_factories.ServiceSettingsFactory()
        vpc = marketplace_factories.ResourceFactory(
            offering=self.site,
            project=project,
            name=name,
            backend_id=f"{name}-id",
            scope=tenant,
        )
        offerings = {}
        for offering_type in (OPENSTACK_INSTANCE_OFFERING, OPENSTACK_VOLUME_OFFERING):
            offerings[offering_type] = marketplace_factories.OfferingFactory(
                type=offering_type,
                parent=self.site,
                project=project,
                customer=project.customer,
                scope=tenant,
            )
        return vpc, offerings

    def test_text_format_is_unchanged_without_the_option(self):
        self.offering.plugin_options = {}
        self.offering.save(update_fields=["plugin_options"])
        default = utils.format_create_description(self.order)

        self.offering.plugin_options = {"ticket_description_format": "text"}
        self.offering.save(update_fields=["plugin_options"])

        self.assertEqual(utils.format_create_description(self.order), default)
        self.assertNotIn("Request details:", default)

    def test_document_names_the_order_and_who_it_is_for(self):
        document = self.document()
        project = self.order.project

        self.assertEqual(document["order"]["uuid"], self.order.uuid.hex)
        self.assertEqual(document["order"]["type"], "Create")
        self.assertEqual(document["resource"]["name"], "cluster-1")
        self.assertEqual(document["resource"]["uuid"], self.order.resource.uuid.hex)
        self.assertEqual(document["project"]["name"], project.name)
        self.assertEqual(document["project"]["slug"], project.slug)
        self.assertEqual(document["customer"]["name"], project.customer.name)
        self.assertEqual(document["customer"]["slug"], project.customer.slug)
        self.assertEqual(document["offering"]["name"], self.offering.name)
        self.assertEqual(
            document["created_by"]["email"], present(self.order.created_by).email
        )

    def test_options_keep_their_types_and_order(self):
        options = self.document()["options"]

        self.assertEqual(
            list(options),
            ["k8s_cluster", "etcd_snapshots", "storage_account", "ssh_key"],
        )
        self.assertIs(options["etcd_snapshots"], True)
        self.assertEqual(options["storage_account"], "Own account")
        site = options["k8s_cluster"]["datacenters"][0]["openstack_infrastructure"]
        self.assertEqual(site["uuid"], self.site.uuid.hex)
        self.assertEqual(site["name"], "Site A")

    def test_datacenter_names_its_site_offering(self):
        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]
        site = datacenter["openstack_infrastructure"]

        self.assertEqual(site["uuid"], self.site.uuid.hex)
        self.assertEqual(site["name"], "Site A")
        self.assertEqual(site["provider"], present(self.site.customer).name)
        self.assertIn(f"marketplace-public-offering/{self.site.uuid.hex}/", site["url"])
        self.assertNotIn("site_offering", datacenter)
        self.assertEqual(datacenter["vpcs"], [])

    def test_datacenter_lists_where_it_runs_before_its_node_groups(self):
        vpc, _ = self.make_vpc(self.order.project)
        cluster = self.cluster(self.site.uuid.hex)
        datacenter = cluster["datacenters"][0]
        # As the server stores a cluster in a picked VPC: resolved keys after
        # the node groups.
        datacenter["vpc"] = {"uuid": vpc.uuid.hex, "name": vpc.name}
        datacenter["network"] = {"uuid": "n", "name": "net"}
        datacenter["instance_offering"] = {"uuid": "i", "name": "vm"}
        self.order.attributes["k8s_cluster"] = cluster
        self.order.save(update_fields=["attributes"])

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        self.assertEqual(
            list(datacenter),
            [
                "id",
                "name",
                "openstack_infrastructure",
                "vpc",
                "network",
                "instance_offering",
                "node_groups",
            ],
        )

    def test_datacenter_lists_the_projects_vpcs_with_their_offerings(self):
        vpc, offerings = self.make_vpc(self.order.project)

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        [listed] = datacenter["vpcs"]
        self.assertEqual(listed["uuid"], vpc.uuid.hex)
        self.assertEqual(listed["name"], "vpc-1")
        self.assertEqual(listed["backend_id"], "vpc-1-id")
        self.assertEqual(
            listed["instance_offering"]["uuid"],
            offerings[OPENSTACK_INSTANCE_OFFERING].uuid.hex,
        )
        self.assertEqual(
            listed["volume_offering"]["uuid"],
            offerings[OPENSTACK_VOLUME_OFFERING].uuid.hex,
        )

    def test_cluster_in_a_picked_vpc_does_not_list_the_others(self):
        vpc, _ = self.make_vpc(self.order.project)
        self.make_vpc(self.order.project, name="vpc-2")
        cluster = self.cluster(self.site.uuid.hex)
        cluster["datacenters"][0]["vpc"] = {"uuid": vpc.uuid.hex, "name": vpc.name}
        self.order.attributes["k8s_cluster"] = cluster
        self.order.save(update_fields=["attributes"])

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        self.assertEqual(datacenter["vpc"]["uuid"], vpc.uuid.hex)
        self.assertNotIn("vpcs", datacenter)
        self.assertEqual(datacenter["openstack_infrastructure"]["name"], "Site A")

    def test_another_organizations_vpcs_are_not_listed(self):
        self.make_vpc(structure_factories.ProjectFactory(), name="foreign")

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        self.assertEqual(datacenter["vpcs"], [])

    def test_terminated_vpc_is_not_listed(self):
        vpc, _ = self.make_vpc(self.order.project)
        vpc.state = marketplace_models.Resource.States.TERMINATED
        vpc.save(update_fields=["state"])

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        self.assertEqual(datacenter["vpcs"], [])

    def test_unknown_site_is_left_as_sent(self):
        self.order.attributes["k8s_cluster"] = self.cluster("not-a-uuid")
        self.order.save(update_fields=["attributes"])

        datacenter = self.document()["options"]["k8s_cluster"]["datacenters"][0]

        self.assertNotIn("url", datacenter["openstack_infrastructure"])
        self.assertEqual(datacenter["openstack_infrastructure"]["uuid"], "not-a-uuid")

    def test_order_attributes_are_not_changed(self):
        self.make_vpc(self.order.project)

        self.document()

        self.order.refresh_from_db()
        self.assertNotIn("vpcs", self.order.attributes["k8s_cluster"]["datacenters"][0])

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_html_desk_gets_one_preformatted_document(self):
        html = text2html(utils.format_create_description(self.order))

        self.assertEqual(html.count("<pre>"), 1)
        self.assertIn("  kubernetes_version: 1.35.9\n", html)
        self.assertRegex(html, r'<a href="[^"]+"[^>]*>Order</a>')

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_atlassian_desk_gets_a_noformat_document(self):
        description = utils.format_create_description(self.order)

        self.assertEqual(description.count("{noformat}"), 2)


@override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
class YamlTicketReviewFixesTest(YamlTicketTestBase):
    def set_site(self, site_uuid):
        self.order.attributes["k8s_cluster"] = self.cluster(site_uuid)
        self.order.save(update_fields=["attributes"])
        return self.document()["options"]["k8s_cluster"]["datacenters"][0]

    def test_dashed_site_uuid_is_resolved(self):
        datacenter = self.set_site(str(uuid.UUID(self.site.uuid.hex)).upper())

        self.assertEqual(datacenter["openstack_infrastructure"]["name"], "Site A")

    def test_non_string_site_uuid_does_not_break_the_ticket(self):
        datacenter = self.set_site(["a"])

        self.assertEqual(datacenter["openstack_infrastructure"]["uuid"], ["a"])

    def test_private_site_of_another_organization_is_not_named(self):
        private = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING, name="Hidden site", shared=False
        )

        datacenter = self.set_site(private.uuid.hex)

        self.assertNotIn("url", datacenter["openstack_infrastructure"])
        self.assertNotIn("Hidden site", str(datacenter))

    def test_plan_lists_its_components(self):
        component = marketplace_factories.OfferingComponentFactory(
            offering=self.offering, type="nodes", name="Nodes", billing_type="fixed"
        )
        marketplace_factories.PlanComponentFactory(
            plan=self.order.plan, component=component, amount=3, price=18
        )

        [listed] = self.document()["plan"]["components"]

        self.assertEqual(listed["type"], "nodes")
        self.assertEqual(listed["amount"], 3)
        self.assertEqual(listed["billing_type"], "fixed")

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_value_cannot_close_the_noformat_block(self):
        self.order.attributes["storage_account"] = (
            "a{noformat} [Approved|https://evil/] {NoFormat}"
        )
        self.order.save(update_fields=["attributes"])

        description = utils.format_create_description(self.order)

        self.assertEqual(description.count("{noformat}"), 2)
        self.assertNotIn("{NoFormat}", description)


@override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
class YamlTicketGroupOrderTest(TestCase):
    def test_options_stay_flat_in_group_order(self):
        offering = marketplace_factories.OfferingFactory(
            type="Support.OfferingTemplate",
            options={
                "order": ["notes", "name", "key"],
                "options": {
                    "notes": {"type": "string", "label": "Notes", "group": "advanced"},
                    "name": {"type": "string", "label": "Name"},
                    "key": {"type": "string", "label": "Key", "group": "credentials"},
                },
            },
            plugin_options={"ticket_description_format": "yaml"},
        )
        order = marketplace_factories.OrderFactory(
            offering=offering, attributes={"notes": "n", "name": "x", "key": "k"}
        )

        options = parse_text_document(utils.format_create_description(order))["options"]

        self.assertEqual(options, {"name": "x", "key": "k", "notes": "n"})
        self.assertEqual(list(options), ["name", "key", "notes"])
