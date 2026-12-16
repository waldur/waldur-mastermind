"""A file for an offering user's compliance checklist is uploaded on its
own, by whoever may answer the checklist."""

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import QuestionTypes
from waldur_core.checklist.tests.factories import ChecklistFactory, QuestionFactory
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_core.structure.tests.factories import UserFactory
from waldur_mastermind.marketplace.models import OfferingUser
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests.factories import OfferingUserFactory

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
# The part of an upload's response an answer names the file by.
ENTRY_KEYS = ("name", "size", "mime_type", "stored_file_id")


class OfferingUserAnswerFileUploadTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        checklist = ChecklistFactory(checklist_type="offering_compliance")
        self.question = QuestionFactory(
            checklist=checklist,
            question_type=QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
        )
        offering = factories.OfferingFactory(
            shared=True,
            customer=self.fixture.customer,
            compliance_checklist=checklist,
            plugin_options={"service_provider_can_create_offering_user": True},
        )
        self.offering_user = OfferingUser.objects.create(
            offering=offering, user=self.fixture.user, username="testuser"
        )

    def upload(self, user):
        self.client.force_authenticate(user)
        return self.client.post(
            OfferingUserFactory.get_url(self.offering_user, "upload-answer-file"),
            {
                "question_uuid": self.question.uuid.hex,
                "file": SimpleUploadedFile("certificate.pdf", PDF),
            },
            format="multipart",
        )

    def test_offering_user_uploads_and_names_the_file_in_the_answers(self):
        response = self.upload(self.fixture.user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        response = self.client.post(
            OfferingUserFactory.get_url(self.offering_user, "submit-answers"),
            [
                {
                    "question_uuid": self.question.uuid.hex,
                    "answer_data": {key: response.data[key] for key in ENTRY_KEYS},
                }
            ],
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        answer = checklist_models.Answer.objects.get(question=self.question)
        self.assertEqual(answer.answer_data["name"], "certificate.pdf")

    def test_unrelated_user_does_not_upload(self):
        response = self.upload(UserFactory())

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())
