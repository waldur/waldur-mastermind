"""A call that sums the scores of its criteria, and a step's passing line."""

import csv
import io
from decimal import Decimal
from typing import cast

from django.core import mail
from django.http import StreamingHttpResponse
from django.test import SimpleTestCase
from django.urls import reverse
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_transfer,
    contributions,
    dry_run,
    models,
    panel_exports,
    reports,
    review_scale,
    reviewer_stats,
    step_scores,
    tasks,
    workflow_checks,
    workflow_description,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ContributorSources,
    OutcomeSets,
    ProposalStates,
    ReviewScoreAggregations,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories, fixtures

ReviewScale = review_scale.ReviewScale
SUM = ReviewScoreAggregations.SUM
MEAN = ReviewScoreAggregations.MEAN
ACTIVE = WorkflowStepInstanceStatuses.ACTIVE
CRITERIA = ("Excellence", "Impact", "Implementation")


def scale(low, high, step, aggregation=MEAN):
    return ReviewScale(Decimal(low), Decimal(high), Decimal(step), aggregation)


def evaluated(instance) -> dict:
    """What a step's submitted work scored; the step has a score."""
    found = step_scores.evaluate(instance)
    assert found is not None
    return found


class SummingScaleTest(SimpleTestCase):
    def setUp(self):
        self.scale = scale(0, 5, "0.5", SUM)

    def test_the_maximum_is_the_scales_times_the_criteria(self):
        self.assertEqual(self.scale.total_max(3), 15)
        self.assertEqual(scale(1, 5, 1, SUM).total_min(3), 3)
        # Without criteria the score itself is the only one.
        self.assertEqual(self.scale.total_max(0), 5)
        self.assertEqual(scale(0, 5, "0.5").total_max(3), 5)

    def test_percent_divides_by_the_matching_maximum(self):
        self.assertAlmostEqual(self.scale.percent(Decimal("12.5"), 3), 83.33, 2)
        self.assertEqual(scale(1, 5, 1, SUM).percent(3, 3), 0)

    def test_a_total_is_a_number_the_criteria_can_add_up_to(self):
        self.assertEqual(self.scale.total(12.5, 3), Decimal("12.5"))
        self.assertIsNone(self.scale.total(15.5, 3))
        self.assertIsNone(self.scale.total(12.5, 0))
        self.assertIn("from 0 to 15", self.scale.total_message(3))

    def test_the_scale_says_that_it_sums(self):
        self.assertEqual(str(self.scale), "0-5 in steps of 0.5")
        self.assertIn("summed", self.scale.describe())
        self.assertEqual(ReviewScale.default().describe(), "1-5")

    def test_weights_shift_the_sum_and_not_its_maximum(self):
        criteria = [
            models.WorkflowCriterion(name=str(weight), weight=weight)
            for weight in (2, 1, 1)
        ]
        keys = [contributions.criterion_key(c) for c in criteria]

        def total(*scores):
            return contributions.weighted_review_score(
                criteria, dict(zip(keys, scores)), self.scale
            )

        self.assertEqual(total(5, 5, 5), 15)
        self.assertEqual(total(5, 0, 0), Decimal("7.5"))
        self.assertEqual(total(4, 4.5, 4), Decimal("12.38"))
        # What is scored so far; the rest adds nothing yet.
        self.assertEqual(total(None, 4), 3)
        self.assertIsNone(total())


