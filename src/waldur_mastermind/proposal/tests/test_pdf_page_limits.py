"""Page limits on PDFs are held at submission as well as on upload: those of a
compliance question's ``max_pdf_pages``, and the call's limit on supporting
documents."""

import contextlib
import io
from collections import OrderedDict
from unittest import mock

import yaml
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from pypdf import PdfWriter
from rest_framework import exceptions, status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_mastermind.proposal import change_requests, models
from waldur_mastermind.proposal.enums import ChangeRequestParts, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.fixtures import ensure_checklist_completion
from waldur_mastermind.proposal.tests.test_change_requests import ChangeRequestBase
from waldur_mastermind.proposal.views import validate_submitted_changes


def pdf(pages):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def set_document_page_limit(call, limit):
    """Write the config row directly, bypassing the API, which
    ConfigurationTest covers."""
    models.CallProposalFieldConfig.objects.filter(call=call).update(
        supporting_documents_max_pdf_pages=limit
    )
    # The reverse one-to-one cache would still hold the old row.
    call.refresh_from_db()


class ForgetfulCache(OrderedDict):
    """A page-count cache that keeps nothing: a file counted twice is read
    twice, where the real cache would hide the second count."""

    def __setitem__(self, key, value):
        pass


@contextlib.contextmanager
def counting_each_read():
    """Yield a mock counting every PDF parsed, the cache that would absorb
    repeats aside."""
    read = mock.Mock(wraps=checklist_models._read_pdf_pages)
    with mock.patch.multiple(
        checklist_models,
        _pdf_page_count_cache=ForgetfulCache(),
        _read_pdf_pages=read,
    ):
        yield read


def content_reads(queries):
    """The queries among ``queries`` that load a stored file's content."""
    return [
        query["sql"] for query in queries if '"media_file"."content"' in query["sql"]
    ]


