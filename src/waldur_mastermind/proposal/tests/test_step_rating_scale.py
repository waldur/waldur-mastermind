"""A workflow step's rating questions scored on the call's review scale.

A rating question that sets no range of its own takes the call's lowest
score, highest score and step; one that sets a range keeps it.
"""

from decimal import Decimal

from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.concurrency import capture_row_locks
from waldur_mastermind.proposal import contributions, dry_run, models, review_scale
from waldur_mastermind.proposal.enums import (
    ProposalStates,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories, fixtures

RATING = checklist_enums.QuestionTypes.RATING


class StepRatingBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        models.Call.objects.filter(pk=self.call.pk).update(
            review_score_min=0, review_score_max=5, review_score_step=Decimal("0.5")
        )
        self.call.refresh_from_db()
        self.proposal = self.fixture.proposal_submitted
        self.proposal.state = ProposalStates.IN_REVIEW
        factories.point_at_step(self.proposal, "expert_review")
        self.proposal.save()

        self.form = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.rating = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Scientific merit",
            question_type=RATING,
            operator="",
            required=True,
        )
        self.call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            step="expert_review",
            checklist=self.form,
            checklist_required=True,
            responsible_role="reviewer",
        )
        self.call_step.full_clean()
        self.instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            step="expert_review",
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )
        self.read_url = (
            factories.ProposalFactory.get_url(self.proposal, action="step-checklist")
            + "?step=expert_review"
        )
        self.write_url = (
            factories.ProposalFactory.get_url(
                self.proposal, action="submit-step-checklist-answers"
            )
            + "?step=expert_review"
        )
        self.client.force_authenticate(self.fixture.reviewer_1)

    def served(self, question):
        response = self.client.get(self.read_url)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        entry = {q["uuid"]: q for q in response.data["questions"]}[str(question.uuid)]
        return tuple(
            None if entry[field] is None else Decimal(entry[field])
            for field in ("min_value", "max_value", "step_value")
        )

    def answer(self, question, value):
        return self.client.post(
            self.write_url,
            [{"question_uuid": question.uuid.hex, "answer_data": value}],
            format="json",
        )


class StepRatingScaleTest(StepRatingBase):
    def test_the_form_shows_the_calls_scale(self):
        self.assertEqual(
            self.served(self.rating), (Decimal(0), Decimal(5), Decimal("0.5"))
        )

    def test_an_answer_on_the_scale_is_taken(self):
        response = self.answer(self.rating, 4.5)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])
        # The question itself keeps no range.
        self.rating.refresh_from_db()
        self.assertIsNone(self.rating.min_value)
        self.assertIsNone(self.rating.step_value)

    def test_an_answer_off_the_scale_is_refused_naming_it(self):
        for value in (4.3, 5.5, -0.5, 6, 7):
            with self.subTest(value=value):
                response = self.answer(self.rating, value)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, value
                )
                self.assertIn(
                    "Enter a number between 0 and 5 in steps of 0.5.",
                    str(response.data),
                )

    def test_a_question_with_its_own_range_keeps_it(self):
        own = checklist_factories.QuestionFactory(
            checklist=self.form,
            question_type=RATING,
            operator="",
            min_value=1,
            max_value=5,
        )
        self.assertEqual(self.served(own), (Decimal(1), Decimal(5), None))
        self.assertEqual(self.answer(own, 5).status_code, status.HTTP_200_OK)
        for value in (0, 4.5):
            with self.subTest(value=value):
                self.assertEqual(
                    self.answer(own, value).status_code,
                    status.HTTP_400_BAD_REQUEST,
                )

    def test_a_huge_answer_is_refused_not_raised(self):
        # A step of its own and no maximum: nothing bounds the answer.
        stepped = checklist_factories.QuestionFactory(
            checklist=self.form, question_type=RATING, operator="", step_value="0.5"
        )
        for value in (1e100, "1e100", -1e100, 10**400):
            with self.subTest(value=str(value)[:10]):
                response = self.answer(stepped, value)
                self.assertEqual(
                    response.status_code, status.HTTP_400_BAD_REQUEST, response.data
                )

    def test_scores_are_read_on_the_calls_scale(self):
        self.assertEqual(self.answer(self.rating, 4.5).status_code, 200)
        self.assertEqual(self.answer(self.rating, 3.5).status_code, 200)
        contribution = models.StepContribution.objects.get(
            proposal_step=self.instance, contributor=self.fixture.reviewer_1
        )
        contribution.status = StepContributionStatuses.SUBMITTED
        contribution.save()
        self.assertEqual(contributions.contribution_scores(self.instance), [3.5])
        self.assertEqual(contributions.step_score(self.instance), 3.5)


