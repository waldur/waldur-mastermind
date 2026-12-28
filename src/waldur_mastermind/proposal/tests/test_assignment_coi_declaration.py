"""A reviewer declares having no conflict of interest on accepting an
assignment, before the full proposal opens to them, or reports one
(waldur/waldur-mastermind#1902).
"""

from datetime import timedelta

from django.core import mail
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.models import Notification
from waldur_core.core.tests.concurrency import (
    assert_lock_order,
    capture_row_locks,
    inject_before_lock,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import models
from waldur_mastermind.proposal.enums import (
    AssignmentBatchStatuses,
    AssignmentItemStatuses,
    COIDetectionMethods,
    COISeverityLevels,
    COIStatuses,
    COITypes,
    ProposalDisclosureLevels,
    ProposalRoleEligibility,
    ProposalStates,
    ReviewerPoolInvitationStatuses,
    WorkflowStepInstanceStatuses,
)

from . import factories

SUMMARY = "Confidential summary of the proposal"
WORDING = "I have no ties to the applicants."


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class AssignmentDeclarationBaseTest(test.APITestCase):
    requires_confirmation = True

    def setUp(self):
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.call = factories.CallFactory(coi_declaration_text=WORDING)
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.reviewer = structure_factories.UserFactory()
        self.profile = factories.ReviewerProfileFactory(user=self.reviewer)
        self.entry = factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=self.profile,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        self.round = factories.RoundFactory(call=self.call)
        self.step = self.call.workflow_steps.get(key="expert_review")
        self.step.is_enabled = True
        self.step.requires_coi_confirmation = self.requires_confirmation
        self.step.save()
        self.batch = factories.AssignmentBatchFactory(
            call=self.call,
            reviewer_pool_entry=self.entry,
            status=AssignmentBatchStatuses.SENT,
            expires_at=timezone.now() + timedelta(days=7),
        )
        self.item = self.make_item()
        self.proposal = self.item.proposal

    def make_item(self):
        proposal = factories.ProposalFactory(
            round=self.round,
            project_summary=SUMMARY,
            state=ProposalStates.IN_REVIEW,
        )
        return factories.AssignmentItemFactory(batch=self.batch, proposal=proposal)

    def post(self, action, data=None, user=None, item=None):
        self.client.force_authenticate(user or self.reviewer)
        url = factories.AssignmentItemFactory.get_url(item or self.item, action)
        return self.client.post(url, data or {}, format="json")

    def accept(self, **data):
        return self.post("accept", data)

    def report(self, **data):
        return self.post(
            "report-conflict",
            {
                "coi_type": COITypes.REL_SUPERVISOR,
                "description": "The PI is my former PhD student.",
                **data,
            },
        )

    def settle(self, action, coi=None, **data):
        self.client.force_authenticate(self.manager)
        coi = coi or models.ConflictOfInterest.objects.get(proposal=self.proposal)
        url = reverse("conflict-of-interest-detail", kwargs={"uuid": coi.uuid.hex})
        outcome = {
            "dismiss": COIStatuses.DISMISSED,
            "waive": COIStatuses.WAIVED,
            "recuse": COIStatuses.RECUSED,
        }[action]
        response = self.client.post(f"{url}{action}/", {"status": outcome, **data})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def read_proposal(self):
        self.client.force_authenticate(self.reviewer)
        url = factories.ProposalFactory.get_url(self.proposal)
        return self.client.get(url).status_code

    def my_item(self):
        self.client.force_authenticate(self.reviewer)
        url = reverse("my-assignment-batch-detail", kwargs={"uuid": self.batch.uuid})
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return next(i for i in response.data["items"] if i["uuid"] == self.item.uuid)

    def record_conflict(self, **kwargs):
        return factories.ConflictOfInterestFactory(
            reviewer=self.profile,
            proposal=self.proposal,
            call=self.call,
            status=COIStatuses.PENDING,
            **kwargs,
        )


class AcceptTest(AssignmentDeclarationBaseTest):
    def test_accepting_without_confirming_is_refused(self):
        for data in ({}, {"coi_confirmed": False}):
            response = self.accept(**data)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("coi_confirmed", response.data)
        self.assertFalse(models.Review.objects.exists())
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)

    def test_the_review_keeps_the_confirmation_and_managers_read_it(self):
        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        review = models.Review.objects.get()
        self.assertTrue(review.coi_confirmed)
        self.assertIsNotNone(review.coi_confirmed_at)
        self.assertEqual(review.coi_declaration_text, WORDING)

        # As confirmed, whatever the call words later.
        self.call.coi_declaration_text = "Other words."
        self.call.save()
        self.client.force_authenticate(self.manager)
        response = self.client.get(factories.ReviewFactory.get_url(review))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["coi_confirmed"])
        self.assertIsNotNone(response.data["coi_confirmed_at"])
        self.assertEqual(response.data["coi_declaration_text"], WORDING)

    def test_the_wording_is_that_of_the_step_the_batch_was_made_for(self):
        self.step.coi_declaration_text = "The step's words."
        self.step.save()
        self.assertEqual(self.my_item()["coi_declaration_text"], "The step's words.")
        self.accept(coi_confirmed=True)
        review = models.Review.objects.get()
        self.assertEqual(review.coi_declaration_text, "The step's words.")

    def test_a_confirmation_asked_for_on_any_step_is_asked_for(self):
        self.step.requires_coi_confirmation = False
        self.step.save()
        self.call.workflow_steps.filter(key="administrative_check").update(
            requires_coi_confirmation=True
        )
        self.assertEqual(self.accept().status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_conflict_on_record_refuses_the_confirmation(self):
        coi = self.record_conflict()
        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.Review.objects.exists())

        self.settle("dismiss", coi)
        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class ReadTest(AssignmentDeclarationBaseTest):
    def test_the_proposal_opens_once_confirmed(self):
        self.assertEqual(self.read_proposal(), status.HTTP_404_NOT_FOUND)
        self.accept(coi_confirmed=True)
        self.assertEqual(self.read_proposal(), status.HTTP_200_OK)

    def test_full_details_does_not_open_it(self):
        factories.CallCOIConfigurationFactory(
            call=self.call,
            invitation_proposal_disclosure=ProposalDisclosureLevels.FULL_DETAILS,
        )
        self.assertEqual(self.read_proposal(), status.HTTP_404_NOT_FOUND)
        item = self.my_item()
        self.assertEqual(item["proposal_summary"], SUMMARY)
        self.assertEqual(item["conflict_check"]["project_summary"], SUMMARY)

    def test_the_conflict_check_shows_who_applies_but_no_undisclosed_summary(self):
        applicant = structure_factories.UserFactory(
            first_name="Ada", last_name="Lovelace", organization="Analytical Ltd"
        )
        self.proposal.add_user(applicant, ProposalRole.MANAGER)
        models.CallApplicantVisibilityConfig.objects.update_or_create(
            call=self.call,
            defaults={"expose_full_name": True, "expose_organization": False},
        )
        item = self.my_item()
        self.assertTrue(item["coi_confirmation_required"])
        self.assertEqual(item["coi_declaration_text"], WORDING)
        check = item["conflict_check"]
        self.assertEqual(check["proposal_name"], self.proposal.name)
        self.assertEqual(check["project_summary"], "")
        row = next(a for a in check["applicants"] if a["full_name"] == "Ada Lovelace")
        self.assertNotIn("organization", row)

    def test_the_reviewer_and_the_call_are_read_once_for_all_items(self):
        url = reverse("my-assignment-batch-detail", kwargs={"uuid": self.batch.uuid})
        self.client.force_authenticate(self.reviewer)
        for _index in range(3):
            self.make_item()
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(url)
        self.assertEqual(len(response.data["items"]), 4)
        self.assertTrue(all(i["conflict_check"] for i in response.data["items"]))
        for model in (models.CallReviewerPool, models.CallApplicantVisibilityConfig):
            read = [q for q in queries if f'FROM "{model._meta.db_table}"' in q["sql"]]
            self.assertLessEqual(len(read), 1, model)

    def test_no_conflict_check_once_answered_or_in_conflict(self):
        coi = self.record_conflict()
        self.assertIsNone(self.my_item()["conflict_check"])
        coi.delete()
        self.assertIsNotNone(self.my_item()["conflict_check"])
        self.post("decline")
        self.assertIsNone(self.my_item()["conflict_check"])


