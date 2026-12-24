"""A call's review score scale: its lowest score, highest score and step."""

import json
from decimal import Decimal
from importlib import import_module
from typing import Any
from unittest import mock

from django.apps import apps as django_apps
from django.db import connection
from django.db.migrations.state import ProjectState
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.concurrency import capture_row_locks
from waldur_mastermind.proposal import (
    models,
    reports,
    review_scale,
    serializers,
    workflow_checks,
)
from waldur_mastermind.proposal.enums import OutcomeSets, ProposalStates, StepKinds
from waldur_mastermind.proposal.tests import factories, fixtures

# It turns whatever numbers it is given into decimals.
ReviewScale: Any = review_scale.ReviewScale
ReviewStates = models.Review.States
HALF_POINTS = {
    "review_score_min": 0,
    "review_score_max": 5,
    "review_score_step": "0.5",
}

migration = import_module(
    "waldur_mastermind.proposal.migrations.0113_review_unrated_score_null"
)


class ReviewScaleTest(SimpleTestCase):
    def test_the_default_is_whole_points_from_one_to_five(self):
        scale = ReviewScale.default()
        self.assertEqual((scale.min, scale.max, scale.step), (1, 5, 1))
        self.assertEqual(str(scale), "1-5")

    def test_a_score_is_a_point_of_the_scale(self):
        scale = ReviewScale(0, 5, "0.5")
        self.assertEqual(scale.score(0), 0)
        self.assertEqual(scale.score(3.5), Decimal("3.5"))
        self.assertEqual(scale.score("4.50"), Decimal("4.5"))
        for value in (-0.5, 5.5, 3.25, True, "high", None):
            self.assertIsNone(scale.score(value), value)

    def test_nearest_rounds_half_a_step_up(self):
        scale = ReviewScale(0, 5, "0.5")
        self.assertEqual(scale.nearest(Decimal("3.25")), Decimal("3.5"))
        self.assertEqual(scale.nearest(Decimal("3.24")), Decimal("3"))
        whole = ReviewScale.default()
        self.assertEqual(whole.nearest(Decimal("3.5")), 4)
        self.assertEqual(whole.nearest(Decimal("3.49")), 3)

    def test_percent_places_a_score_on_the_scale(self):
        self.assertEqual(ReviewScale.default().percent(4), 75.0)
        self.assertEqual(ReviewScale(0, 5, "0.5").percent(Decimal("2.5")), 50.0)

    def test_errors(self):
        self.assertEqual(review_scale.errors(ReviewScale(0, 5, "0.5")), {})
        self.assertIn("review_score_max", review_scale.errors(ReviewScale(5, 5, 1)))
        self.assertIn("review_score_step", review_scale.errors(ReviewScale(0, 5, 2)))

    def test_message_names_the_scale(self):
        self.assertEqual(
            ReviewScale.default().message(), "A score is a whole number from 1 to 5."
        )
        self.assertEqual(
            ReviewScale(0, 5, "0.5").message(),
            "A score is a number from 0 to 5 in steps of 0.5.",
        )


class CallReviewScaleSettingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.url = factories.CallFactory.get_protected_url(self.call)
        self.client.force_authenticate(self.fixture.staff)

    def patch(self, payload):
        return self.client.patch(self.url, payload, format="json")

    def test_a_new_call_scores_whole_points_from_one_to_five(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["review_score_min"], 1)
        self.assertEqual(response.data["review_score_max"], 5)
        self.assertEqual(response.data["review_score_step"], 1)
        self.assertFalse(response.data["has_scored_reviews"])

    def test_a_scale_is_set_before_reviews_are_scored(self):
        response = self.patch(HALF_POINTS)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertEqual(self.call.review_scale, ReviewScale(0, 5, "0.5"))

    def test_one_value_is_checked_against_the_others(self):
        response = self.patch({"review_score_step": 3})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("review_score_step", response.data)
        response = self.patch({"review_score_max": 1})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("review_score_max", response.data)

    def test_the_scale_is_locked_once_a_review_is_scored(self):
        models.Review.objects.filter(pk=self.fixture.review.pk).update(summary_score=4)
        response = self.client.get(self.url)
        self.assertTrue(response.data["has_scored_reviews"])
        response = self.patch(HALF_POINTS)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("review_score_min", response.data)
        # The same values, as the settings page sends them back, still pass.
        response = self.patch({"review_score_max": "5.00", "name": "Renamed"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_criterion_score_locks_it_too(self):
        models.Review.objects.filter(pk=self.fixture.review.pk).update(
            summary_score=None, criteria_scores={"a" * 32: 3}
        )
        response = self.patch({"review_score_max": 10})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_model_refuses_a_locked_change_as_well(self):
        models.Review.objects.filter(pk=self.fixture.review.pk).update(summary_score=4)
        self.call.review_score_max = 10
        with self.assertRaises(Exception) as caught:
            self.call.clean()
        self.assertIn("review_score_max", str(caught.exception))

    def test_the_model_checks_the_scale_as_committed(self):
        # A copy read before the scale changed underneath it, as a template
        # being applied might hold one: its unsaved values are compared with
        # what is committed, not with what it read.
        stale = models.Call.objects.get(pk=self.call.pk)
        models.Call.objects.filter(pk=self.call.pk).update(**HALF_POINTS)
        models.Review.objects.filter(pk=self.fixture.review.pk).update(summary_score=4)
        stale.review_score_max = 10
        errors = stale.review_scale_errors()
        self.assertIn("review_score_min", errors)
        # Its own unsaved values are left as they were.
        self.assertEqual(stale.review_score_max, 10)

    def test_the_model_locks_the_call_only_for_a_change(self):
        models.Review.objects.filter(pk=self.fixture.review.pk).update(
            summary_score=None, criteria_scores={}
        )
        call = models.Call.objects.get(pk=self.call.pk)
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(call.review_scale_errors(), {})
        self.assertFalse(
            [q for q in captured.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        )
        call.review_score_max = 10
        with CaptureQueriesContext(connection) as captured:
            self.assertEqual(call.review_scale_errors(), {})
        self.assertTrue(
            [q for q in captured.captured_queries if "FOR NO KEY UPDATE" in q["sql"]]
        )

    def test_the_call_list_asks_once_for_scored_reviews(self):
        models.Review.objects.filter(pk=self.fixture.review.pk).update(summary_score=4)
        other = factories.CallFactory(manager=self.call.manager)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(factories.CallFactory.get_protected_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        flags = {row["uuid"]: row["has_scored_reviews"] for row in response.data}
        self.assertTrue(flags[self.call.uuid.hex])
        self.assertFalse(flags[other.uuid.hex])
        # The flag comes with the calls, not from a query per call.
        per_call = [
            query["sql"]
            for query in captured.captured_queries
            if query["sql"].startswith('SELECT 1 AS "a" FROM "proposal_review"')
        ]
        self.assertEqual(per_call, [])


class ReviewOnHalfPointScaleTest(test.APITestCase):
    """A call scoring 0 to 5 in half points takes 0 and halves, and rounds
    the criteria's average to the nearest half point."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.review = self.fixture.review
        self.review.state = models.Review.States.IN_REVIEW
        self.review.summary_score = None
        self.review.save()
        models.Call.objects.filter(pk=self.review.proposal.round.call_id).update(
            **HALF_POINTS
        )
        step = models.CallWorkflowStep.review_step_for(self.review.proposal.round.call)
        self.relevance = models.WorkflowCriterion.objects.create(
            workflow_step=step, name="Relevance", order=0
        )
        self.feasibility = models.WorkflowCriterion.objects.create(
            workflow_step=step, name="Feasibility", order=1
        )
        self.client.force_authenticate(self.fixture.reviewer_1)

    def _patch(self, payload):
        return self.client.patch(
            factories.ReviewFactory.get_url(self.review), payload, format="json"
        )

    def _submit(self, payload):
        with (
            mock.patch(
                "waldur_mastermind.proposal.tasks."
                "notify_call_managers_about_new_review.delay"
            ),
            mock.patch(
                "waldur_mastermind.proposal.tasks."
                "notify_manager_when_reviews_are_completed.delay"
            ),
        ):
            return self.client.post(
                factories.ReviewFactory.get_url(self.review, "submit"),
                payload,
                format="json",
            )

    def test_the_review_tells_its_scale(self):
        response = self.client.get(factories.ReviewFactory.get_url(self.review))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["score_scale"], {"min": 0, "max": 5, "step": 0.5}
        )
        self.assertIsNone(response.data["summary_score"])

    def test_scores_are_sent_as_json_numbers(self):
        self.review.criteria_scores = {
            self.relevance.uuid.hex: 3.5,
            self.feasibility.uuid.hex: 4,
        }
        self.review.summary_score = Decimal("4.0")
        self.review.save()
        response = self.client.get(factories.ReviewFactory.get_url(self.review))
        body = json.loads(response.content)
        self.assertEqual(body["summary_score"], 4)
        self.assertEqual(
            body["criteria_scores"],
            {self.relevance.uuid.hex: 3.5, self.feasibility.uuid.hex: 4},
        )

    def test_half_points_and_zero_are_scores(self):
        response = self._patch(
            {
                "criteria_scores": {
                    self.relevance.uuid.hex: 3.5,
                    self.feasibility.uuid.hex: 0,
                }
            }
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.review.refresh_from_db()
        self.assertEqual(
            self.review.criteria_scores,
            {self.relevance.uuid.hex: 3.5, self.feasibility.uuid.hex: 0},
        )
        # 1.75 rounds half up to 2.
        self.assertEqual(self.review.summary_score, Decimal("2"))
        self.assertEqual(response.data["summary_score"], 2)

    def test_a_value_off_the_steps_is_refused(self):
        response = self._patch({"criteria_scores": {self.relevance.uuid.hex: 3.25}})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("steps of 0.5", str(response.data))

    def test_a_single_score_of_zero_is_submitted(self):
        models.WorkflowCriterion.objects.all().delete()
        response = self._submit({"summary_score": 0})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.review.refresh_from_db()
        self.assertEqual(self.review.summary_score, 0)

    def test_a_single_score_above_the_scale_is_refused(self):
        models.WorkflowCriterion.objects.all().delete()
        response = self._submit({"summary_score": 5.5})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("summary_score", response.data)

    def test_the_default_scale_still_refuses_halves_and_zero(self):
        models.Call.objects.filter(pk=self.review.proposal.round.call_id).update(
            review_score_min=1, review_score_max=5, review_score_step=1
        )
        for value in (3.5, 0):
            response = self._patch(
                {"criteria_scores": {self.relevance.uuid.hex: value}}
            )
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, value)
            self.assertIn("whole number from 1 to 5", str(response.data))


class UnratedScoreMigrationTest(test.APITestCase):
    def test_zero_becomes_none_and_back(self):
        unrated = factories.ReviewFactory(summary_score=0)
        rated = factories.ReviewFactory(summary_score=3)
        apps = ProjectState.from_apps(django_apps).apps
        migration.unrated_to_null(apps, None)
        unrated.refresh_from_db()
        rated.refresh_from_db()
        self.assertIsNone(unrated.summary_score)
        self.assertEqual(rated.summary_score, 3)
        migration.null_to_unrated(apps, None)
        unrated.refresh_from_db()
        self.assertEqual(unrated.summary_score, 0)


class ScaleWorkflowCheckTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.step = models.CallWorkflowStep.review_step_for(self.call)

    def codes(self):
        return {f["code"] for f in workflow_checks.check_call(self.call)}

    def test_a_threshold_above_the_highest_score_is_an_error(self):
        self.step.min_score_threshold = Decimal("4.5")
        self.step.is_enabled = True
        self.step.save()
        self.assertNotIn("score_threshold_above_scale", self.codes())
        models.Call.objects.filter(pk=self.call.pk).update(review_score_max=4)
        self.call.refresh_from_db()
        findings = [
            f
            for f in workflow_checks.check_call(self.call)
            if f["code"] == "score_threshold_above_scale"
        ]
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], workflow_checks.ERROR)
        self.assertIn("go up to 4", findings[0]["message"])


class ScaleChecksOnRatingsTest(test.APITestCase):
    """A step scored by the rating questions of a form is not held to the
    call's scale: the questions have their own range."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        form = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.question = checklist_factories.QuestionFactory(
            checklist=form,
            question_type=checklist_enums.QuestionTypes.RATING,
            min_value=1,
            max_value=10,
            required=False,
        )
        self.consensus = self._add_step(
            "scale-consensus",
            "Consensus report",
            21,
            contributor_source="call_role:call_manager",
            outcome_set=OutcomeSets.DONE,
            checklist=form,
        )
        # Reached on the form's 1 to 10, never on the call's 1 to 5.
        decision = factories.CallWorkflowStepFactory(
            call=self.call,
            step="allocation_decision",
            min_score_threshold=Decimal("7"),
            order=22,
            is_enabled=True,
        )
        decision.input_steps.set([self.consensus])

    def _add_step(self, key, name, order, **values):
        models.CallWorkflowStep.make_room(self.call.pk, order)
        return models.CallWorkflowStep.objects.create(
            call=self.call,
            key=key,
            kind=StepKinds.ASSESSMENT,
            name=name,
            order=order,
            is_enabled=True,
            **values,
        )

    def findings(self, code):
        return [f for f in workflow_checks.check_call(self.call) if f["code"] == code]

    def _without_ratings(self):
        self.question.question_type = checklist_enums.QuestionTypes.TEXT_INPUT
        self.question.save()

    def test_a_threshold_read_from_ratings_is_not_held_to_the_scale(self):
        self.assertEqual(self.findings("score_threshold_above_scale"), [])

    def test_a_threshold_read_from_reviews_is(self):
        self._without_ratings()
        self.assertEqual(len(self.findings("score_threshold_above_scale")), 1)

    def test_a_spread_of_ratings_is_not_held_to_the_scale(self):
        self._add_step(
            "scale-follow-up",
            "Follow-up",
            23,
            run_condition={"step": "scale-consensus", "score_spread_above": 6},
        )
        self.assertEqual(self.findings("score_spread_beyond_scale"), [])
        self._without_ratings()
        self.assertEqual(len(self.findings("score_spread_beyond_scale")), 1)

    def _range(self, min_value=None, max_value=None, step_value=None):
        self.question.min_value = min_value
        self.question.max_value = max_value
        self.question.step_value = step_value
        self.question.save()

    def test_ratings_without_a_range_are_held_to_the_scale(self):
        # They take the call's 1 to 5, which a threshold of 7 is above.
        self._range()
        self.assertEqual(len(self.findings("score_threshold_above_scale")), 1)

    def test_a_gate_on_ratings_of_another_range_is_warned_of(self):
        findings = self.findings("ratings_off_call_scale")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]["severity"], workflow_checks.WARNING)
        self.assertEqual(findings[0]["field"], "min_score_threshold")
        self.assertIn("Consensus report", findings[0]["message"])
        self.assertIn(self.question.description, findings[0]["message"])
        self.assertIn("1-5", findings[0]["message"])

    def test_ratings_on_the_calls_scale_are_not_warned_of(self):
        for limits in (
            {},
            {"min_value": 1, "max_value": 5},
            {"min_value": 1, "max_value": 5, "step_value": 1},
        ):
            with self.subTest(limits=limits):
                self._range(**limits)
                self.assertEqual(self.findings("ratings_off_call_scale"), [])

    def test_a_step_of_its_own_is_another_scale(self):
        self._range(1, 5, Decimal("0.5"))
        self.assertEqual(len(self.findings("ratings_off_call_scale")), 1)

    def test_a_spread_on_ratings_of_another_range_is_warned_of(self):
        self._add_step(
            "scale-follow-up",
            "Follow-up",
            23,
            run_condition={"step": "scale-consensus", "score_spread_above": 2},
        )
        fields = {f["field"] for f in self.findings("ratings_off_call_scale")}
        self.assertEqual(fields, {"min_score_threshold", "run_condition"})


class ReportScoresAcrossScalesTest(test.APITestCase):
    """Points of calls with different scales are not averaged together; the
    percentage of the scale is."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.five = self.fixture.call
        self.ten = factories.CallFactory(
            manager=self.five.manager,
            review_score_min=0,
            review_score_max=10,
            review_score_step=1,
        )
        self.proposals = {}
        self.reviewers = {}
        for call, score in ((self.five, 5), (self.ten, 5)):
            call_round = factories.RoundFactory(call=call)
            proposal = factories.ProposalFactory(
                round=call_round, state=ProposalStates.ACCEPTED
            )
            review = factories.ReviewFactory(
                proposal=proposal, state=ReviewStates.SUBMITTED, summary_score=score
            )
            self.proposals[call.pk] = proposal
            self.reviewers[call.pk] = review.reviewer

    def scope(self, *calls):
        return reports.Scope(
            calls=models.Call.objects.filter(pk__in=[c.pk for c in calls])
        )

    def portfolio(self, *calls):
        return reports.portfolio(self.scope(*calls))

    def test_one_call_keeps_its_points(self):
        data = self.portfolio(self.ten)
        self.assertEqual(data["totals"]["mean_score"], 5)
        self.assertEqual(data["totals"]["mean_score_percent"], 50)

    def test_calls_with_different_scales_only_average_the_percentage(self):
        data = self.portfolio(self.five, self.ten)
        self.assertIsNone(data["totals"]["mean_score"])
        # 100% and 50%.
        self.assertEqual(data["totals"]["mean_score_percent"], 75)
        by_call = {row["call_uuid"]: row for row in data["calls"]}
        self.assertEqual(by_call[self.ten.uuid.hex]["mean_score"], 5)

    def test_a_call_without_scored_reviews_adds_no_scale(self):
        unscored = factories.CallFactory(
            manager=self.five.manager,
            review_score_min=0,
            review_score_max=100,
            review_score_step=1,
        )
        data = self.portfolio(self.five, unscored)
        self.assertEqual(data["totals"]["mean_score"], 5)

    def test_a_reviewer_keeps_their_points_on_one_scale(self):
        across = self.reviewers[self.five.pk]
        factories.ReviewFactory(
            proposal=self.proposals[self.ten.pk],
            reviewer=across,
            state=ReviewStates.SUBMITTED,
            summary_score=5,
        )
        rows = {
            row["reviewer_uuid"]: row
            for row in reports.reviewers(self.scope(self.five, self.ten))["reviewers"]
        }
        self.assertIsNone(rows[across.uuid.hex]["mean_score"])
        self.assertEqual(rows[across.uuid.hex]["mean_score_percent"], 75)
        self.assertEqual(rows[self.reviewers[self.ten.pk].uuid.hex]["mean_score"], 5)


class ScaleLockTest(test.APITestCase):
    """A scale change and the scoring of a review hold the call's row, so
    that neither happens under the other."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.review = self.fixture.review
        self.review.state = models.Review.States.IN_REVIEW
        self.review.summary_score = None
        self.review.save()
        self.call = self.review.proposal.round.call
        models.Call.objects.filter(pk=self.call.pk).update(**HALF_POINTS)

    def locks(self, request):
        """``request``'s response, and the rows it locks by table, in order."""
        with capture_row_locks() as captured:
            response = request()
        locked = [
            event.table
            for event in captured.select_events
            if event.table in ("proposal_call", "proposal_review")
        ]
        return response, locked

    def test_a_score_is_checked_against_the_scale_as_saved(self):
        proposal = models.Proposal.objects.select_related("round__call").get(
            pk=self.review.proposal_id
        )
        # Changed since the call was read, as by a manager meanwhile.
        models.Call.objects.filter(pk=self.call.pk).update(
            review_score_min=1, review_score_step=1
        )
        with self.assertRaises(ValidationError):
            serializers.validate_summary_score(proposal, Decimal("3.5"))

    def test_saving_a_score_locks_the_call(self):
        self.client.force_authenticate(self.fixture.reviewer_1)
        response, locked = self.locks(
            lambda: self.client.patch(
                factories.ReviewFactory.get_url(self.review),
                {"summary_score": 3.5},
                format="json",
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("proposal_call", locked)

    def test_changing_the_scale_locks_the_call(self):
        self.client.force_authenticate(self.fixture.staff)
        response, locked = self.locks(
            lambda: self.client.patch(
                factories.CallFactory.get_protected_url(self.call),
                {"review_score_min": 1, "review_score_step": 1},
                format="json",
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn("proposal_call", locked)

    def test_submitting_locks_the_call_before_the_review(self):
        self.client.force_authenticate(self.fixture.reviewer_1)
        with (
            mock.patch(
                "waldur_mastermind.proposal.tasks."
                "notify_call_managers_about_new_review.delay"
            ),
            mock.patch(
                "waldur_mastermind.proposal.tasks."
                "notify_manager_when_reviews_are_completed.delay"
            ),
        ):
            response, locked = self.locks(
                lambda: self.client.post(
                    factories.ReviewFactory.get_url(self.review, "submit"),
                    {"summary_score": 3.5},
                    format="json",
                )
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(locked[:2], ["proposal_call", "proposal_review"])
