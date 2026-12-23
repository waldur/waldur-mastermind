"""A submitted review handed back to its reviewer: alone among the proposal's
reviews, and without moving the proposal back."""

from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING

from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.tests.concurrency import capture_row_locks
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    activity,
    contributions,
    models,
    my_tasks,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ChangeRequestResolutions,
    ProposalStates,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_step_inputs import StepInputsTestMixin

States = models.Review.States
Statuses = StepContributionStatuses
COMPLETED = WorkflowStepInstanceStatuses.COMPLETED
MESSAGE = "Score the feasibility on the scale of the call."


# What the mixin is mixed into, for the type checker.
if TYPE_CHECKING:
    ApiTestCase = test.APITestCase
else:
    ApiTestCase = object


class ReopenReviewMixin(StepInputsTestMixin, ApiTestCase):
    def setUp(self):
        super().setUp()
        self.review_step.duration_in_days = 10
        self.review_step.save()
        self.submit()
        self.complete_ok("eligible")
        self.assertEqual(self.proposal.workflow_step, "expert_review")
        self.reviews = [
            factories.ReviewFactory(
                proposal=self.proposal,
                reviewer=reviewer,
                state=States.SUBMITTED,
                submitted_at=timezone.now() - timedelta(days=1),
                summary_score=score,
                summary_public_comment=f"Public {score}",
                summary_private_comment=f"Private {score}",
                comment_team=f"Team {score}",
            )
            for reviewer, score in (
                (self.reviewer, 7),
                (structure_factories.UserFactory(), 8),
                (structure_factories.UserFactory(), 9),
            )
        ]
        self.review = self.reviews[0]

    def pass_review_step(self):
        """Move on to the rapporteurs, the review step's deadline past."""
        self.complete_ok("reviewed")
        self.assertEqual(self.proposal.workflow_step, "rapporteur-questions")
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance(self.review_step).pk
        ).update(deadline=timezone.now() - timedelta(hours=1))

    def reopen(self, user=None, review=None, **extra):
        self.client.force_authenticate(user or self.manager)
        return self.client.post(
            self.url("reopen_contribution"),
            {
                "review_uuid": (review or self.review).uuid.hex,
                "message": MESSAGE,
                **extra,
            },
            format="json",
        )

    def reopen_ok(self, **extra):
        response = self.reopen(**extra)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.review.refresh_from_db()
        return models.ProposalChangeRequest.objects.get(uuid=response.data["uuid"])

    def contribution(self, review=None):
        return models.StepContribution.objects.get(review=review or self.review)

    def resubmit(self, **values):
        self.client.force_authenticate(self.reviewer)
        return self.client.post(
            factories.ReviewFactory.get_url(self.review, action="submit"),
            values,
            format="json",
        )

    def shown(self, user, review=None):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ReviewFactory.get_url(review or self.review)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data