class ReportConflictTest(AssignmentDeclarationBaseTest):
    def test_it_is_recorded_and_blocks_the_assignment(self):
        response = self.report()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        coi = models.ConflictOfInterest.objects.get()
        self.assertEqual(coi.user, self.reviewer)
        self.assertEqual(coi.reviewer, self.profile)
        self.assertEqual(coi.proposal, self.proposal)
        self.assertEqual(coi.call, self.call)
        self.assertEqual(coi.status, COIStatuses.PENDING)
        self.assertEqual(coi.severity, COISeverityLevels.REAL)
        self.assertEqual(coi.detection_method, COIDetectionMethods.SELF_DISCLOSED)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)
        self.assertEqual(list(self.item.coi_records.all()), [coi])
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, AssignmentBatchStatuses.RESPONDED)

        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.Review.objects.exists())
        self.assertEqual(self.read_proposal(), status.HTTP_404_NOT_FOUND)

    def test_the_managers_read_it(self):
        self.report()
        self.client.force_authenticate(self.manager)
        response = self.client.get(reverse("conflict-of-interest-list"))
        self.assertEqual(
            [row["evidence_description"] for row in response.data],
            ["The PI is my former PhD student."],
        )

    def test_the_managers_are_told_about_the_assignment(self):
        Notification.objects.update_or_create(
            key="proposal.conflict_reported", defaults={"enabled": True}
        )
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.report()
        message = next(m for m in mail.outbox if "Conflict of interest" in m.subject)
        self.assertIn(self.manager.email, message.to + message.bcc)
        self.assertIn("asked to review the proposal", message.body)
        self.assertIn("Their assignment is blocked", message.body)
        self.assertIn("former PhD student", message.body)

    def test_the_managers_read_what_was_reported_on_a_conflict_on_record(self):
        self.record_conflict(evidence_description="Same institution")
        Notification.objects.update_or_create(
            key="proposal.conflict_reported", defaults={"enabled": True}
        )
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.report()
        message = next(m for m in mail.outbox if "Conflict of interest" in m.subject)
        self.assertIn("former PhD student", message.body)

    def test_the_type_and_the_description_are_required(self):
        response = self.post("report-conflict")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(set(response.data), {"coi_type", "description"})

    def test_it_is_recorded_next_to_one_on_record(self):
        """Settling the other one does not settle what the reviewer reported."""
        detected = self.record_conflict(coi_type=COITypes.COAUTH_RECENT)
        response = self.report()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        reported = models.ConflictOfInterest.objects.get(
            detection_method=COIDetectionMethods.SELF_DISCLOSED
        )
        self.assertEqual(reported.coi_type, COITypes.REL_SUPERVISOR)
        self.assertEqual(set(self.item.coi_records.all()), {detected, reported})

        self.settle("dismiss", detected)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)
        self.settle("dismiss", reported)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)

    def test_the_same_one_reported_again_is_not_another(self):
        self.report()
        self.post("force-unblock", {"override_reason": "No tie."}, user=self.manager)
        self.assertEqual(self.report().status_code, status.HTTP_200_OK)
        self.assertEqual(models.ConflictOfInterest.objects.count(), 1)

    def other_assignment(self, batch_status=AssignmentBatchStatuses.SENT):
        batch = factories.AssignmentBatchFactory(
            call=self.call,
            reviewer_pool_entry=self.entry,
            status=batch_status,
            expires_at=timezone.now() + timedelta(days=7),
        )
        return factories.AssignmentItemFactory(batch=batch, proposal=self.proposal)

    def test_it_blocks_every_assignment_of_the_proposal_until_settled(self):
        """As for another of its steps."""
        other = self.other_assignment()
        self.report()
        other.refresh_from_db()
        self.assertEqual(other.status, AssignmentItemStatuses.COI_BLOCKED)
        other.batch.refresh_from_db()
        self.assertEqual(other.batch.status, AssignmentBatchStatuses.RESPONDED)

        self.settle("dismiss")
        for item in (self.item, other):
            item.refresh_from_db()
            self.assertEqual(item.status, AssignmentItemStatuses.PENDING)
            item.batch.refresh_from_db()
            self.assertEqual(item.batch.status, AssignmentBatchStatuses.SENT)

    def test_a_batch_still_to_be_sent_stays_a_draft(self):
        other = self.other_assignment(AssignmentBatchStatuses.DRAFT)
        self.report()
        other.refresh_from_db()
        self.assertEqual(other.status, AssignmentItemStatuses.COI_BLOCKED)
        self.assertIsNone(other.responded_at)
        other.batch.refresh_from_db()
        self.assertEqual(other.batch.status, AssignmentBatchStatuses.DRAFT)

    def test_assignments_of_others_and_of_other_proposals_stay_open(self):
        same_batch = self.make_item()
        entry = factories.CallReviewerPoolFactory(
            call=self.call, invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED
        )
        others = factories.AssignmentItemFactory(
            batch=factories.AssignmentBatchFactory(
                call=self.call,
                reviewer_pool_entry=entry,
                status=AssignmentBatchStatuses.SENT,
            ),
            proposal=self.proposal,
        )
        self.report()
        for item in (same_batch, others):
            item.refresh_from_db()
            self.assertEqual(item.status, AssignmentItemStatuses.PENDING)

    def test_only_a_pending_assignment_before_its_deadline(self):
        self.batch.expires_at = timezone.now() - timedelta(days=1)
        self.batch.save()
        self.assertEqual(self.report().status_code, status.HTTP_400_BAD_REQUEST)
        self.batch.expires_at = timezone.now() + timedelta(days=1)
        self.batch.save()
        self.accept(coi_confirmed=True)
        self.assertEqual(self.report().status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_not_on_a_batch_never_sent_or_canceled(self):
        """A reviewer who also manages the call sees those too."""
        self.call.add_user(self.reviewer, CallRole.MANAGER)
        for batch_status in (
            AssignmentBatchStatuses.DRAFT,
            AssignmentBatchStatuses.CANCELLED,
        ):
            with self.subTest(batch_status=batch_status):
                self.batch.status = batch_status
                self.batch.save()
                self.assertEqual(self.report().status_code, status.HTTP_400_BAD_REQUEST)
                self.batch.refresh_from_db()
                self.assertEqual(self.batch.status, batch_status)
                self.item.refresh_from_db()
                self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)
        self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_an_answer_given_meanwhile_stands(self):
        def decline():
            models.AssignmentItem.objects.filter(pk=self.item.pk).update(
                status=AssignmentItemStatuses.DECLINED
            )

        with inject_before_lock(models.AssignmentItem, decline):
            response = self.report()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.ConflictOfInterest.objects.exists())

    def test_only_the_reviewer_reports(self):
        response = self.post(
            "report-conflict",
            {"coi_type": COITypes.REL_FAMILY, "description": "x"},
            user=self.manager,
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.ConflictOfInterest.objects.exists())


