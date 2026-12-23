from unittest import mock

from django.test import SimpleTestCase, TestCase
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.utils import text2html
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.support import backend, models, tasks
from waldur_mastermind.support.backend import SupportBackendType, SupportedFormat
from waldur_mastermind.support.enums import ProviderHelpdeskBackendTypes
from waldur_mastermind.support.serializers import render_issue_template
from waldur_mastermind.support.tests import factories, fixtures
from waldur_mastermind.support.utils import convert_message_format

SMAX_OPERATOR = override_config(
    WALDUR_SUPPORT_ENABLED=True,
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.SMAX,
    WALDUR_SUPPORT_AUTO_ASSIGN=False,
)
BASIC_OPERATOR = override_config(
    WALDUR_SUPPORT_ENABLED=True,
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE=SupportBackendType.BASIC,
    WALDUR_SUPPORT_AUTO_ASSIGN=False,
)


class Text2HtmlTest(SimpleTestCase):
    def test_keeps_the_markup_textile_writes(self):
        html = text2html('h3. Title\n\n*bold* "link":https://example.com\n\n* one')

        self.assertIn("<h3>Title</h3>", html)
        self.assertIn("<strong>bold</strong>", html)
        self.assertIn('href="https://example.com"', html)
        self.assertIn("<li>one</li>", html)

    def test_drops_raw_html_from_the_text(self):
        html = text2html(
            "Name: <script>alert(1)</script>"
            ' <img src=x onerror=alert(2)> <b onclick="alert(3)">b</b>'
        )

        self.assertNotIn("script", html)
        self.assertNotIn("alert", html)
        self.assertNotIn("<img", html)
        self.assertIn("<b>b</b>", html)

    def test_keeps_preformatted_block(self):
        html = text2html("L:\n\nnotextile. <pre>\nk: v\n  - a &lt;x&gt;\n</pre>")

        self.assertIn("<pre>k: v\n  - a &lt;x&gt;\n</pre>", html)

    def test_keeps_characters_as_written(self):
        html = text2html("Customer slug: acme--2\nProject: ACME - K8s 'x' \"y\" (c)")

        self.assertIn("Customer slug: acme--2", html)
        self.assertIn("Project: ACME - K8s 'x' \"y\" (c)", html)
        self.assertNotIn("caps", html)

    def test_still_escapes_stray_markup_characters(self):
        html = text2html("a < b & c > d")

        self.assertIn("a &lt; b &amp; c &gt; d", html)


class ConvertMessageFormatTest(SimpleTestCase):
    def test_jira_link_becomes_a_link_on_an_html_desk(self):
        html = convert_message_format(
            "[Order|https://portal/order/1/].", "text", SupportedFormat.HTML
        )

        self.assertRegex(html, r'<a href="https://portal/order/1/"[^>]*>Order</a>\.')

    def test_jira_block_stays_preformatted_and_escaped_on_an_html_desk(self):
        html = convert_message_format(
            "Cluster:\n{noformat}\na:\n  - b <x> [l|https://e/]\n{noformat}\nAfter",
            "text",
            SupportedFormat.HTML,
        )

        self.assertIn("<pre>a:\n  - b &lt;x&gt; [l|https://e/]\n</pre>", html)
        self.assertNotIn("{noformat}", html)
        self.assertIn("After", html)

    def test_same_format_is_unchanged(self):
        self.assertEqual(
            convert_message_format("<p>x</p>", SupportedFormat.HTML, "html"),
            "<p>x</p>",
        )

    def test_text_becomes_html(self):
        self.assertEqual(
            convert_message_format(
                "a\nb", SupportedFormat.TEXT, SupportedFormat.HTML
            ).strip(),
            "<p>a<br>\nb</p>",
        )

    def test_html_becomes_text_with_its_lines(self):
        text = convert_message_format(
            "<p>Name: x<br>\nkey_name: y</p>\n<pre>a:\n  - b\n</pre>",
            SupportedFormat.HTML,
            SupportedFormat.TEXT,
        )

        self.assertNotIn("<", text)
        self.assertIn("key_name: y", text)
        self.assertIn("a:\n  - b", text)


class MessageFormatForIssueTest(TestCase):
    @SMAX_OPERATOR
    def test_operator_ticket_takes_operator_format(self):
        issue = factories.IssueFactory()

        self.assertEqual(backend.message_format_for_issue(issue), SupportedFormat.HTML)

    @SMAX_OPERATOR
    def test_routed_ticket_takes_provider_format(self):
        helpdesk = factories.ProviderHelpdeskFactory()
        issue = factories.IssueFactory(
            parent_issue=factories.IssueFactory(), provider_helpdesk=helpdesk
        )

        self.assertEqual(backend.message_format_for_issue(issue), SupportedFormat.TEXT)


