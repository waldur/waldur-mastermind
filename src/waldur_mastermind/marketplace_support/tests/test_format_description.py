import datetime

from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.core.utils import text2html
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    OPENSTACK_TENANT_OFFERING,
    BillingTypes,
    OrderTypes,
)
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_support import utils
from waldur_mastermind.proposal.tests import factories as proposal_factories
from waldur_mastermind.support.backend import SupportBackendType


class FormatCreateDescriptionTest(TestCase):
    def test_start_date_included_when_set(self):
        order = marketplace_factories.OrderFactory(
            start_date=datetime.date(2026, 6, 1),
        )
        description = utils.format_create_description(order)
        self.assertIn("Start date: June 1, 2026", description)

    def test_end_date_included_when_set(self):
        order = marketplace_factories.OrderFactory()
        order.resource.end_date = datetime.date(2026, 12, 31)
        order.resource.save(update_fields=["end_date"])
        description = utils.format_create_description(order)
        self.assertIn("End date: Dec. 31, 2026", description)

    def test_dates_included_when_both_set(self):
        order = marketplace_factories.OrderFactory(
            start_date=datetime.date(2026, 6, 1),
        )
        order.resource.end_date = datetime.date(2026, 12, 31)
        order.resource.save(update_fields=["end_date"])
        description = utils.format_create_description(order)
        self.assertIn("Start date:", description)
        self.assertIn("End date:", description)

    def test_dates_not_included_when_not_set(self):
        order = marketplace_factories.OrderFactory(
            start_date=None,
        )
        order.resource.end_date = None
        order.resource.save(update_fields=["end_date"])
        description = utils.format_create_description(order)
        self.assertNotIn("Start date:", description)
        self.assertNotIn("End date:", description)

    def test_restoration_note_included_for_restore_order(self):
        order = marketplace_factories.OrderFactory(type=OrderTypes.RESTORE)
        description = utils.format_create_description(order)
        self.assertIn(
            "This is a restoration request for a previously terminated resource.",
            description,
        )

    def test_restoration_note_not_included_for_create_order(self):
        order = marketplace_factories.OrderFactory(type=OrderTypes.CREATE)
        description = utils.format_create_description(order)
        self.assertNotIn("restoration request", description)

    def test_create_description_without_plan(self):
        order = marketplace_factories.OrderFactory(plan=None, limits={"cpu": 10})
        marketplace_factories.OfferingComponentFactory(
            offering=order.offering,
            type="cpu",
            name="CPU",
            measured_unit="cores",
            billing_type=BillingTypes.LIMIT,
        )
        description = utils.format_create_description(order)
        self.assertIn("Plan details:\n    Plan: none", description)
        self.assertIn(f"Resource UUID: {order.resource.uuid}", description)
        self.assertIn("CPU (cpu): 10 cores", description)
        self.assertIn(f"Email: {present(order.created_by).email}", description)


class FormatDeleteDescriptionTest(TestCase):
    def test_delete_description_without_plan(self):
        order = marketplace_factories.OrderFactory(type=OrderTypes.TERMINATE, plan=None)
        order.resource.plan = None
        order.resource.save(update_fields=["plan"])
        description = utils.format_delete_description(order)
        self.assertIn("Plan: none", description)
        self.assertIn(
            f"Marketplace resource UUID: {order.resource.uuid.hex}", description
        )


class FormatCreateDescriptionApplicantTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.proposal = proposal_factories.ProposalFactory(
            project=self.fixture.project, name="Cold storage for imaging"
        )
        self.applicant = present(self.proposal.created_by)

    def make_allocated_order(self):
        order = marketplace_factories.OrderFactory(
            project=self.fixture.project, placed_automatically=True
        )
        proposal_factories.RequestedResourceFactory(
            proposal=self.proposal, resource=order.resource
        )
        return order

    def test_applicant_and_proposal_included_for_allocated_order(self):
        order = self.make_allocated_order()
        description = utils.format_create_description(order)
        self.assertIn(
            f"Applicant: {self.applicant.full_name} (e-mail: {self.applicant.email})",
            description,
        )
        self.assertIn("Proposal: Cold storage for imaging (", description)
        self.assertIn(f"proposals/{self.proposal.uuid.hex}/", description)

    def test_applicant_not_included_for_order_placed_by_a_person(self):
        # A proposal in the same project does not make every order in it an
        # allocation: only the resource the proposal granted is linked to it.
        order = marketplace_factories.OrderFactory(project=self.fixture.project)
        description = utils.format_create_description(order)
        self.assertNotIn("Applicant:", description)
        self.assertNotIn("Proposal:", description)

    def test_proposal_included_when_applicant_is_gone(self):
        self.proposal.created_by = None
        self.proposal.save(update_fields=["created_by"])
        order = self.make_allocated_order()
        description = utils.format_create_description(order)
        self.assertNotIn("Applicant:", description)
        self.assertIn("Proposal: Cold storage for imaging (", description)


class FormatCreateDescriptionTeamTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.manager = self.fixture.manager
        self.member = self.fixture.member
        self.offering = marketplace_factories.OfferingFactory()

    def make_order(self, track_membership):
        self.offering.plugin_options = {
            "enable_issues_for_membership_changes": track_membership
        }
        self.offering.save()
        return marketplace_factories.OrderFactory(
            project=self.fixture.project, offering=self.offering
        )

    def test_team_included_when_offering_tracks_membership(self):
        description = utils.format_create_description(self.make_order(True))
        self.assertIn("Project team:", description)
        for user, role in (
            (self.manager, "PROJECT.MANAGER"),
            (self.member, "PROJECT.MEMBER"),
        ):
            self.assertIn(
                f"- {user.full_name} (e-mail: {user.email}, "
                f"username: {user.username}), role: {role}",
                description,
            )

    def test_team_not_included_when_offering_does_not_track_membership(self):
        description = utils.format_create_description(self.make_order(False))
        self.assertNotIn("Project team:", description)
        self.assertNotIn(self.member.username, description)

    def test_inactive_members_not_listed(self):
        self.fixture.project.remove_user(self.member)
        self.manager.is_active = False
        self.manager.save(update_fields=["is_active"])
        description = utils.format_create_description(self.make_order(True))
        self.assertNotIn("Project team:", description)


class FormatCreateDescriptionOpenStackOptionsTest(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.instance_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING
        )
        self.tenant_offering = marketplace_factories.OfferingFactory(
            type=OPENSTACK_TENANT_OFFERING
        )

    def make_resource(self, offering, backend_id, name, project=None):
        return marketplace_factories.ResourceFactory(
            offering=offering,
            project=project or self.fixture.project,
            backend_id=backend_id,
            name=name,
        )

    def make_order(self, option_type, value, label="Virtual machines"):
        offering = marketplace_factories.OfferingFactory(
            options={
                "order": ["picked"],
                "options": {"picked": {"type": option_type, "label": label}},
            }
        )
        return marketplace_factories.OrderFactory(
            project=self.fixture.project,
            offering=offering,
            attributes={"picked": value},
        )

    def test_multiple_instances_are_listed_one_per_line_with_names(self):
        self.make_resource(self.instance_offering, "vm-1", "dmz-www-01")
        self.make_resource(self.instance_offering, "vm-2", "dmz-www-02")
        order = self.make_order("select_multiple_openstack_instances", ["vm-1", "vm-2"])

        description = utils.format_create_description(order)

        self.assertIn(
            "Virtual machines:\n- vm-1 (dmz-www-01)\n- vm-2 (dmz-www-02)", description
        )

    def test_single_instance_shows_name(self):
        self.make_resource(self.instance_offering, "vm-1", "dmz-www-01")
        order = self.make_order("select_openstack_instance", "vm-1", label="VM")

        description = utils.format_create_description(order)

        self.assertIn("VM: 'vm-1 (dmz-www-01)'", description)

    def test_tenants_show_names(self):
        self.make_resource(self.tenant_offering, "tenant-1", "backup-tenant")
        self.make_resource(self.tenant_offering, "tenant-2", "web-tenant")
        single = self.make_order("select_openstack_tenant", "tenant-1", label="Tenant")
        multiple = self.make_order(
            "select_multiple_openstack_tenants",
            ["tenant-1", "tenant-2"],
            label="Tenants",
        )

        self.assertIn(
            "Tenant: 'tenant-1 (backup-tenant)'",
            utils.format_create_description(single),
        )
        self.assertIn(
            "Tenants:\n- tenant-1 (backup-tenant)\n- tenant-2 (web-tenant)",
            utils.format_create_description(multiple),
        )

    def test_unknown_id_is_shown_bare(self):
        order = self.make_order("select_multiple_openstack_instances", ["vm-gone"])

        description = utils.format_create_description(order)

        self.assertIn("Virtual machines:\n- vm-gone", description)
        self.assertNotIn("vm-gone (", description)

    def test_name_of_another_customers_resource_is_not_shown(self):
        other_project = structure_fixtures.ProjectFixture().project
        self.make_resource(
            self.instance_offering, "vm-1", "someone-elses-vm", project=other_project
        )
        order = self.make_order("select_multiple_openstack_instances", ["vm-1"])

        description = utils.format_create_description(order)

        self.assertNotIn("someone-elses-vm", description)

    def test_resource_of_another_offering_type_does_not_contribute_its_name(self):
        self.make_resource(self.tenant_offering, "vm-1", "a-tenant-not-a-vm")
        order = self.make_order("select_multiple_openstack_instances", ["vm-1"])

        description = utils.format_create_description(order)

        self.assertNotIn("a-tenant-not-a-vm", description)

    def test_legacy_value_with_name_is_shown_unchanged(self):
        legacy = "Instance UUID: vm-1. Name: dmz-www-01"
        order = self.make_order("select_multiple_openstack_instances", [legacy])

        description = utils.format_create_description(order)

        self.assertIn(f"Virtual machines:\n- {legacy}", description)

    def test_other_option_types_are_rendered_as_before(self):
        order = self.make_order("string", "nightly", label="Retention")

        description = utils.format_create_description(order)

        self.assertIn("Retention: 'nightly'", description)


