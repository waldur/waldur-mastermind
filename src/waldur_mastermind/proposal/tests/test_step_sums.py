"""An overall score on a workflow step's form: a number question that holds
the sum of the step's rating questions."""

from rest_framework import status

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_mastermind.proposal import dry_run, models
from waldur_mastermind.proposal.tests.test_step_rating_scale import StepRatingBase


class StepSumTest(StepRatingBase):
    def setUp(self):
        super().setUp()
        self.second = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Impact",
            question_type=checklist_enums.QuestionTypes.RATING,
            operator="",
            required=True,
            order=1,
        )
        self.total = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Overall score",
            question_type=checklist_enums.QuestionTypes.NUMBER,
            operator="",
            order=2,
        )
        self.total.sum_of.set([self.rating, self.second])

    def stored_total(self, completion):
        answer = completion.get_latest_answers().get(self.total.id)
        return None if answer is None else answer.answer_data

    def test_scoring_the_step_stores_its_overall_score(self):
        response = self.answer(self.rating, 4.5)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.answer(self.second, 3)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        completion = checklist_models.ChecklistCompletion.objects.get(
            checklist=self.form
        )
        self.assertEqual(self.stored_total(completion), 7.5)
        self.assertEqual(
            self.answer(self.total, 10).status_code, status.HTTP_400_BAD_REQUEST
        )

    def test_a_dry_run_leaves_a_sum_to_its_inputs(self):
        # A sum stored as required before such a sum was refused.
        checklist_models.Question.objects.filter(pk=self.total.pk).update(required=True)
        contribution, _ = models.StepContribution.objects.get_or_create(
            proposal_step=self.instance,
            contributor=self.fixture.reviewer_1,
            requested_offering=None,
            review=None,
        )
        run = object.__new__(dry_run._Run)
        run.call = self.call
        run.answer_form(contribution, self.fixture.reviewer_1)
        completion = contribution.ensure_checklist_completion(self.form)
        self.assertEqual(self.stored_total(completion), 10)
