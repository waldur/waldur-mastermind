"""submit_answers takes a list of answers and refuses any other body (#1891)."""

from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import NonObjectBodyMixin
from waldur_core.onboarding import enums
from waldur_core.onboarding.tests import factories
from waldur_core.structure.tests import factories as structure_factories


class SubmitAnswersBodyTest(NonObjectBodyMixin, test.APITestCase):
    def setUp(self):
        self.owner = structure_factories.UserFactory()
        self.question = checklist_factories.QuestionFactory(
            checklist=checklist_factories.ChecklistFactory(
                checklist_type=checklist_enums.ChecklistTypes.ONBOARDING_INTENT_DATA
            ),
            question_type=checklist_enums.QuestionTypes.BOOLEAN,
        )
        verification = factories.OnboardingVerificationFactory(
            user=self.owner,
            status=enums.VerificationStatus.ESCALATED,
            validation_method="",
        )
        self.url = factories.OnboardingVerificationFactory.get_url(
            verification, action="submit_answers"
        )
        self.client.force_authenticate(self.owner)

    def test_a_body_that_is_not_a_list_of_objects_is_refused(self):
        answer = {"question_uuid": self.question.uuid.hex, "answer_data": True}
        for body in ({}, answer, "x", "", 1, True, None, ["x"], [1], [[]], [answer, 1]):
            with self.subTest(body=body):
                response = self.send_json(self.url, body)

                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(response.data, ["Expected a list of answers."])
        self.assertFalse(checklist_models.Answer.objects.exists())

    def test_a_list_of_answers_is_accepted(self):
        response = self.send_json(
            self.url, [{"question_uuid": self.question.uuid.hex, "answer_data": True}]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(
            checklist_models.Answer.objects.filter(question=self.question).exists()
        )
