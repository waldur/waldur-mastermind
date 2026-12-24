"""A body that is valid JSON but not an object is refused with 400 (#1891)."""

from datetime import timedelta

from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.tests.helpers import NonObjectBodyMixin
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import (
    ReviewerPoolInvitationStatuses,
    ReviewerSuggestionStatuses,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.test_awarded_resources import (
    AwardedResourcesBase,
)


class CallNonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.client.force_authenticate(self.fixture.staff)

    def test_nested_lists_of_a_call(self):
        for action in (
            "offerings",
            "resource_templates",
            "workflow_steps",
            "proposal_roles",
            "panels",
        ):
            self.assert_non_object_body_refused(
                factories.CallFactory.get_protected_url(self.call, action)
            )

    def test_repeated_rounds(self):
        rounds = self.call.round_set.count()

        self.assert_non_object_body_refused(
            factories.CallFactory.get_protected_url(self.call, "rounds")
            + "?repeat=true&count=2"
        )

        self.assertEqual(self.call.round_set.count(), rounds)


class ProposalNonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal

    def test_resources_and_documents(self):
        self.client.force_authenticate(self.fixture.staff)
        for action in ("resources", "detach_documents"):
            self.assert_non_object_body_refused(
                factories.ProposalFactory.get_url(self.proposal, action)
            )

    def test_contribution_of_a_proposal_the_caller_does_not_see(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        for action in ("accept_contribution", "decline_contribution"):
            url = factories.ProposalFactory.get_url(self.proposal, action)
            self.assert_non_object_body_refused(url)

            response = self.send_json(url, {})
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class WorkflowNonObjectBodyTest(NonObjectBodyMixin, AwardedResourcesBase):
    def test_complete_workflow_step(self):
        self.client.force_authenticate(self.call_manager)

        self.assert_non_object_body_refused(
            factories.ProposalFactory.get_url(self.proposal, "complete_workflow_step")
        )

        self.admin_instance.refresh_from_db()
        self.assertEqual(
            self.admin_instance.status, WorkflowStepInstanceStatuses.ACTIVE
        )

    def test_awarded_resources(self):
        self._start_allocation()
        self.client.force_authenticate(self.call_manager)

        self.assert_non_object_body_refused(self._list_url())


class ReviewerNonObjectBodyTest(NonObjectBodyMixin, test.APITestCase):
    def setUp(self):
        self.profile = factories.ReviewerProfileFactory(is_published=True)

    def test_import_publications(self):
        self.client.force_authenticate(self.profile.user)

        self.assert_non_object_body_refused(
            factories.ReviewerProfileFactory.get_url(
                self.profile, "import-publications"
            )
        )

    def test_reject_suggestion(self):
        suggestion = models.ReviewerSuggestion.objects.create(
            call=factories.CallFactory(), reviewer=self.profile, affinity_score=0.8
        )
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        self.assert_non_object_body_refused(
            f"/api/reviewer-suggestions/{suggestion.uuid.hex}/reject/"
        )

        suggestion.refresh_from_db()
        self.assertEqual(suggestion.status, ReviewerSuggestionStatuses.PENDING)

    def test_accept_invitation(self):
        entry = factories.CallReviewerPoolFactory(
            reviewer=self.profile,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
            invitation_expires_at=timezone.now() + timedelta(days=1),
        )
        self.client.force_authenticate(self.profile.user)

        self.assert_non_object_body_refused(
            f"/api/reviewer-invitations/{entry.invitation_token}/accept/"
        )

        entry.refresh_from_db()
        self.assertEqual(
            entry.invitation_status, ReviewerPoolInvitationStatuses.PENDING
        )