class PageCountCacheMixin(ApiTestCaseHost):
    """Each test counts afresh: the page counts of a process are kept."""

    def setUp(self):
        super().setUp()
        checklist_models._pdf_page_count_cache.clear()
        self.addCleanup(checklist_models._pdf_page_count_cache.clear)


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class SubmitMixin(PageCountCacheMixin):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.call = self.proposal.round.call
        self.proposal.add_user(self.proposal.created_by, ProposalRole.MANAGER)
        # The no-workflow submission path: DRAFT -> SUBMITTED.
        models.CallWorkflowStep.objects.filter(call=self.call).delete()
        self.client.force_authenticate(self.fixture.staff)

    def submit(self):
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, "submit")
        )

    def assert_draft(self):
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.DRAFT)


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class CompliancePdfPagesTest(SubmitMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.question = self.file_question("Project scope and plan", order=1)
        self.call.compliance_checklist = self.checklist
        self.call.save()
        self.completion = ensure_checklist_completion(self.proposal, self.checklist)

    def file_question(self, description, max_pdf_pages=3, **kwargs):
        kwargs.setdefault("question_type", checklist_enums.QuestionTypes.FILE)
        return checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description=description,
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            max_pdf_pages=max_pdf_pages,
            operator="",
            **kwargs,
        )

    def stored(self, question, content, name="plan.pdf", mime_type="application/pdf"):
        """A file as an answer stores it: in media storage, by its id."""
        return {
            "name": name,
            "size": len(content),
            "mime_type": mime_type,
            "stored_file_id": question._store_file_content(name, content, mime_type),
        }

    def answer(self, question, answer_data):
        return checklist_models.Answer.objects.create(
            completion=self.completion,
            question=question,
            user=self.proposal.created_by,
            answer_data=answer_data,
        )

    def test_a_stored_pdf_over_the_current_limit_refuses_submission(self, _notify):
        # Uploaded while the question allowed more pages.
        self.answer(self.question, self.stored(self.question, pdf(5)))

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                "compliance_checklist": [
                    "“Project scope and plan”: “plan.pdf” has 5 pages, limit 3."
                ]
            },
        )
        self.assert_draft()

    def test_a_compliant_proposal_submits(self, _notify):
        self.answer(self.question, self.stored(self.question, pdf(3)))

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.SUBMITTED)

    def test_each_file_is_counted_once(self, _notify):
        files = self.file_question(
            "Annexes",
            question_type=checklist_enums.QuestionTypes.MULTIPLE_FILES,
            order=2,
        )
        self.answer(self.question, self.stored(self.question, pdf(1)))
        self.answer(
            files,
            [
                self.stored(files, pdf(2), "a.pdf"),
                self.stored(files, pdf(4), "b.pdf"),
            ],
        )

        with (
            counting_each_read() as read,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["compliance_checklist"],
            ["“Annexes”: “b.pdf” has 4 pages, limit 3."],
        )
        # Parsed once each, and loaded from storage once each, one at a time.
        self.assertEqual(read.call_count, 3)
        self.assertEqual(len(content_reads(queries.captured_queries)), 3)

    def test_the_refusal_comes_beside_unanswered_questions(self, _notify):
        required = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Is your research ethical?",
            question_type=checklist_enums.QuestionTypes.BOOLEAN,
            required=True,
            order=2,
        )
        self.answer(self.question, self.stored(self.question, pdf(4)))

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["compliance_checklist"],
            [
                "Answer the required questions of the compliance checklist: "
                "1 unanswered.",
                "“Project scope and plan”: “plan.pdf” has 4 pages, limit 3.",
            ],
        )
        self.assertEqual(
            response.data["unanswered_questions"],
            [{"uuid": required.uuid.hex, "description": required.description}],
        )

    def test_a_file_not_stored_as_pdf_is_not_counted(self, _notify):
        self.answer(
            self.question,
            self.stored(self.question, b"just text", "plan.txt", "text/plain"),
        )

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_question_without_a_limit_is_not_counted(self, _notify):
        self.question.max_pdf_pages = None
        self.question.save()
        self.answer(self.question, self.stored(self.question, pdf(5)))

        with mock.patch.object(checklist_models, "_read_pdf_pages") as read:
            response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        read.assert_not_called()

    def test_an_unreadable_stored_pdf_is_refused_as_on_upload(self, _notify):
        self.answer(
            self.question, self.stored(self.question, b"%PDF-1.7\nnot a pdf at all")
        )

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["compliance_checklist"],
            ["“Project scope and plan”: “plan.pdf” could not be read as a PDF."],
        )

    def test_a_question_hidden_by_its_condition_is_not_counted(self, _notify):
        trigger = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description="Attach a plan?",
            question_type=checklist_enums.QuestionTypes.BOOLEAN,
            order=0,
        )
        checklist_models.QuestionDependency.objects.create(
            question=self.question,
            depends_on_question=trigger,
            required_answer_value=True,
            operator="equals",
        )
        self.answer(trigger, False)
        self.answer(self.question, self.stored(self.question, pdf(5)))

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_submitting_compliance_changes_is_refused_too(self, _notify):
        self.answer(self.question, self.stored(self.question, pdf(5)))

        with self.assertRaises(exceptions.ValidationError) as raised:
            validate_submitted_changes(self.proposal, {ChangeRequestParts.COMPLIANCE})

        self.assertIn("has 5 pages, limit 3", str(raised.exception.detail))


def attach_url(proposal):
    return factories.ProposalFactory.get_url(proposal, action="attach_document")