class SumTestBase(test.APITestCase):
    aggregation = SUM

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        for permission in (PermissionEnum.UPDATE_CALL, PermissionEnum.LIST_CALLS):
            CallRole.MANAGER.add_permission(permission)
        self.manager = self.fixture.call_manager
        self.call.review_score_min = 0
        self.call.review_score_step = Decimal("0.5")
        self.call.review_score_aggregation = self.aggregation
        self.call.save()
        self.proposal = self.fixture.proposal
        self.proposal.state = ProposalStates.IN_REVIEW
        self.proposal.save()
        models.Review.objects.filter(proposal=self.proposal).delete()
        self.step = models.CallWorkflowStep.review_step_for(self.call)
        self.criteria = [
            models.WorkflowCriterion.objects.create(
                workflow_step=self.step, name=name, order=order
            )
            for order, name in enumerate(CRITERIA)
        ]
        self.instance = self.add_instance(self.step)
        self.reviewer = self.fixture.reviewer_1

    def add_instance(self, step, proposal=None):
        return factories.ProposalWorkflowStepInstanceFactory(
            proposal=proposal or self.proposal,
            call_step=step,
            step=step.key,
            order=step.order,
            status=ACTIVE,
        )

    def add_review(self, reviewer=None, state=models.Review.States.IN_REVIEW, **values):
        review = factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=reviewer or self.reviewer,
            state=state,
            **{"summary_score": None, **values},
        )
        models.StepContribution.objects.update_or_create(
            review=review,
            defaults={
                "proposal_step": self.instance,
                "contributor": review.reviewer,
                "status": StepContributionStatuses.SUBMITTED
                if state == models.Review.States.SUBMITTED
                else StepContributionStatuses.PENDING,
            },
        )
        return review

    def scores(self, *values):
        return {c.uuid.hex: v for c, v in zip(self.criteria, values)}

    def submitted(self, *values, reviewer=None):
        scores = self.scores(*values)
        return self.add_review(
            reviewer,
            state=models.Review.States.SUBMITTED,
            criteria_scores=scores,
            summary_score=contributions.weighted_review_score(
                self.criteria, scores, self.call.review_scale
            ),
        )

    def set_line(self, total=10, per_criterion=3, step=None):
        step = step or self.step
        step.passing_score_total = total
        step.passing_score_per_criterion = per_criterion
        step.save()
        for instance in (self.instance, getattr(self, "report", None)):
            if instance is not None:
                instance.refresh_from_db()

    def steps_of(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="workflow_states")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["uuid"]: row for row in response.data}

    def csv(self, action):
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsInstance(response, StreamingHttpResponse)
        text = b"".join(cast(StreamingHttpResponse, response)).decode()
        return list(csv.DictReader(io.StringIO(text)))