class SettledConflictTest(AssignmentDeclarationBaseTest):
    def assert_given_back(self):
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)
        self.assertFalse(self.item.has_coi)
        self.assertIsNone(self.item.responded_at)
        deadline = self.batch.expires_at
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, AssignmentBatchStatuses.SENT)
        self.assertEqual(self.batch.expires_at, deadline)
        # Listed again as awaiting an answer, and still to be confirmed.
        self.client.force_authenticate(self.reviewer)
        response = self.client.get(reverse("my-assignment-batch-list"))
        self.assertEqual([b["uuid"] for b in response.data], [self.batch.uuid])
        self.assertEqual(self.accept().status_code, status.HTTP_400_BAD_REQUEST)
        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_dismissing_it_gives_the_assignment_back(self):
        self.report()
        self.settle("dismiss")
        self.assert_given_back()

    def test_waiving_it_gives_the_assignment_back(self):
        self.report(coi_type=COITypes.COAUTH_RECENT)
        self.settle("waive", management_plan="A second reviewer checks the scores.")
        self.assert_given_back()

    def test_lifting_the_block_gives_the_assignment_back(self):
        self.report()
        response = self.post(
            "force-unblock", {"override_reason": "Long ago."}, user=self.manager
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_given_back()

    def test_a_conflict_recorded_after_the_block_was_lifted_refuses(self):
        self.report()
        self.post("force-unblock", {"override_reason": "Long ago."}, user=self.manager)
        self.record_conflict(coi_type=COITypes.INST_SAME)
        response = self.accept(coi_confirmed=True)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_recusing_keeps_it_closed(self):
        self.report()
        self.settle("recuse")
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)

    def test_a_batch_with_others_to_answer_is_not_done(self):
        self.make_item()
        self.report()
        self.batch.refresh_from_db()
        self.assertEqual(self.batch.status, AssignmentBatchStatuses.SENT)


