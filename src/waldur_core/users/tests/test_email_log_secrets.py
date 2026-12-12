"""The email log keeps no secret a mail carried: passwords, invitation and
verification links, tokens (waldur/waldur-mastermind#1647). The mail itself
goes out unchanged."""

import importlib
import re
import time
import uuid
from unittest import mock

from django.core import mail
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import ChangeEmailRequest
from waldur_core.logging.models import EmailLog
from waldur_core.structure import tasks as structure_tasks
from waldur_core.structure.notifications import NOTIFICATIONS
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users import tasks
from waldur_core.users.tests import factories

# Fields named like a secret that hold no secret: mostly a plain page link,
# which only works for someone signed in with the right to see the page. Keyed by the context
# model, so a subclass inherits its parent's entry by name only where listed.
PLAIN_LINKS = {
    ("AssignmentExpiryReminderContext", "link"),  # the assignments page
    ("CallInvitationCreatedContext", "scope_link"),
    ("FeedbackReportClosedContext", "link"),  # the author's feedback list
    ("InvitationCreatedContext", "scope_link"),  # the project or organization
    ("InvoiceEmailsChangedContext", "link"),  # the organization's settings
    ("InvoiceNotificationContext", "link"),  # the invoice page
    ("JustificationReviewNotificationContext", "link_to_homeport_dashboard"),
    ("MatrixChatDigestContext", "settings_link"),  # chat notification settings
    ("NotifyConsumerAboutPendingOrderContext", "order_link"),
    ("OrderRejectedContext", "link"),
    ("PermissionRequestSubmittedContext", "requests_link"),
    ("ProjectDetailsUpdateContext", "new_oecd_fos_2007_code"),  # a science field
    ("ProjectDetailsUpdateContext", "old_oecd_fos_2007_code"),
    ("ProposalInvitationCreatedContext", "scope_link"),
    ("ReviewAssignedContext", "link_to_reviews_list"),  # reviews/
    ("ReviewRejectedContext", "create_review_link"),
    ("ReviewerAssignmentInvitationContext", "link"),  # the assignments page
    ("ToSConsentRequiredContext", "terms_of_service_link"),  # public terms
    ("ToSReconsentRequiredContext", "terms_of_service_link"),
}

SECRET_NAME = re.compile(r"token|password|link|code|secret|key", re.IGNORECASE)

HOMEPORT = "https://portal.example.com/"


class RegistryTest(test.APITestCase):
    def test_every_secret_looking_field_is_classified(self):
        # A new context field named like a secret must be marked SECRET or
        # listed above as a plain link: the choice cannot be skipped.
        unclassified = []
        for app, entries in NOTIFICATIONS.items():
            for entry in entries:
                schema = entry["context_schema"]
                for name in schema.get("properties", {}):
                    if not SECRET_NAME.search(name):
                        continue
                    if name in entry["secret_fields"]:
                        continue
                    if (schema["title"], name) not in PLAIN_LINKS:
                        unclassified.append(f"{app}.{entry['path']}: {name}")
        self.assertEqual(unclassified, [])

    def test_known_secret_carriers_are_sensitive(self):
        sensitive = {
            f"{app}.{entry['path']}"
            for app, entries in NOTIFICATIONS.items()
            for entry in entries
            if entry["sensitive"]
        }
        self.assertLessEqual(
            {
                "users.invitation_created",
                "users.call_invitation_created",
                "users.proposal_invitation_created",
                "users.invitation_approved",
                "users.invitation_requested",
                "structure.change_email_request",
                "proposal.reviewer_invitation",
                "support.notification_issue_feedback",
                "matrix_chat.chat_digest",
            },
            sensitive,
        )

    def test_plain_links_are_not_secret(self):
        # The page links stay readable in the log: support needs them.
        self.assertFalse(
            any(
                entry["sensitive"]
                for entry in NOTIFICATIONS["proposal"]
                if entry["path"]
                in ("review_assigned", "reviewer_assignment_invitation")
            )
        )