class SumReviewTest(SumTestBase):
    def patch(self, review, payload):
        self.client.force_authenticate(self.reviewer)
        return self.client.patch(
            factories.ReviewFactory.get_url(review), payload, format="json"
        )

    def test_a_review_is_the_sum_of_its_criteria(self):
        review = self.add_review()
        response = self.patch(
            review,
            {
                "criteria_scores": self.scores(4, 4.5, 4),
                # As the client last read it: worked out again.
                "summary_score": 7,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary_score"], 12.5)
        self.assertEqual(response.data["summary_score_max"], 15)
        self.assertEqual(response.data["score_aggregation"], SUM)
        self.assertEqual(
            response.data["score_scale"], {"min": 0, "max": 5, "step": 0.5}
        )

    def test_submitting_sums_the_criteria(self):
        review = self.add_review()
        self.client.force_authenticate(self.reviewer)
        response = self.client.post(
            factories.ReviewFactory.get_url(review, "submit"),
            {
                "criteria_scores": self.scores(4, 4.5, 4),
                "summary_score": 4,
                "coi_confirmed": True,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        review.refresh_from_db()
        self.assertEqual(review.summary_score, Decimal("12.5"))

    def test_a_criterion_stays_on_the_scale(self):
        response = self.patch(
            self.add_review(), {"criteria_scores": self.scores(5.5, 4, 4)}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_draft_total_is_held_to_the_sums_range(self):
        review = self.add_review()
        self.assertEqual(self.patch(review, {"summary_score": 12.5}).status_code, 200)
        response = self.patch(review, {"summary_score": 15.5})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("from 0 to 15", str(response.data))

    def test_without_criteria_the_score_is_a_point_of_the_scale(self):
        models.WorkflowCriterion.objects.filter(workflow_step=self.step).delete()
        review = self.add_review()
        response = self.patch(review, {"summary_score": 4.5})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary_score_max"], 5)
        response = self.patch(review, {"summary_score": 6})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_large_sum_fits(self):
        self.call.review_score_max = 100
        self.call.save()
        for number in range(3, 12):
            self.criteria.append(
                models.WorkflowCriterion.objects.create(
                    workflow_step=self.step, name=f"C{number}", order=number
                )
            )
        response = self.patch(
            self.add_review(), {"criteria_scores": self.scores(*[100] * 12)}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["summary_score"], 1200)

    def test_the_mail_gives_both_maximums(self):
        self.call.add_user(self.manager, CallRole.MANAGER)
        review = self.submitted(4, 4.5, 4)
        structure_factories.NotificationFactory(key="proposal.new_review_submitted")
        tasks.notify_call_managers_about_new_review(review.uuid)
        body = "".join(str(m.body) for m in mail.outbox)
        self.assertIn("Score: 12.5/15", body)
        self.assertIn("Impact: 4.5/5", body)
        [reviews_mail] = tasks.reviews_completed_mails(self.proposal)
        context = reviews_mail.context
        self.assertEqual((context["average_score"], context["max_score"]), (12.5, "15"))
        self.assertEqual(context["criterion_max_score"], "5")
        self.assertEqual(context["reviews"][0]["max_score"], "15")


class AggregationSettingTest(SumTestBase):
    aggregation = MEAN

    def patch(self, payload):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call), payload, format="json"
        )

    def test_a_call_averages_unless_set_to_sum(self):
        self.assertEqual(factories.CallFactory().review_score_aggregation, MEAN)
        response = self.patch({"review_score_aggregation": SUM})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["review_score_aggregation"], SUM)

    def test_it_is_locked_with_the_scale(self):
        self.submitted(4, 4, 4)
        response = self.patch({"review_score_aggregation": SUM})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("review_score_aggregation", response.data)
        self.call.refresh_from_db()
        self.assertEqual(self.call.review_score_aggregation, MEAN)

    def test_the_passing_line_stays_open_once_scored(self):
        self.submitted(4, 4, 4)
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CallFactory.get_protected_url(self.call, "workflow_steps")
        response = self.client.patch(
            f"{url}{self.step.uuid.hex}/",
            {"passing_score_total": "3.5", "passing_score_per_criterion": "3"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.step.refresh_from_db()
        self.assertEqual(self.step.passing_score_total, Decimal("3.5"))

    def test_an_averaging_call_reads_as_before(self):
        self.submitted(4, 4.5, 4)
        self.assertEqual(contributions.step_score(self.instance), 4)
        row = self.steps_of(self.manager)[self.instance.uuid.hex]
        self.assertIsNone(row["step_score"])
        header = self.csv("export-proposals")[0]
        self.assertNotIn("Step scores", header)
        self.assertNotIn("Below the passing line", header)
        self.assertNotIn("Maximum score", self.csv("export-reviews")[0])

    def test_an_averaging_call_may_have_a_passing_line(self):
        self.set_line(total=4, per_criterion=4)
        self.submitted(5, 5, 2)
        found = evaluated(self.instance)
        self.assertEqual((found["score"], found["max_score"]), (4, 5))
        self.assertEqual(
            [f["criterion"] for f in found["failures"]], ["Implementation"]
        )

    def test_only_an_assessment_step_has_a_passing_line(self):
        step = models.CallWorkflowStep(
            call=self.call,
            name="Panel",
            kind=StepKinds.DECISION,
            order=90,
            passing_score_total=3,
        )
        with self.assertRaisesRegex(Exception, "passing line"):
            step.full_clean()


class SumFiguresTest(SumTestBase):
    def setUp(self):
        super().setUp()
        self.submitted(4, 4.5, 4)

    def test_the_portfolio_and_reviewer_reports(self):
        scope = reports.Scope(
            calls=models.Call.objects.filter(pk=self.call.pk),
        )
        totals = reports.portfolio(scope)["totals"]
        self.assertEqual(float(totals["mean_score"]), 12.5)
        self.assertEqual(float(totals["mean_score_max"]), 15)
        self.assertEqual(float(totals["mean_score_percent"]), 83.3)

    def test_the_reviewers_own_figures(self):
        figures = reviewer_stats.of_user(self.reviewer)
        self.assertEqual(figures["average_score_given"], 12.5)
        self.assertEqual(figures["average_score_given_max"], 15)
        self.assertEqual(figures["average_score_given_percent"], 83.3)

    def test_sums_of_different_criteria_have_no_mean_in_points(self):
        self.add_review(
            state=models.Review.States.SUBMITTED,
            summary_score=5,
            criteria_scores={},
        )
        figures = reviewer_stats.of_user(self.reviewer)
        self.assertIsNone(figures["average_score_given"])
        self.assertIsNone(figures["average_score_given_max"])
        self.assertEqual(figures["average_score_given_percent"], 91.7)

    def test_the_step_score_spread_and_threshold(self):
        self.assertEqual(contributions.step_score(self.instance), Decimal("12.5"))
        self.submitted(2, 2, 2, reviewer=structure_factories.UserFactory())
        self.assertEqual(contributions.score_spread(self.instance), 6.5)
        self.step.min_score_threshold = 10
        self.step.save()
        self.instance.refresh_from_db()
        gate = workflow_service.score_gate(self.instance)
        self.assertEqual((gate["score"], gate["max_score"]), (9.25, 15))
        self.assertFalse(gate["passes"])

    def test_every_export(self):
        row = self.csv("export-proposals")[0]
        self.assertEqual(row["Average score"], "12.5")
        self.assertEqual(row["Step scores"], f"{self.step.name}: 12.5 / 15")
        self.assertNotIn("Below the passing line", row)
        row = self.csv("export-reviews")[0]
        self.assertEqual((row["Score"], row["Maximum score"]), ("12.5", "15"))
        row = self.csv("export-evaluations")[0]
        self.assertEqual(
            (row["Review score"], row["Maximum review score"]), ("12.5", "15")
        )

    def test_the_step_on_the_proposal(self):
        row = self.steps_of(self.manager)[self.instance.uuid.hex]["step_score"]
        self.assertEqual((row["score"], row["max_score"]), (12.5, 15))
        self.assertIsNone(row["below_passing_line"])


class PassingLineTest(SumTestBase):
    def setUp(self):
        super().setUp()
        self.set_line()

    def test_a_criterion_below_the_line_is_named(self):
        self.submitted(4, 4, 2.5)
        found = evaluated(self.instance)
        self.assertEqual(found["score"], 10.5)
        self.assertTrue(found["below_passing_line"])
        self.assertEqual(
            found["failures"],
            [{"criterion": "Implementation", "score": 2.5, "required": 3}],
        )

    def test_a_proposal_on_the_line_is_not_marked(self):
        self.submitted(3.5, 3.5, 3)
        found = evaluated(self.instance)
        self.assertFalse(found["below_passing_line"])
        self.assertEqual(found["failures"], [])

    def test_a_total_below_the_line(self):
        self.submitted(3, 3, 3)
        self.assertEqual(
            evaluated(self.instance)["failures"],
            [{"criterion": None, "score": 9, "required": 10}],
        )

    def test_reviews_are_averaged(self):
        self.submitted(5, 5, 2)
        self.submitted(5, 5, 4, reviewer=structure_factories.UserFactory())
        self.assertFalse(evaluated(self.instance)["below_passing_line"])

    def test_nothing_is_marked_before_a_score(self):
        self.assertIsNone(step_scores.evaluate(self.instance))

    def test_it_blocks_nothing(self):
        self.submitted(1, 1, 1)
        workflow_service._enforce_step_gates(
            self.proposal, self.instance, WorkflowStepOutcomes.REVIEWED, self.step
        )
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)

    def test_the_mark_is_in_the_exports(self):
        self.submitted(4, 4, 2.5)
        mark = f"{self.step.name}: Implementation 2.5, at least 3 needed"
        self.assertEqual(
            self.csv("export-proposals")[0]["Below the passing line"], mark
        )

    def test_the_panel_sheet_marks_only_for_who_reads_step_scores(self):
        self.submitted(4, 4, 2.5)
        schema = panel_exports.PanelSheetSchema(self.call)
        self.assertIn("Step scores", schema.header())
        self.assertIn("Below the passing line", schema.header())
        cells = schema.proposals.step_score_cells
        self.assertIn("Implementation 2.5", cells(self.proposal, True)[1])
        self.assertEqual(cells(self.proposal, False), ["", ""])

    def test_only_the_call_team_reads_it(self):
        self.submitted(4, 4, 2.5)
        key = self.instance.uuid.hex
        self.assertTrue(
            self.steps_of(self.manager)[key]["step_score"]["below_passing_line"]
        )
        applicant = structure_factories.UserFactory()
        self.proposal.add_user(applicant, ProposalRole.MANAGER)
        self.step.applicant_visible = True
        self.step.save()
        ProposalRole.MANAGER.add_permission(PermissionEnum.LIST_PROPOSALS)
        for user in (applicant, self.reviewer):
            self.assertIsNone(self.steps_of(user)[key]["step_score"])
        self.client.force_authenticate(self.reviewer)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "workflow_steps")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        for step in response.data:
            self.assertIsNone(step["passing_score_total"])
            self.assertIsNone(step["passing_score_per_criterion"])


class PassingLineOnRankingTest(SumTestBase):
    def setUp(self):
        super().setUp()
        self.set_line()
        self.submitted(4, 4, 2.5)
        self.ranking = models.ProposalRanking.objects.create(
            round=self.proposal.round,
            proposal=self.proposal,
            rank=1,
            created_by=self.manager,
        )
        self.panel_member = structure_factories.UserFactory()
        self.call.add_user(self.panel_member, CallRole.PANEL_MEMBER)
        self.url = "http://testserver" + reverse("proposal-ranking-list")

    def rows(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            self.url, {"round_uuid": self.proposal.round.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def csv_rows(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            f"{self.url}export_csv/", {"round_uuid": self.proposal.round.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return list(csv.DictReader(io.StringIO(response.content.decode())))

    def test_the_mark_is_in_the_ranking(self):
        (row,) = self.rows(self.manager)
        (score,) = row["step_scores"]
        self.assertEqual((score["score"], score["max_score"]), (10.5, 15))
        self.assertTrue(score["below_passing_line"])
        self.assertEqual(score["failures"][0]["criterion"], "Implementation")

    def test_the_mark_is_in_the_file(self):
        row = self.csv_rows(self.manager)[0]
        self.assertEqual(row["step_scores"], f"{self.step.name}: 10.5 / 15")
        self.assertIn("Implementation 2.5", row["below_passing_line"])

    def test_a_panel_member_reads_the_ranking_without_it(self):
        (row,) = self.rows(self.panel_member)
        self.assertEqual(row["step_scores"], [])
        self.assertNotIn("below_passing_line", self.csv_rows(self.panel_member)[0])


class FormRatingsTest(SumTestBase):
    """A consolidated report graded on the rating questions of its form."""

    def setUp(self):
        super().setUp()
        self.form = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.questions = [
            checklist_factories.QuestionFactory(
                checklist=self.form,
                description=name,
                question_type=checklist_enums.QuestionTypes.RATING,
                order=order,
                required=False,
            )
            for order, name in enumerate(CRITERIA)
        ]
        models.CallWorkflowStep.make_room(self.call.pk, 50)
        self.report_step = models.CallWorkflowStep.objects.create(
            call=self.call,
            key="consolidated",
            kind=StepKinds.ASSESSMENT,
            name="Consolidated report",
            order=50,
            contributor_source="call_role:call_manager",
            outcome_set=OutcomeSets.DONE,
            checklist=self.form,
        )
        self.report = self.add_instance(self.report_step)

    def write_report(self, *ratings):
        user = structure_factories.UserFactory()
        contribution = factories.StepContributionFactory(
            proposal_step=self.report,
            contributor=user,
            status=StepContributionStatuses.SUBMITTED,
        )
        completion = contribution.ensure_checklist_completion(self.form)
        for question, value in zip(self.questions, ratings):
            checklist_models.Answer.objects.create(
                completion=completion, question=question, user=user, answer_data=value
            )

    def add_sum_question(self):
        question = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Total",
            question_type=checklist_enums.QuestionTypes.NUMBER,
            order=9,
            required=False,
        )
        question.sum_of.set(self.questions)

    def test_the_ratings_add_up(self):
        self.write_report(4, 4.5, 4)
        self.assertEqual(contributions.step_score(self.report), 12.5)
        self.assertEqual(contributions.step_max_score(self.report), 15)

    def test_reports_are_averaged_and_their_spread_is_between_sums(self):
        self.write_report(4, 4, 4)
        self.write_report(5, 5, 5)
        self.assertEqual(contributions.step_score(self.report), 13.5)
        self.assertEqual(contributions.score_spread(self.report), 3)

    def test_the_passing_line_reads_the_ratings(self):
        self.set_line(step=self.report_step)
        self.write_report(4, 4, 2.5)
        self.assertEqual(
            evaluated(self.report)["failures"],
            [{"criterion": "Implementation", "score": 2.5, "required": 3}],
        )

    def test_a_sum_question_is_not_counted_twice(self):
        self.add_sum_question()
        self.write_report(4, 4.5, 4)
        self.assertEqual(contributions.step_score(self.report), 12.5)

    def findings(self, code):
        self.call.refresh_from_db()
        return [f for f in workflow_checks.check_call(self.call) if f["code"] == code]

    def test_a_sum_question_on_an_averaging_call_is_warned_about(self):
        self.add_sum_question()
        self.assertEqual(self.findings("sum_question_on_mean_call"), [])
        models.Call.objects.filter(pk=self.call.pk).update(
            review_score_aggregation=MEAN
        )
        (finding,) = self.findings("sum_question_on_mean_call")
        self.assertEqual(finding["severity"], workflow_checks.WARNING)
        self.assertIn("'Total'", finding["message"])

    def test_a_passing_line_out_of_reach_is_warned_about(self):
        self.set_line(total=15, per_criterion=5, step=self.report_step)
        self.assertEqual(self.findings("passing_line_out_of_reach"), [])
        self.set_line(total=16, per_criterion=5, step=self.report_step)
        self.assertEqual(len(self.findings("passing_line_out_of_reach")), 1)


class SumWorkflowTest(SumTestBase):
    def codes(self):
        self.call.refresh_from_db()
        return {f["code"] for f in workflow_checks.check_call(self.call)}

    def test_a_threshold_is_checked_against_the_sums_maximum(self):
        self.step.min_score_threshold = 15
        self.step.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        self.step.is_enabled = True
        self.step.save()
        self.assertNotIn("score_threshold_above_scale", self.codes())
        self.step.min_score_threshold = Decimal("15.5")
        self.step.save()
        self.assertIn("score_threshold_above_scale", self.codes())

    def test_the_description_and_a_copy_carry_the_settings(self):
        self.set_line(total=Decimal("10"), per_criterion=Decimal("3"))
        document, _ = call_transfer.export_call(self.call)
        self.assertEqual(document["call"]["review_score_aggregation"], SUM)
        copy, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.staff
        )
        self.assertEqual(copy.review_score_aggregation, SUM)
        copied = copy.workflow_steps.get(key=self.step.key)
        self.assertEqual(copied.passing_score_total, 10)
        self.assertEqual(copied.passing_score_per_criterion, 3)
        described = workflow_description.describe_call(self.call)
        self.assertEqual(described["call"]["settings"]["review_score_aggregation"], SUM)
        step = next(s for s in described["steps"] if s["key"] == self.step.key)
        self.assertEqual(Decimal(step["passing_score_total"]), 10)
        self.assertEqual(Decimal(step["passing_score_per_criterion"]), 3)

    def test_example_criterion_scores_add_up(self):
        scale = self.call.review_scale
        for total in (0, 12.5, 15):
            with self.subTest(total=total):
                scores = dry_run._criteria_scores(scale, self.criteria, total)
                self.assertEqual(sum(scores.values()), total)
        self.assertEqual(dry_run._criteria_scores(scale, self.criteria, 20), {})