class SubmitTest(AssignmentDeclarationBaseTest):
    def submit(self, review, **data):
        self.client.force_authenticate(self.reviewer)
        url = factories.ReviewFactory.get_url(review, "submit")
        return self.client.post(
            url,
            {"summary_score": 4, "summary_public_comment": "Good.", **data},
            format="json",
        )

    def test_a_confirmed_review_is_not_asked_again(self):
        self.accept(coi_confirmed=True)
        review = models.Review.objects.get()
        confirmed_at = review.coi_confirmed_at
        response = self.submit(review)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        review.refresh_from_db()
        self.assertEqual(review.state, models.Review.States.SUBMITTED)
        self.assertTrue(review.coi_confirmed)
        self.assertEqual(review.coi_confirmed_at, confirmed_at)
        self.assertEqual(review.coi_declaration_text, WORDING)

    def test_a_review_without_it_is_refused(self):
        review = factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=self.reviewer,
            state=models.Review.States.IN_REVIEW,
        )
        response = self.submit(review)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("coi_confirmed", response.data)


class NotRequiredTest(AssignmentDeclarationBaseTest):
    requires_confirmation = False

    def test_a_reported_conflict_closes_every_assignment_of_the_proposal(self):
        other = factories.AssignmentItemFactory(
            batch=factories.AssignmentBatchFactory(
                call=self.call,
                reviewer_pool_entry=self.entry,
                status=AssignmentBatchStatuses.SENT,
                expires_at=timezone.now() + timedelta(days=7),
            ),
            proposal=self.proposal,
        )
        self.assertEqual(self.report().status_code, status.HTTP_200_OK)
        self.assertEqual(self.read_proposal(), status.HTTP_404_NOT_FOUND)
        response = self.post("accept", item=other)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_accepting_and_reading_ask_nothing(self):
        self.assertEqual(self.read_proposal(), status.HTTP_200_OK)
        item = self.my_item()
        self.assertFalse(item["coi_confirmation_required"])
        self.assertEqual(item["coi_declaration_text"], "")
        self.assertIsNone(item["conflict_check"])
        # Nor does a conflict on record refuse it, as before.
        self.record_conflict()
        response = self.accept()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(models.Review.objects.get().coi_confirmed)

    def test_a_disabled_step_asks_nothing(self):
        self.step.requires_coi_confirmation = True
        self.step.is_enabled = False
        self.step.save()
        self.assertEqual(self.accept().status_code, status.HTTP_200_OK)