class RedactTest(test.APITestCase):
    def test_collects_secret_values_of_the_marked_fields_only(self):
        secrets = core_utils.notification_secrets(
            "users",
            "invitation_approved",
            {
                "password": "Xk7pQ2mN9vLw",
                "link": f"{HOMEPORT}invitation/abc123def456/",
                "username": "newcomer-account",
            },
        )
        self.assertEqual(
            set(secrets), {"Xk7pQ2mN9vLw", f"{HOMEPORT}invitation/abc123def456/"}
        )

    def test_links_in_a_list_of_dicts_but_not_their_labels(self):
        links = [
            {"label": "Excellent work", "link": f"{HOMEPORT}support/feedback/?t=1{i}"}
            for i in range(2)
        ]
        secrets = core_utils.notification_secrets(
            "support", "notification_issue_feedback", {"feedback_links": links}
        )
        self.assertEqual(set(secrets), {link["link"] for link in links})

    def test_an_objects_uuid_in_both_spellings(self):
        # A template may print the invitation's uuid rather than the link.
        invitation = factories.ProjectInvitationFactory()
        secrets = core_utils.notification_secrets(
            "users", "invitation_created", {"invitation": invitation}
        )
        hyphenated = str(uuid.UUID(invitation.uuid.hex))
        self.assertEqual(set(secrets), {invitation.uuid.hex, hyphenated})
        self.assertEqual(
            core_utils.redact(f"Code {hyphenated} / {invitation.uuid.hex}", secrets),
            "Code [removed] / [removed]",
        )

    def test_short_values_are_left_alone(self):
        self.assertEqual(
            core_utils.notification_secrets(
                "users", "invitation_approved", {"password": "abc"}
            ),
            [],
        )

    def test_unknown_notification_has_no_secrets(self):
        self.assertEqual(
            core_utils.notification_secrets("users", "no_such", {"link": "x" * 20}),
            [],
        )

    def test_longest_secret_first(self):
        token = "tok-0123456789"
        link = f"{HOMEPORT}invitation/{token}/"
        self.assertEqual(
            core_utils.redact(f"Open {link} or use {token}.", [token, link]),
            "Open [removed] or use [removed].",
        )


@override_config(HOMEPORT_URL=HOMEPORT)
class SentMailTest(test.APITestCase):
    """The mail carries the secret, the log does not."""

    def assert_kept_out_of_the_log(self, *secrets):
        self.assertEqual(len(mail.outbox), 1)
        log = EmailLog.objects.get()
        for secret in secrets:
            self.assertIn(secret, mail.outbox[0].body)
            self.assertNotIn(secret, log.body)
            self.assertNotIn(secret, log.subject)
        self.assertIn(core_utils.REDACTED, log.body)

    def test_invitation_created(self):
        structure_factories.NotificationFactory(key="users.invitation_created")
        invitation = factories.ProjectInvitationFactory(
            created_by=structure_factories.UserFactory()
        )
        tasks.send_invitation_created(invitation.uuid.hex, "Inviter")
        self.assert_kept_out_of_the_log(f"invitation/{invitation.uuid.hex}/")

    def test_invitation_approved(self):
        structure_factories.NotificationFactory(key="users.invitation_approved")
        invitation = factories.ProjectInvitationFactory(
            created_by=structure_factories.UserFactory()
        )
        with (
            mock.patch.object(
                tasks.utils, "get_or_create_profile", return_value=(None, True)
            ),
            mock.patch.object(tasks, "pwgen", return_value="Zq8Rw3Tn6YbP"),
        ):
            tasks.get_or_create_user(invitation.uuid.hex, "Inviter")
        self.assert_kept_out_of_the_log(
            "Zq8Rw3Tn6YbP", f"invitation/{invitation.uuid.hex}/"
        )

    def test_invitation_requested(self):
        structure_factories.NotificationFactory(key="users.invitation_requested")
        structure_factories.UserFactory(is_staff=True)
        invitation = factories.ProjectInvitationFactory(
            created_by=structure_factories.UserFactory()
        )
        tasks.send_invitation_requested(invitation.uuid.hex, "Inviter")
        self.assert_kept_out_of_the_log("invitation_approve/", "invitation_reject/")

    def test_change_email_request(self):
        structure_factories.NotificationFactory(key="structure.change_email_request")
        request = ChangeEmailRequest.objects.create(
            user=structure_factories.UserFactory(), email="new-address@example.com"
        )
        structure_tasks.send_change_email_notification(
            core_utils.serialize_instance(request)
        )
        self.assert_kept_out_of_the_log(f"user_email_change/{request.uuid.hex}/")

    def test_a_callers_own_wording_is_redacted_too(self):
        structure_factories.NotificationFactory(key="users.invitation_approved")
        link = f"{HOMEPORT}invitation/0f0f0f0f0f/"
        core_utils.broadcast_mail(
            "users",
            "invitation_approved",
            {"password": "Hn4Kd8Ws2Lq", "link": link},
            ["someone@example.com"],
            rendered=("Welcome", f"Sign in at {link} with Hn4Kd8Ws2Lq", None),
        )
        self.assert_kept_out_of_the_log("Hn4Kd8Ws2Lq", link)

    def test_a_mail_without_secrets_is_logged_whole(self):
        structure_factories.NotificationFactory(key="users.invitation_expired")
        core_utils.broadcast_mail(
            "users",
            "invitation_expired",
            {},
            ["someone@example.com"],
            rendered=("Expired", f"See {HOMEPORT}projects/ for details", None),
        )
        self.assertEqual(EmailLog.objects.get().body, mail.outbox[0].body)