class ReopenActiveStepReviewTest(ReopenReviewMixin, test.APITestCase):
    def test_only_the_review_picked_is_reopened(self):
        before = list(
            models.Review.objects.exclude(pk=self.review.pk).order_by("pk").values()
        )
        change_request = self.reopen_ok()

        self.assertEqual(self.review.state, States.IN_REVIEW)
        self.assertIsNone(self.review.submitted_at)
        self.assertEqual(self.review.summary_score, 7)
        self.assertEqual(self.review.summary_public_comment, "Public 7")
        contribution = self.contribution()
        self.assertEqual(contribution.status, Statuses.ACCEPTED)
        self.assertEqual(change_request.contribution, contribution)
        self.assertEqual(change_request.message, MESSAGE)
        self.assertEqual(
            list(
                models.Review.objects.exclude(pk=self.review.pk).order_by("pk").values()
            ),
            before,
        )
        for review in self.reviews[1:]:
            self.assertEqual(self.contribution(review).status, Statuses.SUBMITTED)
            self.assertIsNone(self.shown(self.manager, review)["reopening"])

    def test_resubmitting_closes_the_request_and_counts_again(self):
        change_request = self.reopen_ok()
        response = self.resubmit(summary_score=5)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.review.refresh_from_db()
        change_request.refresh_from_db()
        self.assertEqual(self.review.state, States.SUBMITTED)
        self.assertEqual(self.review.summary_score, 5)
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.SUBMITTED)
        self.assertEqual(self.contribution().status, Statuses.SUBMITTED)
        version = change_request.submitted_version
        self.assertEqual(Decimal(version.review["summary_score"]), 7)
        self.assertEqual(version.review["comment_team"], "Team 7")

    def test_the_reviewer_and_the_call_team_are_shown_why(self):
        self.reopen_ok()
        for user in (self.reviewer, self.manager):
            reopening = self.shown(user)["reopening"]
            self.assertEqual(reopening["message"], MESSAGE)
            self.assertTrue(reopening["is_being_revised"])
            self.assertEqual(reopening["reopened_by_name"], self.manager.full_name)
        self.resubmit(summary_score=5)
        reopening = self.shown(self.manager)["reopening"]
        self.assertFalse(reopening["is_being_revised"])
        self.assertIsNotNone(reopening["resubmitted_at"])

    def test_the_reviewer_is_told(self):
        change_request = self.reopen_ok()
        ((users, is_applicant, _evaluators, _audience),) = (
            tasks._change_request_audiences(change_request, "contribution_reopened")
        )
        self.assertEqual(list(users), [self.reviewer])
        self.assertFalse(is_applicant)
        (mail,) = tasks.change_request_mails(change_request, "contribution_reopened")
        self.assertEqual(mail.context["message"], MESSAGE)
        self.assertIn(
            f"proposal-review/{self.review.uuid}", mail.context["proposal_url"]
        )

    def test_it_is_logged_on_its_feed_and_kept_from_the_applicant(self):
        self.reopen_ok()
        event = Event.objects.get(event_type=EventType.PROPOSAL_CONTRIBUTION_REOPENED)
        self.assertTrue(
            event.feed_set.filter(
                object_id=self.review.pk, content_type__model="review"
            ).exists()
        )
        self.assertNotIn(self.reviewer.full_name, event.message)
        self.assertNotIn(event.event_type, activity.APPLICANT_EVENT_TYPES)

    def test_the_label_of_the_review_stays(self):
        labels, _ = contributions.anonymous_labels(self.proposal)
        self.reopen_ok()
        after, _ = contributions.anonymous_labels(self.proposal)
        self.assertEqual(
            {pk: str(label) for pk, label in labels.items()},
            {pk: str(label) for pk, label in after.items()},
        )

    def test_only_the_call_team_reopens(self):
        for user in (self.reviewer, self.applicant, self.rapporteur_1):
            self.assertIn(
                self.reopen(user=user).status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
            )

    def test_a_review_not_submitted_is_refused(self):
        self.reopen_ok()
        self.assertEqual(self.reopen().status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_review_without_a_contribution_is_refused_saying_so(self):
        self.contribution().delete()
        response = self.reopen()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not given in a step", str(response.data))

    def test_one_of_review_and_contribution_is_named(self):
        response = self.reopen(contribution_uuid=self.contribution().uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_its_contribution_names_it_as_well(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.url("reopen_contribution"),
            {"contribution_uuid": self.contribution().uuid.hex, "message": MESSAGE},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, States.IN_REVIEW)

    def test_a_reopened_review_sent_back_closes_the_request(self):
        change_request = self.reopen_ok()
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(
            factories.ReviewFactory.get_url(self.review, action="reject")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        change_request.refresh_from_db()
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.WITHDRAWN)


class ReopenReviewOfCompletedStepTest(ReopenReviewMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.pass_review_step()

    def pass_questions_step(self):
        self.contribute(
            self.rapporteur_1, self.questions_step, self.question, "How do you scale?"
        )
        self.complete_ok("done")

    def assertStaysAtQuestions(self):
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "rapporteur-questions")
        self.assertEqual(self.instance(self.review_step).status, COMPLETED)

    def test_the_proposal_stays_and_the_change_of_score_is_logged(self):
        self.reopen_ok()
        self.assertStaysAtQuestions()
        response = self.resubmit(summary_score=5)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertStaysAtQuestions()
        event = Event.objects.get(event_type=EventType.PROPOSAL_STEP_REVISED)
        self.assertTrue(event.context["score_changed"])

    def test_it_is_due_after_the_steps_duration_and_does_not_lapse(self):
        self.reopen_ok()
        due_at = self.contribution().due_at
        self.assertAlmostEqual(
            due_at, timezone.now() + timedelta(days=10), delta=timedelta(minutes=5)
        )
        self.assertEqual(self.review.review_end_date, due_at)
        listed = models.Review.objects.with_deadline().filter(review_deadline=due_at)
        self.assertEqual(list(listed), [self.review])
        # Listed once, as the review and not as a contribution as well.
        tasks_ = [
            task
            for task in my_tasks.tasks_of(self.reviewer)
            if task.instance == self.instance(self.review_step)
        ]
        self.assertEqual(
            [(task.key, task.due_at) for task in tasks_],
            [(f"review:{self.review.uuid.hex}", due_at)],
        )

        models.ProposalChangeRequest.objects.update(
            due_at=timezone.now() - timedelta(days=1)
        )
        tasks.expired_reviews_should_be_cancelled()
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, States.IN_REVIEW)

    def test_who_works_from_it_sees_it_being_revised(self):
        self.pass_questions_step()
        self.respond()
        self.assertEqual(self.proposal.workflow_step, "individual-report")
        self.reopen_ok()

        def row(user):
            response = self.inputs(user, self.individual_step)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            rows = {item["uuid"]: item for item in response.data[0]["reviews"]}
            self.assertEqual(len(rows), 3)
            return rows[self.review.uuid.hex]

        shown = row(self.rapporteur_1)
        self.assertTrue(shown["reopening"]["is_being_revised"])
        self.assertEqual(shown["reopening"]["message"], MESSAGE)
        self.assertIsNone(shown["reopening"]["reopened_by_name"])
        self.assertIsNone(shown["summary_score"])
        self.assertNotIn("Public 7", str(shown))
        self.assertNotIn("Team 7", str(shown))

        self.resubmit(summary_score=5, summary_public_comment="Revised")
        shown = row(self.rapporteur_1)
        self.assertFalse(shown["reopening"]["is_being_revised"])
        self.assertEqual(shown["summary_public_comment"], "Revised")

    def test_the_applicant_is_not_told(self):
        self.pass_questions_step()
        self.reopen_ok()
        response = self.inputs(self.applicant, self.response_step)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn(MESSAGE, str(response.data))
        for item in response.data[0]["reviews"]:
            self.assertIsNone(item["reopening"])

    def test_a_decision_is_made_on_the_submitted_review(self):
        change_request = self.reopen_ok()
        models.Review.objects.filter(pk=self.review.pk).update(
            summary_score=1, comment_team="Half a draft"
        )
        workflow_service.reject_at_step(
            models.Proposal.objects.get(pk=self.proposal.pk),
            self.instance(self.questions_step),
            "Out of scope",
            self.manager,
        )
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.REJECTED)
        self.review.refresh_from_db()
        self.assertEqual(self.review.state, States.SUBMITTED)
        self.assertEqual(self.review.summary_score, 7)
        self.assertEqual(self.review.comment_team, "Team 7")
        self.assertEqual(self.review.rejection_cause, "")
        self.assertIsNotNone(self.review.submitted_at)
        change_request.refresh_from_db()
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.CANCELLED)

    def test_refused_while_the_decision_is_held(self):
        self.proposal.decision_held = True
        self.proposal.save()
        self.assertEqual(self.reopen().status_code, status.HTTP_400_BAD_REQUEST)

    def test_reopening_and_submitting_lock_in_one_order(self):
        def tables(captured):
            names = (
                "proposal_proposalworkflowstepinstance",
                "proposal_review",
                "proposal_stepcontribution",
            )
            order = []
            for table in captured.select_tables:
                if table in names and table not in order:
                    order.append(table)
            return order

        with capture_row_locks() as reopening:
            self.reopen_ok()
        with capture_row_locks() as submitting:
            self.assertEqual(
                self.resubmit(summary_score=5).status_code, status.HTTP_200_OK
            )
        self.assertEqual(
            tables(reopening),
            [
                "proposal_proposalworkflowstepinstance",
                "proposal_review",
                "proposal_stepcontribution",
            ],
        )
        self.assertEqual(
            tables(submitting),
            ["proposal_proposalworkflowstepinstance", "proposal_review"],
        )

    def test_the_outcome_of_the_step_stands(self):
        self.reopen_ok()
        self.resubmit(summary_score=5)
        self.assertEqual(
            self.instance(self.review_step).outcome, WorkflowStepOutcomes.REVIEWED
        )