class FormatCreateDescriptionStructuredOptionsTest(TestCase):
    CLUSTER = {
        "topology": "3-datacenter",
        "datacenters": [
            {
                "id": "datacenter-1",
                "node_groups": [{"type": "worker", "node_count": 1}],
            }
        ],
        "load_balancer": True,
        "administrative_access_rules": [],
    }
    CLUSTER_YAML = (
        "topology: 3-datacenter\n"
        "datacenters:\n"
        "- id: datacenter-1\n"
        "  node_groups:\n"
        "  - type: worker\n"
        "    node_count: 1\n"
        "load_balancer: true\n"
        "administrative_access_rules: []"
    )

    def make_order(self, value):
        offering = marketplace_factories.OfferingFactory(
            options={
                "order": ["cluster", "name"],
                "options": {
                    "cluster": {
                        "type": "component_multiplier_config",
                        "label": "Kubernetes cluster",
                    },
                    "name": {"type": "string", "label": "Name"},
                },
            }
        )
        return marketplace_factories.OrderFactory(
            offering=offering, attributes={"cluster": value, "name": "prod"}
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
    def test_text_backend_gets_indented_yaml(self):
        description = utils.format_create_description(self.make_order(self.CLUSTER))

        indented = "\n".join("  " + line for line in self.CLUSTER_YAML.splitlines())
        self.assertIn(f"Kubernetes cluster:\n{indented}\n", description)
        self.assertNotIn("{'topology'", description)
        self.assertIn("Name: 'prod'", description)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_html_backend_keeps_yaml_indentation_after_textile(self):
        description = utils.format_create_description(self.make_order(self.CLUSTER))

        html = text2html(description)

        self.assertIn(f"<pre>{self.CLUSTER_YAML}\n</pre>", html)
        # The option after the block is a paragraph of its own again.
        self.assertRegex(html, r"</pre>\s*<p>Name:")

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_html_backend_escapes_markup_that_closes_the_block(self):
        description = utils.format_create_description(
            self.make_order({"note": "</pre><script>alert(1)</script> & co"})
        )

        html = text2html(description)

        self.assertNotIn("<script>", html)
        self.assertEqual(html.count("</pre>"), 1)
        self.assertIn(
            "note: &lt;/pre&gt;&lt;script&gt;alert(1)&lt;/script&gt; &amp; co", html
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_html_backend_keeps_block_whole_for_multiline_string(self):
        description = utils.format_create_description(
            self.make_order({"note": "first\n\nsecond <b>x</b>", "size": 1})
        )

        html = text2html(description)

        self.assertIn(
            '<pre>note: "first\\n\\nsecond &lt;b&gt;x&lt;/b&gt;"\nsize: 1\n</pre>',
            html,
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
    def test_long_value_is_not_folded(self):
        key = "ssh-rsa " + "A" * 120 + " user@example.com"

        description = utils.format_create_description(self.make_order({"key": key}))

        self.assertIn(f"  key: {key}\n", description)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_atlassian_backend_gets_noformat_block(self):
        description = utils.format_create_description(self.make_order(self.CLUSTER))

        self.assertIn(
            f"Kubernetes cluster:\n{{noformat}}\n{self.CLUSTER_YAML}\n{{noformat}}",
            description,
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
    def test_list_value_is_rendered_as_yaml(self):
        description = utils.format_create_description(
            self.make_order(["alpha", "beta"])
        )

        self.assertIn("Kubernetes cluster:\n  - alpha\n  - beta", description)


class TicketLinkTest(TestCase):
    def setUp(self):
        self.order = marketplace_factories.OrderFactory()
        self.url = utils.get_order_url(self.order)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_html_desk_gets_a_link_it_renders(self):
        description = utils.format_create_description(self.order)

        self.assertIn(f'"Order":{self.url}', description)
        self.assertRegex(
            text2html(description), rf'<a href="{self.url}"[^>]*>Order</a>'
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_atlassian_desk_keeps_wiki_link(self):
        description = utils.format_create_description(self.order)

        self.assertIn(f"[Order|{self.url}]", description)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
    def test_text_desk_gets_the_bare_url(self):
        description = utils.format_create_description(self.order)

        self.assertIn(f"Order: {self.url}", description)
        self.assertNotIn("[Order|", description)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_quote_in_link_text_does_not_break_the_link(self):
        self.assertEqual(
            utils.format_ticket_link('Renewal for "a"', "https://x/"),
            "\"Renewal for 'a'\":https://x/",
        )

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_termination_ticket_links_to_the_request(self):
        description = utils.format_delete_description(self.order)

        self.assertIn(
            f"[Terminate resource {self.order.resource.name}"
            f"|{utils.get_request_link(self.order.resource)}]",
            description,
        )


class TicketLinkLabelTest(TestCase):
    NAME = 'x|https://evil.example/login] [y\nForged line {noformat} "q"'

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.ATLASSIAN)
    def test_name_cannot_point_a_jira_link_elsewhere(self):
        link = utils.format_ticket_link(
            f"Terminate resource {self.NAME}", "https://portal/r/"
        )

        self.assertTrue(link.endswith("|https://portal/r/]"))
        self.assertEqual(link.count("|"), 1)
        self.assertEqual(link.count("["), 1)
        self.assertEqual(link.count("]"), 1)
        self.assertNotIn("\n", link)
        self.assertNotIn("{", link)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX)
    def test_name_cannot_end_a_textile_link_early(self):
        link = utils.format_ticket_link(self.NAME, "https://portal/r/")

        self.assertEqual(link.count('"'), 2)
        self.assertIn("'q'", link)
        self.assertTrue(link.endswith('":https://portal/r/'))
        self.assertNotIn("\n", link)

    @override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
    def test_name_cannot_forge_a_line_on_a_text_desk(self):
        link = utils.format_ticket_link(self.NAME, "https://portal/r/")

        self.assertNotIn("\n", link)


@override_config(WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC)
class GroupedOptionsTicketTest(TestCase):
    def order(self, groups):
        offering = marketplace_factories.OfferingFactory(
            options={
                "order": list(groups),
                "options": {
                    key: {
                        "type": "string",
                        "label": key.title(),
                        **({"group": group} if group else {}),
                    }
                    for key, group in groups.items()
                },
            }
        )
        return marketplace_factories.OrderFactory(
            offering=offering, attributes={key: f"{key}-value" for key in groups}
        )

    def test_inputs_are_listed_by_group_under_headings(self):
        description = utils.format_create_description(
            self.order({"notes": "advanced", "name": None, "key": "credentials"})
        )

        name, key, notes = (
            description.index("Name: 'name-value'"),
            description.index("Key: 'key-value'"),
            description.index("Notes: 'notes-value'"),
        )
        self.assertLess(name, key)
        self.assertLess(key, notes)
        self.assertLess(description.index("\nMain\n"), name)
        self.assertLess(description.index("\nCredentials\n"), key)
        self.assertLess(description.index("\nAdvanced\n"), notes)

    def test_offering_without_groups_has_no_headings(self):
        description = utils.format_create_description(
            self.order({"name": None, "size": None})
        )

        self.assertNotIn("\nMain\n", description)
        self.assertIn("Name: 'name-value'\nSize: 'size-value'", description)
