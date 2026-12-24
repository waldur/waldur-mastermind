"""Proposal mails are recorded against the accounts they go to, with the
proposal, review or offering concerned; reviewers invited by address alone
stay addresses (waldur/waldur-mastermind#1654)."""

from datetime import timedelta

from django.core import mail
from django.utils import timezone
from rest_framework import test

from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    present,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.permissions.fixtures import CallRole, OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models, tasks
from waldur_mastermind.proposal.enums import (
    AssignmentBatchStatuses,
    ReviewerPoolInvitationStatuses,
)
from waldur_mastermind.proposal.tests import factories, fixtures


class CallManagerMailRecipientTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.manager = self.fixture.call_manager
        self.proposal = self.fixture.proposal

    def test_withdrawal_is_recorded_for_the_managers_with_the_proposal(self):
        key = "proposal.proposal_withdrawn"
        enable_notifications(key)

        tasks.notify_call_managers_about_withdrawn_proposal(
            self.proposal.uuid.hex, self.proposal.created_by.uuid.hex
        )

        self.assertEqual(mailed_addresses(mail.outbox), [self.manager.email])
        self.assertEqual(recorded_recipients(key), {(self.manager, self.manager.email)})
        self.assertEqual(recorded_scopes(key), {self.proposal})

    def test_a_failed_award_is_told_once_per_address(self):
        key = "proposal.award_provision_failed"
        enable_notifications(key)
        twin = structure_factories.UserFactory(email=self.manager.email)
        self.fixture.call.add_user(twin, CallRole.MANAGER)
        requested_offering = self.fixture.requested_offering_accepted
        item = models.AwardedResource.objects.create(
            proposal=self.proposal,
            requested_offering=requested_offering,
            plan=requested_offering.plan,
            limits={},
            provision_error="Quota exceeded",
        )

        tasks.notify_award_provision_failed(item.uuid.hex)

        self.assertEqual(mailed_addresses(mail.outbox), [self.manager.email])
        self.assertEqual(recorded_recipients(key), {(self.manager, self.manager.email)})
        self.assertEqual(recorded_scopes(key), {self.proposal})


class OfferingManagerMailRecipientTest(test.APITestCase):
    def test_changed_terms_are_recorded_for_the_managers_with_the_offering(self):
        key = "proposal.call_offering_terms_changed"
        enable_notifications(key)
        fixture = fixtures.ProposalFixture()
        requested_offering = fixture.requested_offering_accepted
        offering = requested_offering.offering
        manager = structure_factories.UserFactory()
        offering.add_user(manager, OfferingRole.MANAGER)
        silent = structure_factories.UserFactory(notifications_enabled=False)
        offering.add_user(silent, OfferingRole.MANAGER)

        tasks.notify_call_offering_terms_changed(requested_offering.uuid.hex)

        self.assertEqual(mailed_addresses(mail.outbox), [manager.email])
        self.assertEqual(recorded_recipients(key), {(manager, manager.email)})
        self.assertEqual(recorded_scopes(key), {offering})


class ReviewerInvitationRecipientTest(test.APITestCase):
    key = "proposal.reviewer_invitation"

    def setUp(self):
        enable_notifications(self.key)

    def test_a_reviewer_with_an_account_is_recorded_without_the_pool_entry(self):
        reviewer = factories.ReviewerProfileFactory()
        pool_member = factories.CallReviewerPoolFactory(
            reviewer=reviewer, invited_email=""
        )

        tasks.send_reviewer_invitation_email(pool_member.uuid.hex)

        user = reviewer.user
        self.assertEqual(mailed_addresses(mail.outbox), [user.email])
        self.assertEqual(recorded_recipients(self.key), {(user, user.email)})
        self.assertEqual(recorded_scopes(self.key), {None})

    def test_an_address_without_an_account_stays_an_address(self):
        pool_member = factories.CallReviewerPoolFactory(
            reviewer=None, invited_email="newcomer@example.com"
        )

        tasks.send_reviewer_invitation_email(pool_member.uuid.hex)

        self.assertEqual(mailed_addresses(mail.outbox), ["newcomer@example.com"])
        self.assertEqual(
            recorded_recipients(self.key), {(None, "newcomer@example.com")}
        )
        self.assertEqual(recorded_scopes(self.key), {None})


class AssignmentBatchRecipientTest(test.APITestCase):
    key = "proposal.reviewer_assignment_invitation"

    def setUp(self):
        enable_notifications(self.key)
        self.call = factories.CallFactory()

    def send(self, pool_entry):
        batch = factories.AssignmentBatchFactory(
            call=self.call,
            reviewer_pool_entry=pool_entry,
            status=AssignmentBatchStatuses.SENT,
            expires_at=timezone.now() + timedelta(days=5),
        )
        tasks.send_assignment_batch_invitation(batch.uuid.hex)

    def test_a_registered_reviewer_is_recorded(self):
        pool_entry = factories.CallReviewerPoolFactory(call=self.call)

        self.send(pool_entry)

        user = present(pool_entry.reviewer).user
        self.assertEqual(mailed_addresses(mail.outbox), [user.email])
        self.assertEqual(recorded_recipients(self.key), {(user, user.email)})
        self.assertEqual(recorded_scopes(self.key), {None})

    def test_a_reviewer_invited_by_address_stays_an_address(self):
        pool_entry = factories.CallReviewerPoolFactory(
            call=self.call, reviewer=None, invited_email="guest@example.com"
        )

        self.send(pool_entry)

        self.assertEqual(mailed_addresses(mail.outbox), ["guest@example.com"])
        self.assertEqual(recorded_recipients(self.key), {(None, "guest@example.com")})


class PoolInvitationExpiredRecipientTest(test.APITestCase):
    key = "proposal.reviewer_pool_invitation_expired"

    def setUp(self):
        enable_notifications(self.key)

    def expire(self, invited_by):
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=None,
            invited_email="late@example.com",
            invited_by=invited_by,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
            invitation_expires_at=timezone.now() - timedelta(days=1),
        )
        tasks.mark_expired_reviewer_pool_invitations()

    def test_the_inviter_is_recorded_without_the_invitation(self):
        self.call = factories.CallFactory()
        inviter = structure_factories.UserFactory()

        self.expire(inviter)

        self.assertEqual(mailed_addresses(mail.outbox), [inviter.email])
        self.assertEqual(recorded_recipients(self.key), {(inviter, inviter.email)})
        self.assertEqual(recorded_scopes(self.key), {None})

    def test_without_an_inviter_each_manager_address_is_told_once(self):
        fixture = fixtures.ProposalFixture()
        self.call = fixture.call
        manager = fixture.call_manager
        twin = structure_factories.UserFactory(email=manager.email)
        self.call.add_user(twin, CallRole.MANAGER)

        self.expire(None)

        self.assertEqual(mailed_addresses(mail.outbox), [manager.email])
        self.assertEqual(recorded_recipients(self.key), {(manager, manager.email)})
