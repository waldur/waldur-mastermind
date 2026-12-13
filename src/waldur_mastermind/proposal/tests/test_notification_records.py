"""Proposal mails are recorded per user, about the proposal
(waldur/waldur-mastermind#1645)."""

from django.core import mail
from rest_framework import test

from waldur_core.core.models import Notification
from waldur_core.logging.models import NotificationDelivery
from waldur_core.structure.notifications import NOTIFICATIONS
from waldur_mastermind.proposal import notification_overrides, tasks
from waldur_mastermind.proposal.enums import ProposalStates
from waldur_mastermind.proposal.tests import fixtures


class ProposalStateChangedRecordTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        Notification.objects.update_or_create(
            key="proposal.proposal_state_changed", defaults={"enabled": True}
        )

    def test_the_applicant_is_recorded_as_a_user_with_the_proposal(self):
        tasks.notify_user_about_proposal_state_update(
            self.proposal.uuid, ProposalStates.IN_REVIEW, ProposalStates.ACCEPTED
        )

        self.assertEqual(mail.outbox[0].to, [self.proposal.created_by.email])
        row = NotificationDelivery.objects.get()
        self.assertEqual(row.user, self.proposal.created_by)
        self.assertEqual(row.notification_key, "proposal.proposal_state_changed")
        self.assertEqual(row.scope, self.proposal)
        self.assertEqual(row.status, NotificationDelivery.Status.SENT)

    def test_the_proposal_is_linked_only_while_the_applicant_may_see_it(self):
        tasks.notify_user_about_proposal_state_update(
            self.proposal.uuid, ProposalStates.IN_REVIEW, ProposalStates.ACCEPTED
        )
        self.client.force_authenticate(self.proposal.created_by)

        # Access goes through the proposal's team, not created_by.
        [row] = self.client.get("/api/my-notifications/").data
        self.assertIsNone(row["scope_uuid"])

        fixtures.author_as_manager(self.proposal)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertEqual(row["scope_type"], "proposal.proposal")
        self.assertEqual(row["scope_uuid"], self.proposal.uuid.hex)


class OverridableMailSecretsTest(test.APISimpleTestCase):
    def test_no_mail_a_call_may_reword_carries_a_secret(self):
        # A call's wording may transform a value with filters (slice, upper),
        # which the record's removal of verbatim secrets would not catch.
        for mail_type in notification_overrides.MAIL_TYPES:
            entry = NOTIFICATIONS.get(f"proposal.{mail_type.mail_type}")
            with self.subTest(mail_type=mail_type.key):
                self.assertFalse(entry and entry["secret_fields"])


class ReviewerMailScopeTest(test.APITestCase):
    def test_a_review_assignment_links_the_reviewers_own_review(self):
        fixture = fixtures.ProposalFixture()
        review = fixture.review
        Notification.objects.update_or_create(
            key="proposal.review_assigned", defaults={"enabled": True}
        )
        for built in tasks.review_assigned_mails(review):
            tasks.deliver(built)

        self.client.force_authenticate(review.reviewer)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertEqual(row["scope_type"], "proposal.review")
        self.assertEqual(row["scope_uuid"], review.uuid.hex)