class LapsedAssignmentTest(AssignmentDeclarationBaseTest):
    """A block lifted when the assignment can no longer be answered does not
    give it back: it lapses, as a pending one did."""

    def assert_lapsed(self):
        self.item.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.EXPIRED)
        self.assertEqual(self.batch.status, AssignmentBatchStatuses.RESPONDED)
        self.assertIsNone(self.my_item()["conflict_check"])

    def decide(self):
        self.proposal.refresh_from_db()
        self.proposal.state = ProposalStates.REJECTED
        self.proposal.save()

    def test_dismissed_once_the_proposal_was_decided(self):
        self.report()
        self.decide()
        self.settle("dismiss")
        self.assert_lapsed()

    def test_waived_once_the_proposal_was_decided(self):
        self.report()
        self.decide()
        self.settle("waive", management_plan="A second reader.")
        self.assert_lapsed()

    def test_dismissed_once_the_reviewer_left_the_pool(self):
        self.report()
        self.entry.invitation_status = ReviewerPoolInvitationStatuses.DECLINED
        self.entry.save()
        self.settle("dismiss")
        self.assert_lapsed()

    def test_dismissed_once_the_reviewer_joined_the_applicants(self):
        self.report()
        self.proposal.add_user(self.reviewer, ProposalRole.MANAGER)
        self.settle("dismiss")
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.EXPIRED)

    def skip_step(self):
        self.batch.call_step = self.step
        self.batch.save(update_fields=["call_step"])
        models.ProposalWorkflowStepInstance.objects.update_or_create(
            proposal=self.proposal,
            call_step=self.step,
            defaults={
                "step": self.step.key,
                "status": WorkflowStepInstanceStatuses.SKIPPED,
            },
        )

    def test_dismissed_once_the_proposal_skipped_the_step(self):
        self.report()
        self.skip_step()
        self.settle("dismiss")
        self.assert_lapsed()

    def test_the_block_is_not_lifted_once_the_proposal_skipped_the_step(self):
        self.report()
        self.skip_step()
        response = self.post(
            "force-unblock", {"override_reason": "Checked."}, self.manager
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)

    def test_the_block_is_not_lifted_once_the_proposal_was_decided(self):
        self.report()
        self.decide()
        response = self.post(
            "force-unblock", {"override_reason": "No tie."}, user=self.manager
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)

    def test_a_batch_past_its_deadline_is_not_open_again(self):
        self.report()
        self.batch.refresh_from_db()
        self.batch.expires_at = timezone.now() - timedelta(days=1)
        self.batch.save()
        self.settle("dismiss")
        self.assertIsNone(self.my_item()["conflict_check"])
        self.assertEqual(
            self.accept(coi_confirmed=True).status_code, status.HTTP_400_BAD_REQUEST
        )