class SupportingDocumentUploadTest(PageCountCacheMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.client.force_authenticate(self.fixture.staff)
        set_document_page_limit(self.proposal.round.call, 3)

    def attach(self, name, content):
        return self.client.post(
            attach_url(self.proposal),
            {"file": SimpleUploadedFile(name, content)},
            format="multipart",
        )

    def test_a_pdf_over_the_limit_is_refused(self):
        response = self.attach("annex.pdf", pdf(4))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [str(message) for message in response.data["file"]],
            [
                "The supporting document “annex.pdf” has 4 pages; this call "
                "accepts at most 3."
            ],
        )
        self.assertFalse(self.proposal.proposaldocumentation_set.exists())

    def test_a_pdf_within_the_limit_is_accepted(self):
        response = self.attach("annex.pdf", pdf(3))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.proposaldocumentation_set.count(), 1)

    def test_an_unreadable_pdf_is_refused(self):
        response = self.attach("annex.pdf", b"%PDF-1.7\nnot a pdf at all")

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("could not be read as a PDF", str(response.data["file"]))

    def test_a_document_in_another_format_is_not_counted(self):
        with mock.patch.object(checklist_models, "_read_pdf_pages") as read:
            response = self.attach(
                "annex.png",
                bytes.fromhex(
                    "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
                    "890000000d49444154789c63606060f80f0001040100a0d5a7660000000049454e"
                    "44ae426082"
                ),
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        read.assert_not_called()

    def test_a_call_without_a_limit_does_not_count(self):
        set_document_page_limit(self.proposal.round.call, None)

        with mock.patch.object(checklist_models, "_read_pdf_pages") as read:
            response = self.attach("annex.pdf", pdf(40))

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        read.assert_not_called()


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class SupportingDocumentSubmitTest(SubmitMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        # Attached while the call set no limit.
        models.ProposalDocumentation.objects.create(
            proposal=self.proposal, file=SimpleUploadedFile("annex.pdf", pdf(4))
        )

    def test_a_document_over_the_limit_refuses_submission(self, _notify):
        set_document_page_limit(self.call, 3)

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            [
                "The supporting document “annex.pdf” has 4 pages; this call "
                "accepts at most 3."
            ],
        )
        self.assert_draft()

    def test_a_document_within_the_limit_submits(self, _notify):
        set_document_page_limit(self.call, 4)

        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_call_without_a_limit_submits(self, _notify):
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_limit_set_on_a_live_call_catches_existing_drafts(self, _notify):
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(self.call),
            {"proposal_field_config": {"supporting_documents_max_pdf_pages": 3}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.client.force_authenticate(self.fixture.staff)
        response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("has 4 pages", str(response.data))
        self.assert_draft()

    def test_each_document_is_counted_once(self, _notify):
        models.ProposalDocumentation.objects.create(
            proposal=self.proposal, file=SimpleUploadedFile("budget.pdf", pdf(2))
        )
        set_document_page_limit(self.call, 3)

        with (
            counting_each_read() as read,
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.submit()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            [
                "The supporting document “annex.pdf” has 4 pages; this call "
                "accepts at most 3."
            ],
        )
        # Parsed once each, and loaded from storage once each, one at a time.
        self.assertEqual(read.call_count, 2)
        self.assertEqual(len(content_reads(queries.captured_queries)), 2)

    def test_submitting_document_changes_is_refused_too(self, _notify):
        set_document_page_limit(self.call, 3)

        with self.assertRaises(exceptions.ValidationError) as raised:
            validate_submitted_changes(self.proposal, {ChangeRequestParts.DOCUMENTS})

        self.assertIn("has 4 pages", str(raised.exception.detail))


class ResubmissionTest(PageCountCacheMixin, ChangeRequestBase):
    """Submitting the changes asked of the applicant holds the limits as a
    submission does, and counts the pages before it locks the proposal."""

    def setUp(self):
        super().setUp()
        # Attached while the call set no limit.
        models.ProposalDocumentation.objects.create(
            proposal=self.proposal, file=SimpleUploadedFile("annex.pdf", pdf(4))
        )
        set_document_page_limit(self.call, 3)

    def add_compliance_file(self, pages):
        checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        question = checklist_factories.QuestionFactory(
            checklist=checklist,
            description="Project scope and plan",
            question_type=checklist_enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            max_pdf_pages=3,
            operator="",
        )
        self.call.compliance_checklist = checklist
        self.call.save()
        content = pdf(pages)
        checklist_models.Answer.objects.create(
            completion=ensure_checklist_completion(self.proposal, checklist),
            question=question,
            user=self.applicant,
            answer_data={
                "name": "plan.pdf",
                "size": len(content),
                "mime_type": "application/pdf",
                "stored_file_id": question._store_file_content(
                    "plan.pdf", content, "application/pdf"
                ),
            },
        )

    def assert_request_open(self):
        self.assertTrue(change_requests.open_applicant_requests(self.proposal).exists())

    def test_a_document_over_the_limit_refuses_the_changes(self):
        response = self.request_changes(parts=["documents"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.submit_changes()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            [
                "The supporting document “annex.pdf” has 4 pages; this call "
                "accepts at most 3."
            ],
        )
        self.assert_request_open()

    def test_a_compliance_file_over_the_limit_refuses_the_changes(self):
        self.add_compliance_file(pages=5)
        response = self.request_changes(parts=["compliance"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        response = self.submit_changes()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data,
            {
                "compliance_checklist": [
                    "“Project scope and plan”: “plan.pdf” has 5 pages, limit 3."
                ]
            },
        )
        self.assert_request_open()

    def test_a_part_left_locked_is_not_counted(self):
        response = self.request_changes(parts=["field:project_summary"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        with mock.patch.object(checklist_models, "_read_pdf_pages") as read:
            response = self.submit_changes()

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        read.assert_not_called()

    def test_pages_are_counted_before_the_proposal_is_locked(self):
        self.add_compliance_file(pages=5)
        self.request_changes(parts=["documents", "compliance"])
        real_read = checklist_models._read_pdf_pages
        locked_at_read = []

        def read(content):
            locked_at_read.append(
                any(
                    "FOR UPDATE" in query["sql"]
                    and '"proposal_proposal"' in query["sql"]
                    for query in queries.captured_queries
                )
            )
            return real_read(content)

        with (
            CaptureQueriesContext(connection) as queries,
            mock.patch.object(checklist_models, "_read_pdf_pages", side_effect=read),
        ):
            response = self.submit_changes()

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(locked_at_read, [False, False])


class ConfigurationTest(test.APITestCase):
    """The fixture's call already has proposals; ``new_call`` has none."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.call.add_user(self.fixture.call_manager, CallRole.MANAGER)

    def patch(self, limit, user="call_manager", call=None):
        self.client.force_authenticate(getattr(self.fixture, user))
        return self.client.patch(
            factories.CallFactory.get_protected_url(call or self.call),
            {"proposal_field_config": {"supporting_documents_max_pdf_pages": limit}},
            format="json",
        )

    def stored(self, call=None):
        return models.CallProposalFieldConfig.objects.get(
            call=call or self.call
        ).supporting_documents_max_pdf_pages

    def test_a_new_call_sets_no_limit(self):
        self.assertIsNone(self.stored(factories.CallFactory()))

    def test_a_call_without_proposals_sets_a_limit(self):
        call = self.fixture.new_call

        response = self.patch(10, user="staff", call=call)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(call), 10)
        self.assertEqual(
            response.data["proposal_field_config"][
                "supporting_documents_max_pdf_pages"
            ],
            10,
        )

    def test_a_limit_below_one_is_refused(self):
        call = self.fixture.new_call

        response = self.patch(0, user="staff", call=call)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIsNone(self.stored(call))

    def test_setting_or_lowering_is_accepted_with_proposals(self):
        response = self.patch(10)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), 10)

        response = self.patch(5)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), 5)

    def test_raising_or_removing_is_accepted_with_proposals(self):
        set_document_page_limit(self.call, 10)

        response = self.patch(20)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored(), 20)

        response = self.patch(None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self.stored())


class CopyTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        set_document_page_limit(self.call, 10)
        self.client.force_authenticate(self.fixture.staff)

    def test_duplicate_keeps_the_limit(self):
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "duplicate"),
            {"name": "Copy of the call"},
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = models.CallProposalFieldConfig.objects.get(
            call__uuid=response.data["uuid"]
        )
        self.assertEqual(config.supporting_documents_max_pdf_pages, 10)

    def test_export_and_import_keep_the_limit(self):
        response = self.client.post(
            factories.CallFactory.get_protected_url(self.call, "export_call"),
            {},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        exported = response.data["export_data"]
        self.assertEqual(
            exported["proposal_field_config"]["supporting_documents_max_pdf_pages"],
            10,
        )

        response = self.client.post(
            factories.CallFactory.get_protected_list_url("import_call"),
            {
                "manager": self.fixture.manager.uuid.hex,
                "call_data": yaml.safe_dump(exported),
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        config = models.CallProposalFieldConfig.objects.get(
            call__uuid=response.data["call_uuid"]
        )
        self.assertEqual(config.supporting_documents_max_pdf_pages, 10)
