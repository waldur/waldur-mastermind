"""Checklist files uploaded on their own, as multipart, on each proposal form
that takes answers: the compliance checklist, a resource request's
questions, a workflow step's checklist and a round report's form. Each
upload is open to whoever may send the answers it is for."""

from typing import Any

from django.core.files.uploadedfile import SimpleUploadedFile
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_mastermind.proposal.enums import ProposalStates
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_proposal_compliance import (
    ProposalComplianceTestMixin,
)
from waldur_mastermind.proposal.tests.test_request_checklists import (
    RequestChecklistBase,
    request_url,
)
from waldur_mastermind.proposal.tests.test_round_steps import (
    RoundStepTestBase,
    note_url,
)
from waldur_mastermind.proposal.tests.test_step_checklist import (
    StepChecklistTestBase,
)

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
# The part of an upload's response an answer names the file by.
ENTRY_KEYS = ("name", "size", "mime_type", "stored_file_id")


def file_question(checklist):
    return checklist_factories.QuestionFactory(
        checklist=checklist,
        description="Project plan",
        question_type=checklist_enums.QuestionTypes.FILE,
        allowed_file_types=[".pdf"],
        max_file_size_mb=1,
        required=False,
    )


class UploadClientMixin(ApiTestCaseHost):
    file_question: Any

    def upload(self, url, user, question=None, content=PDF, name="plan.pdf"):
        self.client.force_authenticate(user)
        return self.client.post(
            url,
            {
                "question_uuid": str((question or self.file_question).uuid),
                "file": SimpleUploadedFile(name, content),
            },
            format="multipart",
        )

    def send(self, url, user, entry, question=None):
        self.client.force_authenticate(user)
        return self.client.post(
            url,
            [
                {
                    "question_uuid": str((question or self.file_question).uuid),
                    "answer_data": {key: entry[key] for key in ENTRY_KEYS},
                }
            ],
            format="json",
        )


class ComplianceChecklistUploadTest(
    UploadClientMixin, ProposalComplianceTestMixin, test.APITestCase
):
    def setUp(self):
        super().setUp()
        self.file_question = file_question(self.compliance_checklist)
        url = factories.ProposalFactory.get_url(self.fixture.proposal)
        self.upload_url = url + "upload_answer_file/"
        self.submit_url = url + "submit_answers/"

    def test_applicant_uploads_and_names_the_file_in_the_answers(self):
        response = self.upload(self.upload_url, self.fixture.proposal_creator)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        response = self.send(
            self.submit_url, self.fixture.proposal_creator, response.data
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        answer = self.fixture.proposal.checklist_completion.answers.get(
            question=self.file_question
        )
        self.assertEqual(answer.answer_data["name"], "plan.pdf")

    def test_file_over_the_limit_is_refused(self):
        response = self.upload(
            self.upload_url,
            self.fixture.proposal_creator,
            content=PDF + b"\0" * (1024 * 1024),
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("the limit is 1 MB", str(response.data["file"]))

    def test_reviewer_who_may_not_answer_may_not_upload(self):
        self.fixture.proposal.state = ProposalStates.SUBMITTED
        self.fixture.proposal.save()
        factories.ReviewFactory(
            proposal=self.fixture.proposal, reviewer=self.fixture.reviewer_1
        )

        response = self.upload(self.upload_url, self.fixture.reviewer_1)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())

    def test_applicant_may_not_upload_once_submitted(self):
        self.fixture.proposal.state = ProposalStates.SUBMITTED
        self.fixture.proposal.save()

        response = self.upload(self.upload_url, self.fixture.proposal_creator)

        # As submit_answers answers it.
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())


class ResourceRequestUploadTest(UploadClientMixin, RequestChecklistBase):
    def setUp(self):
        super().setUp()
        self.file_question = file_question(self.checklist)

    def test_applicant_uploads_and_names_the_file_in_the_request_answers(self):
        requested_resource = self.new_request()

        response = self.upload(
            request_url(self.proposal, requested_resource, "upload_answer_file"),
            self.applicant,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.send(
            request_url(self.proposal, requested_resource, "submit_answers"),
            self.applicant,
            response.data,
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_file_uploaded_for_one_request_is_refused_for_another(self):
        uploaded_for = self.new_request()
        other = self.new_request()
        entry = self.upload(
            request_url(self.proposal, uploaded_for, "upload_answer_file"),
            self.applicant,
        ).data

        response = self.send(
            request_url(self.proposal, other, "submit_answers"),
            self.applicant,
            entry,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_applicant_may_not_upload_once_submitted(self):
        requested_resource = self.new_request()
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save()

        response = self.upload(
            request_url(self.proposal, requested_resource, "upload_answer_file"),
            self.applicant,
        )

        # As resource_submit_answers answers it.
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())


class StepChecklistUploadTest(UploadClientMixin, StepChecklistTestBase):
    def urls(self):
        upload_url = (
            factories.ProposalFactory.get_url(
                self.proposal, action="upload-step-checklist-answer-file"
            )
            + "?step=expert_review"
        )
        return upload_url, self.write_url

    def test_responsible_reviewer_uploads_and_names_the_file(self):
        self.file_question = file_question(self.checklist)
        upload_url, submit_url = self.urls()

        response = self.upload(upload_url, self.fixture.reviewer_1)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.send(submit_url, self.fixture.reviewer_1, response.data)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_applicant_may_not_upload_to_a_reviewer_step(self):
        self.file_question = file_question(self.checklist)
        upload_url, _ = self.urls()

        response = self.upload(upload_url, self.fixture.proposal_submitted_creator)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_upload_without_a_step_is_refused(self):
        self.file_question = file_question(self.checklist)
        self.client.force_authenticate(self.fixture.reviewer_1)

        response = self.upload(
            factories.ProposalFactory.get_url(
                self.proposal, action="upload-step-checklist-answer-file"
            ),
            self.fixture.reviewer_1,
        )

        self.assertIn(
            response.status_code,
            (status.HTTP_400_BAD_REQUEST, status.HTTP_403_FORBIDDEN),
        )
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())


class RoundReportUploadTest(UploadClientMixin, RoundStepTestBase):
    def setUp(self):
        super().setUp()
        self.file_question = file_question(self.checklist)
        self.open_all()
        self.report = self.report_of(self.chair_a)

    def test_author_uploads_and_names_the_file(self):
        response = self.upload(
            note_url(self.report, "upload_answer_file"), self.chair_a
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

        response = self.send(
            note_url(self.report, "submit_answers"), self.chair_a, response.data
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_only_the_author_uploads(self):
        response = self.upload(
            note_url(self.report, "upload_answer_file"), self.manager
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(checklist_models.UploadedAnswerFile.objects.exists())