class LostContractTest(AssignmentDeclarationBaseTest):
    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        self.contract = models.ExpertContract.objects.create(
            user=self.reviewer, call=self.call, signed_on=timezone.now().date()
        )
        self.report()
        self.contract.signed_on = None
        self.contract.save()

    def test_dismissing_the_conflict_does_not_give_the_assignment_back(self):
        self.settle("dismiss")
        self.item.refresh_from_db()
        self.batch.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.EXPIRED)
        self.assertEqual(self.batch.status, AssignmentBatchStatuses.RESPONDED)

    def test_the_block_is_not_lifted(self):
        response = self.post(
            "force-unblock", {"override_reason": "No tie."}, user=self.manager
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)


class OwnDeclarationTest(AssignmentDeclarationBaseTest):
    """Staff may answer an assignment, but not declare for its reviewer."""

    def setUp(self):
        super().setUp()
        self.staff = structure_factories.UserFactory(is_staff=True)

    def test_staff_do_not_confirm_for_the_reviewer(self):
        response = self.post("accept", {"coi_confirmed": True}, user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.Review.objects.exists())

    def test_staff_do_not_report_for_the_reviewer(self):
        response = self.post(
            "report-conflict",
            {"coi_type": COITypes.INST_SAME, "description": "Same institution."},
            user=self.staff,
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.ConflictOfInterest.objects.exists())


