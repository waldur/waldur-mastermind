"""Helpdesk mails are recorded against the staff accounts they go to, with
the issue concerned; provider helpdesk addresses stay addresses
(waldur/waldur-mastermind#1654)."""

from django.core import mail
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.support import tasks
from waldur_mastermind.support.tests import factories

BASIC = override_config(
    WALDUR_SUPPORT_ENABLED=True,
    WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE="basic",
    WALDUR_SUPPORT_AUTO_ASSIGN=False,
)


@BASIC
class HelpdeskMailRecipientTest(test.APITestCase):
    def setUp(self):
        self.issue = factories.IssueFactory()
        self.staff = structure_factories.UserFactory(
            is_staff=True, email="staff@example.com"
        )
        self.support = structure_factories.UserFactory(
            is_support=True, email="support@example.com"
        )
        # Every helpdesk account is mailed, as before, also one whose address
        # differs from another's only in case.
        twin = structure_factories.UserFactory(
            is_support=True, email="STAFF@example.com"
        )
        self.expected = {
            (self.staff, "staff@example.com"),
            (self.support, "support@example.com"),
            (twin, "STAFF@example.com"),
        }

    def assert_recorded(self, key):
        self.assertEqual(
            mailed_addresses(mail.outbox),
            ["STAFF@example.com", "staff@example.com", "support@example.com"],
        )
        self.assertEqual(recorded_recipients(key), self.expected)
        self.assertEqual(recorded_scopes(key), {self.issue})

    def test_a_new_issue_is_recorded_for_each_helpdesk_account(self):
        key = "support.notification_issue_created"
        enable_notifications(key)

        tasks.notify_staff_new_issue(self.issue.id)

        self.assert_recorded(key)

    def test_an_escalation_is_recorded_for_each_helpdesk_account(self):
        key = "support.notification_issue_escalated"
        enable_notifications(key)

        tasks.notify_ticket_escalated(self.issue.id, "Too slow")

        self.assert_recorded(key)

    def test_a_callers_comment_is_recorded_for_each_helpdesk_account(self):
        key = "support.notification_comment_added_staff"
        enable_notifications(key)
        comment = factories.CommentFactory(
            issue=self.issue,
            author=factories.SupportUserFactory(user=self.issue.caller),
        )

        tasks.notify_helpdesk_new_comment(comment)

        self.assert_recorded(key)

    def test_a_reachable_assignee_alone_is_recorded(self):
        key = "support.notification_comment_added_staff"
        enable_notifications(key)
        self.issue.assignee = factories.SupportUserFactory(user=self.support)
        self.issue.save()
        comment = factories.CommentFactory(
            issue=self.issue,
            author=factories.SupportUserFactory(user=self.issue.caller),
        )

        tasks.notify_helpdesk_new_comment(comment)

        self.assertEqual(mailed_addresses(mail.outbox), ["support@example.com"])
        self.assertEqual(
            recorded_recipients(key), {(self.support, "support@example.com")}
        )


class ProviderHelpdeskMailRecipientTest(test.APITestCase):
    def test_the_provider_helpdesk_addresses_stay_addresses(self):
        key = "support.provider_new_ticket"
        enable_notifications(key)
        # An account on the same address does not make it the account's mail:
        # it is the provider's configured mailbox.
        structure_factories.UserFactory(email="desk@provider.example.com")
        helpdesk = factories.ProviderHelpdeskFactory(
            notification_email="desk@provider.example.com", notify_on_new_ticket=True
        )
        helpdesk.service_provider.lead_email = ""
        helpdesk.service_provider.save()
        issue = factories.IssueFactory(provider_helpdesk=helpdesk)

        tasks.notify_provider_new_ticket(issue.id)

        self.assertEqual(mailed_addresses(mail.outbox), ["desk@provider.example.com"])
        self.assertEqual(
            recorded_recipients(key), {(None, "desk@provider.example.com")}
        )


class IssueScopeVisibilityTest(test.APITestCase):
    """An issue is linked on my-notifications only for whoever may see it."""

    def test_project_members_see_the_issue_and_others_do_not(self):
        fixture = structure_fixtures.ProjectFixture()
        issue = factories.IssueFactory(
            project=fixture.project, customer=fixture.customer
        )
        enable_notifications("support.notification_issue_created")
        member, outsider = fixture.admin, structure_factories.UserFactory()

        core_utils.broadcast_mail(
            "support",
            "notification_issue_created",
            {},
            [member, outsider],
            rendered=("Subject", "Text", "<p>Html</p>"),
            scope=issue,
        )

        self.client.force_authenticate(member)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertEqual(row["scope_type"], "support.issue")
        self.assertEqual(row["scope_uuid"], issue.uuid.hex)

        self.client.force_authenticate(outsider)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertIsNone(row["scope_type"])
        self.assertIsNone(row["scope_uuid"])