class RatingsLockTheScaleTest(StepRatingBase):
    """A rating scored on the call's scale locks it, as a scored review does."""

    def change_scale(self):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call),
            {"review_score_min": 1, "review_score_max": 10, "review_score_step": 1},
            format="json",
        )

    def test_a_rating_on_the_calls_scale_locks_it(self):
        self.assertEqual(self.answer(self.rating, 4.5).status_code, 200)
        self.call.refresh_from_db()
        self.assertTrue(self.call.has_scored_reviews())
        response = self.change_scale()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("rating on a step's form", str(response.data))

    def test_the_call_list_flags_it(self):
        self.assertEqual(self.answer(self.rating, 4.5).status_code, 200)
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(factories.CallFactory.get_protected_list_url())
        flags = {row["uuid"]: row["has_scored_reviews"] for row in response.data}
        self.assertTrue(flags[self.call.uuid.hex])

    def test_a_rating_on_its_own_range_does_not(self):
        self.rating.min_value, self.rating.max_value = 1, 5
        self.rating.save()
        self.assertEqual(self.answer(self.rating, 4).status_code, 200)
        self.assertEqual(self.change_scale().status_code, status.HTTP_200_OK)

    def test_without_ratings_the_scale_may_change(self):
        self.assertEqual(self.change_scale().status_code, status.HTTP_200_OK)

    def test_answers_lock_the_scale_first(self):
        with capture_row_locks() as captured:
            self.assertEqual(self.answer(self.rating, 4.5).status_code, 200)
        captured.assert_order([models.Call, models.Proposal], prefix=True)

    def test_a_form_without_such_ratings_does_not_lock_the_call(self):
        self.rating.min_value, self.rating.max_value = 1, 5
        self.rating.save()
        with capture_row_locks() as captured:
            self.assertEqual(self.answer(self.rating, 4).status_code, 200)
        self.assertNotIn(models.Call._meta.db_table, captured.select_tables)


class TakesCallScaleTest(test.APITestCase):
    def setUp(self):
        self.form = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )

    def question(self, **values):
        values.setdefault("checklist", self.form)
        values.setdefault("question_type", RATING)
        return checklist_factories.QuestionFactory(operator="", **values)

    def test_only_a_rating_of_a_step_form_without_a_range_takes_it(self):
        compliance = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        group = self.question(
            question_type=checklist_enums.QuestionTypes.REPEATING_GROUP
        )
        cases = [
            (self.question(), True),
            (self.question(min_value=1), False),
            (self.question(max_value=10), False),
            (self.question(step_value=1), False),
            (self.question(question_type=checklist_enums.QuestionTypes.NUMBER), False),
            (self.question(checklist=compliance), False),
            (self.question(parent=group), False),
        ]
        call = factories.CallFactory()
        for question, takes in cases:
            with self.subTest(question=question.description):
                self.assertEqual(review_scale.takes_call_scale(question), takes)
                own = (question.min_value, question.max_value, question.step_value)
                self.assertEqual(
                    review_scale.effective_scale(question, call),
                    (
                        call.review_score_min,
                        call.review_score_max,
                        call.review_score_step,
                    )
                    if takes
                    else own,
                )

    def test_a_dry_run_rates_at_the_top_of_the_calls_scale(self):
        # So that a score gate reads the placeholder answer as a pass.
        call = factories.CallFactory(review_score_min=0, review_score_max=10)
        rating = self.question()
        self.assertEqual(
            dry_run.example_answer(review_scale.scaled_question(rating, call)), 10
        )
        own = self.question(min_value=1, max_value=4)
        self.assertEqual(
            dry_run.example_answer(review_scale.scaled_question(own, call)), 4
        )

    def test_a_dry_run_answers_on_a_step_of_the_questions_own(self):
        # No maximum to start from: the placeholder moves onto a step.
        cases = [
            (self.question(step_value=2), 4),
            (self.question(min_value=1, step_value=2), 5),
            (
                self.question(
                    question_type=checklist_enums.QuestionTypes.NUMBER,
                    min_value="0.1",
                    step_value="0.25",
                ),
                0.85,
            ),
            (
                self.question(
                    question_type=checklist_enums.QuestionTypes.NUMBER,
                    min_value="0.5",
                    step_value="0.5",
                    integer_only=True,
                ),
                1,
            ),
        ]
        for question, expected in cases:
            with self.subTest(question=question.description):
                answer = dry_run.example_answer(question)
                self.assertEqual(answer, expected)
                self.assertTrue(question.is_valid_answer(answer), answer)