@mock.patch("waldur_mastermind.support.backend.get_backend_for_provider")
class RoutedDescriptionFormatTest(TestCase):
    def setUp(self):
        self.resource = marketplace_factories.ResourceFactory()

    def route(self, issue, helpdesk_type):
        helpdesk = factories.ProviderHelpdeskFactory(backend_type=helpdesk_type)
        return tasks.create_provider_child_issue(issue, helpdesk, self.resource)

    @SMAX_OPERATOR
    def test_html_description_reaches_text_desk_as_text(self, _):
        issue = factories.IssueFactory(
            description="<p>Name: prod<br>\nnode_count: 1</p>"
        )

        child = self.route(issue, ProviderHelpdeskBackendTypes.BASIC)

        self.assertNotIn("<p>", child.description)
        self.assertIn(f"Routed from operator ticket {issue.key}", child.description)
        self.assertIn("Name: prod", child.description)
        self.assertIn("node_count: 1", child.description)

    @BASIC_OPERATOR
    def test_text_description_reaches_html_desk_as_html(self, _):
        issue = factories.IssueFactory(description="Name: prod\n<script>x</script>")

        child = self.route(issue, SupportBackendType.SMAX)

        self.assertIn("<p>Routed from operator ticket", child.description)
        self.assertIn("Name: prod", child.description)
        self.assertNotIn("<script>", child.description)

    @BASIC_OPERATOR
    def test_same_format_keeps_description(self, _):
        issue = factories.IssueFactory(description="Name: prod")

        child = self.route(issue, ProviderHelpdeskBackendTypes.BASIC)

        self.assertTrue(child.description.endswith("\n\nName: prod"))


class ForwardedCommentFormatTest(TestCase):
    def setUp(self):
        self.parent_issue = factories.IssueFactory()
        self.child_issue = factories.IssueFactory(
            parent_issue=self.parent_issue,
            provider_helpdesk=factories.ProviderHelpdeskFactory(),
        )
        self.author = factories.SupportUserFactory()

    @SMAX_OPERATOR
    def test_html_comment_reaches_text_desk_as_text(self):
        comment = factories.CommentFactory(
            issue=self.parent_issue,
            author=self.author,
            description="<p>Please check<br>\nnode_count</p>",
        )

        tasks.forward_comment_to_child(comment.id)

        forwarded = models.Comment.objects.get(issue=self.child_issue)
        self.assertEqual(forwarded.description, "Please check\nnode_count")

    @SMAX_OPERATOR
    def test_text_comment_reaches_html_desk_as_html(self):
        comment = factories.CommentFactory(
            issue=self.child_issue, author=self.author, description="Done\n<b>x</b>"
        )

        tasks.propagate_comment_to_parent(comment.id)

        propagated = models.Comment.objects.get(
            issue=self.parent_issue, is_forwarded=True
        )
        self.assertIn("<p>Done<br>", propagated.description)


@SMAX_OPERATOR
class CommentOnRoutedTicketTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.SupportFixture()
        self.issue = factories.IssueFactory(
            caller=self.fixture.staff,
            parent_issue=factories.IssueFactory(),
            provider_helpdesk=factories.ProviderHelpdeskFactory(),
        )

    def test_comment_is_formatted_for_the_provider_desk(self):
        self.client.force_authenticate(self.fixture.staff)

        response = self.client.post(
            factories.IssueFactory.get_url(self.issue, action="comment"),
            {"description": "First line\nSecond line"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        comment = models.Comment.objects.get(issue=self.issue)
        self.assertEqual(comment.description, "First line\nSecond line")


class IssueDescriptionFooterTest(TestCase):
    def render(self, resource):
        project = resource.project
        return render_issue_template(
            "ATLASSIAN_DESCRIPTION_TEMPLATE",
            "description",
            {
                "description": "Body",
                "customer": project.customer,
                "project": project,
                "resource": resource,
            },
        )

    @override_config(SITE_NAME="Example portal")
    def test_names_the_site(self):
        order = marketplace_factories.OrderFactory()

        self.assertIn("- Site name: Example portal\n", self.render(order))

    def test_order_ticket_names_the_order_and_its_resource_apart(self):
        order = marketplace_factories.OrderFactory()
        order.resource.backend_id = "cluster-1"
        order.resource.save(update_fields=["backend_id"])

        footer = self.render(order)

        self.assertIn(f"- Order: {order.uuid.hex} (Create)\n", footer)
        self.assertIn(
            f"- Resource: {order.resource.name} (UUID: {order.resource.uuid.hex})\n",
            footer,
        )
        self.assertIn("- Backend ID: cluster-1\n", footer)
        self.assertNotIn("Affected resource", footer)

    def test_footer_is_one_paragraph_after_textile(self):
        order = marketplace_factories.OrderFactory()

        html = text2html(self.render(order))

        footer = html[html.index("Additional Info:") :]
        self.assertEqual(footer.count("<p>"), 0)
        self.assertEqual(footer.count("</p>"), 1)
        self.assertTrue(footer.rstrip().endswith("</p>"))
        for line in ("- Organization:", "- Project:", "- Order:", "- Resource:"):
            self.assertIn(line, footer)
