"""A file for an onboarding checklist question is uploaded on its own, to the
checklist, customer or intent, that holds the question."""

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.onboarding import enums
from waldur_core.structure.tests import factories as structure_factories

from . import factories

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
# The part of an upload's response an answer names the file by.
ENTRY_KEYS = ("name", "size", "mime_type", "stored_file_id")


class OnboardingAnswerFileUploadTest(APITestCase):
    def setUp(self):
        self.owner = structure_factories.UserFactory()
        self.questions = {}
        for checklist_type in (
            checklist_enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA,
            checklist_enums.ChecklistTypes.ONBOARDING_INTENT_DATA,
        ):
            self.questions[checklist_type] = checklist_factories.QuestionFactory(
                checklist=checklist_factories.ChecklistFactory(
                    checklist_type=checklist_type
                ),
                question_type=checklist_enums.QuestionTypes.FILE,
                allowed_file_types=[".pdf"],
            )
        self.verification = factories.OnboardingVerificationFactory(
            user=self.owner,
            status=enums.VerificationStatus.ESCALATED,
            validation_method="",
        )

    def upload(self, question, user=None):
        self.client.force_authenticate(user or self.owner)
        return self.client.post(
            factories.OnboardingVerificationFactory.get_url(
                self.verification, action="upload_answer_file"
            ),
            {
                "question_uuid": str(question.uuid),
                "file": SimpleUploadedFile("registry.pdf", PDF),
            },
            format="multipart",
        )

    def submit(self, question, answer):
        self.client.force_authenticate(self.owner)
        return self.client.post(
            factories.OnboardingVerificationFactory.get_url(
                self.verification, action="submit_answers"
            ),
            [{"question_uuid": str(question.uuid), "answer_data": answer}],
            format="json",
        )

    def test_file_is_uploaded_to_the_checklist_that_holds_the_question(self):
        for checklist_type, question in self.questions.items():
            response = self.upload(question)

            self.assertEqual(response.status_code, status.HTTP_201_CREATED)
            uploaded = checklist_models.UploadedAnswerFile.objects.get(
                file__uuid=response.data["stored_file_id"]
            )
            self.assertEqual(
                uploaded.completion,
                self.verification.get_or_create_checklist_completion(checklist_type),
            )
            self.assertEqual(
                self.submit(
                    question, {key: response.data[key] for key in ENTRY_KEYS}
                ).status_code,
                status.HTTP_200_OK,
            )

    def test_upload_is_refused_once_a_justification_is_reviewed(self):
        factories.OnboardingJustificationFactory(
            verification=self.verification,
            user=self.owner,
            validation_decision=enums.ReviewDecision.APPROVED,
        )
        question = self.questions[
            checklist_enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA
        ]

        response = self.upload(question)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_another_users_verification_is_not_found(self):
        question = self.questions[checklist_enums.ChecklistTypes.ONBOARDING_INTENT_DATA]

        response = self.upload(question, user=structure_factories.UserFactory())

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