class MigrationPatternTest(test.APISimpleTestCase):
    """Each pattern the data migration removes from rows logged before."""

    migration = importlib.import_module(
        "waldur_core.logging.migrations.0034_redact_email_log_secrets"
    )

    def assert_redacted(self, secret, text_template="Open {} to continue."):
        body = self.migration.redact(text_template.format(secret))
        self.assertNotIn(secret, body)
        self.assertIn("[removed]", body)

    def test_invitation_link(self):
        self.assert_redacted(f"{HOMEPORT}invitation/6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d/")

    def test_invitation_approve_and_reject_links(self):
        token = "1f2e3d.6a7b8c:1t2Abc:QwErTy-123_abc"
        self.assert_redacted(f"{HOMEPORT}invitation_approve/{token}/")
        self.assert_redacted(f"{HOMEPORT}invitation_reject/{token}/")

    def test_email_change_link(self):
        self.assert_redacted(f"{HOMEPORT}user_email_change/0123456789abcdef/")

    def test_reviewer_invitation_link(self):
        self.assert_redacted(f"{HOMEPORT}reviewer-invitation/AbC-123_xyz/")

    def test_chat_unsubscribe_link(self):
        self.assert_redacted(f"{HOMEPORT}chat-email/unsubscribe/AbC123:XyZ/")

    def test_feedback_link(self):
        self.assert_redacted(
            f"{HOMEPORT}support/feedback/?token=abc:def:ghi&evaluation=3"
        )

    def test_password_line(self):
        body = self.migration.redact(
            "Username is newcomer\n\nYour password is Xk7pQ2mN9"
        )
        self.assertEqual(body, "Username is newcomer\n\nYour password is [removed]")

    def test_links_of_a_homeport_url_without_trailing_slash(self):
        # Before links were joined with a slash, such a URL ran into the path.
        self.assert_redacted("https://portal.example.cominvitation/6a7b8c9d0e1f/")
        self.assert_redacted("https://portal.example.cominvitation_approve/a.b:c:d/")

    def test_a_long_run_without_spaces_is_scanned_once(self):
        body = "https://x" * 20000 + f" {HOMEPORT}invitation/6a7b8c9d0e1f/"
        started = time.monotonic()
        result = self.migration.redact(body)
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(result.endswith(" [removed]"))

    def test_page_links_are_kept(self):
        text = f"See {HOMEPORT}projects/abc/ and {HOMEPORT}reviews/."
        self.assertEqual(self.migration.redact(text), text)