class StandingConflictsTest(AssignmentDeclarationBaseTest):
    def test_the_assignment_stays_blocked_while_another_conflict_stands(self):
        self.report()
        reported = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        other = self.record_conflict(coi_type=COITypes.INST_SAME)

        self.settle("dismiss", reported)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)

        self.settle("dismiss", other)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)

    def test_a_conflict_reported_again_after_an_override_stands(self):
        self.report()
        reported = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.post("force-unblock", {"override_reason": "No tie."}, user=self.manager)
        self.assertEqual(self.report().status_code, status.HTTP_200_OK)

        other = self.record_conflict(coi_type=COITypes.INST_SAME)
        self.settle("dismiss", other)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)
        self.assertEqual(
            self.accept(coi_confirmed=True).status_code, status.HTTP_400_BAD_REQUEST
        )

        self.settle("dismiss", reported)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)
        self.assertFalse(self.item.coi_records.exists())

    def test_a_recusal_after_an_override_stands(self):
        first = self.record_conflict(coi_type=COITypes.COAUTH_RECENT)
        second = self.record_conflict(coi_type=COITypes.INST_SAME)
        self.item.status = AssignmentItemStatuses.COI_BLOCKED
        self.item.has_coi = True
        self.item.save()
        self.item.coi_records.set([first, second])
        self.post("force-unblock", {"override_reason": "No tie."}, user=self.manager)

        self.settle("recuse", first)
        self.settle("dismiss", second)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.COI_BLOCKED)
        self.assertEqual(
            self.accept(coi_confirmed=True).status_code, status.HTTP_400_BAD_REQUEST
        )
        self.assertEqual(self.read_proposal(), status.HTTP_404_NOT_FOUND)

    def test_the_assignment_does_not_repeat_what_was_reported(self):
        """A call manager applying with the proposal reads the assignment,
        not the conflict."""
        self.report()
        self.item.refresh_from_db()
        self.assertEqual(self.item.decline_reason, "")

    def test_a_conflict_recorded_without_a_profile_gives_it_back(self):
        coi = self.record_conflict()
        models.ConflictOfInterest.objects.filter(pk=coi.pk).update(
            reviewer=None, user=self.reviewer
        )
        self.report()
        reported = models.ConflictOfInterest.objects.exclude(pk=coi.pk).get()
        self.settle("dismiss", reported)
        self.settle("dismiss", coi)
        self.item.refresh_from_db()
        self.assertEqual(self.item.status, AssignmentItemStatuses.PENDING)


class ClosedProposalTest(AssignmentDeclarationBaseTest):
    def test_no_list_shows_the_proposal_until_confirmed(self):
        self.client.force_authenticate(self.reviewer)
        url = factories.ProposalFactory.get_list_url()
        self.assertEqual(self.client.get(url).data, [])
        for part in ("resources", "list_users"):
            response = self.client.get(
                factories.ProposalFactory.get_url(self.proposal, part)
            )
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND, part)

        self.assertEqual(self.accept(coi_confirmed=True).status_code, 200)
        self.assertEqual(len(self.client.get(url).data), 1)


class LockOrderTest(AssignmentDeclarationBaseTest):
    """Pool entry, proposal, assignment, batch: withdrawing or deciding the
    proposal, or removing the reviewer, locks them in this order too."""

    ORDER = (
        models.CallReviewerPool,
        models.Proposal,
        models.AssignmentItem,
        models.AssignmentBatch,
    )

    def assert_order(self, captured):
        tables = [model._meta.db_table for model in self.ORDER]
        assert_lock_order(
            [table for table in captured.select_tables if table in tables],
            self.ORDER,
            unique=True,
        )

    def test_accepting(self):
        with capture_row_locks() as captured:
            self.assertEqual(self.accept(coi_confirmed=True).status_code, 200)
        self.assert_order(captured)

    def test_reporting(self):
        with capture_row_locks() as captured:
            self.assertEqual(self.report().status_code, 200)
        self.assert_order(captured)

    def test_settling(self):
        self.report()
        with capture_row_locks() as captured:
            self.settle("dismiss")
        self.assert_order(captured)

    def test_lifting_the_block(self):
        self.report()
        with capture_row_locks() as captured:
            response = self.post(
                "force-unblock", {"override_reason": "No tie."}, user=self.manager
            )
        self.assertEqual(response.status_code, 200, response.data)
        self.assert_order(captured)

    def test_revoking_the_reviewer_role(self):
        """Ending the evaluator role it gave locks the proposal."""
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal,
            role=models.CallProposalRole.objects.create(
                call=self.call,
                key="second_reader",
                name="Second reader",
                eligible_from=ProposalRoleEligibility.CALL_REVIEWER,
            ),
            user=self.reviewer,
        )
        with capture_row_locks() as captured:
            self.call.remove_user(self.reviewer, CallRole.REVIEWER)
        self.assertEqual(
            captured.select_tables[0], models.CallReviewerPool._meta.db_table
        )
        self.assertIn(models.Proposal._meta.db_table, captured.select_tables)
