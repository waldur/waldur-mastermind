"""A page limit on PDF files uploaded to FILE and MULTIPLE_FILES questions."""

import base64
import io
import subprocess
from unittest import mock

from django.test import TestCase
from pypdf import PdfWriter, apply_configuration
from rest_framework import status, test

from waldur_core.checklist import enums, models, pdf_pages, serializers
from waldur_core.checklist.enums import ChecklistTypes
from waldur_core.checklist.tests import factories
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures


def pdf(pages, password=None):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=200, height=200)
    if password is not None:
        writer.encrypt(password, algorithm="AES-256")
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def upload(content, name="plan.pdf"):
    return {"name": name, "content": base64.b64encode(content).decode()}


class PageCountCacheMixin(ApiTestCaseHost):
    """Each test counts afresh: the page counts of a process are kept."""

    def setUp(self):
        super().setUp()
        models._pdf_page_count_cache.clear()
        self.addCleanup(models._pdf_page_count_cache.clear)


class PdfPageLimitAnswerTest(PageCountCacheMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.checklist = factories.ChecklistFactory()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def question(self, question_type=enums.QuestionTypes.FILE, **kwargs):
        kwargs.setdefault("max_pdf_pages", 3)
        return factories.QuestionFactory(
            checklist=self.checklist,
            description="Project plan",
            question_type=question_type,
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            operator="",
            **kwargs,
        )

    def validate(self, question, answer_data):
        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": question.uuid.hex, "answer_data": answer_data},
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def test_pdf_at_or_under_the_limit_is_accepted(self):
        question = self.question()
        for pages in (1, 3):
            with self.subTest(pages=pages):
                serializer, valid = self.validate(question, upload(pdf(pages)))
                self.assertTrue(valid, serializer.errors)

    def test_pdf_over_the_limit_is_refused_with_the_count(self):
        question = self.question()
        serializer, valid = self.validate(question, upload(pdf(4)))
        self.assertFalse(valid)
        message = str(serializer.errors)
        self.assertIn("“plan.pdf” has 4 pages, limit 3.", message)
        self.assertIn("Project plan", message)
        # The refusal does not echo the uploaded content back.
        self.assertNotIn(upload(pdf(4))["content"][:40], message)

    def test_each_file_of_a_multiple_files_answer_is_counted(self):
        question = self.question(enums.QuestionTypes.MULTIPLE_FILES)
        serializer, valid = self.validate(
            question, [upload(pdf(1), "a.pdf"), upload(pdf(5), "b.pdf")]
        )
        self.assertFalse(valid)
        self.assertIn("“b.pdf” has 5 pages, limit 3.", str(serializer.errors))

    def test_password_protected_pdf_is_refused_clearly(self):
        question = self.question()
        serializer, valid = self.validate(question, upload(pdf(1, password="s")))
        self.assertFalse(valid)
        self.assertIn("protected by a password", str(serializer.errors))

    def test_pdf_locked_only_against_editing_is_counted(self):
        question = self.question()
        serializer, valid = self.validate(question, upload(pdf(2, password="")))
        self.assertTrue(valid, serializer.errors)

    def test_unreadable_pdf_is_refused_clearly(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            description="Project plan",
            question_type=enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            operator="",
            max_pdf_pages=3,
        )
        serializer, valid = self.validate(
            question, upload(b"%PDF-1.7\nthis is not a pdf at all")
        )
        self.assertFalse(valid)
        self.assertIn("could not be read as a PDF", str(serializer.errors))

    def test_other_file_errors_name_the_file_and_the_reason(self):
        question = self.question(max_pdf_pages=None, max_file_size_mb=1)
        for answer, message in (
            (upload(pdf(1), "plan.docx"), "“plan.docx”: files of type .docx"),
            (upload(pdf(1) + b"%" * 2 * 1024 * 1024), "“plan.pdf” is 2.0 MB"),
            ({"name": "plan.pdf", "content": "%%%"}, "not base64 encoded"),
        ):
            with self.subTest(message=message):
                serializer, valid = self.validate(question, answer)
                self.assertFalse(valid)
                self.assertIn(message, str(serializer.errors))

    def test_a_parse_over_its_limits_is_refused_as_unreadable(self):
        question = self.question()
        for side_effect in (
            subprocess.TimeoutExpired("python", 10),
            # Killed by its CPU limit.
            mock.Mock(returncode=-24, stdout=b""),
        ):
            with self.subTest(side_effect=side_effect):
                run = mock.Mock(
                    side_effect=side_effect
                    if isinstance(side_effect, Exception)
                    else None,
                    return_value=side_effect,
                )
                with mock.patch.object(models.subprocess, "run", run):
                    serializer, valid = self.validate(question, upload(pdf(1)))
                self.assertFalse(valid)
                self.assertIn("could not be read as a PDF", str(serializer.errors))

    def test_the_counter_runs_isolated_with_limits(self):
        with mock.patch.object(models.subprocess, "run", wraps=subprocess.run) as run:
            self.assertEqual(models.count_pdf_pages(pdf(2), "a.pdf"), 2)
        command = run.call_args.args[0]
        self.assertEqual(command[1], "-I")
        self.assertTrue(command[2].endswith("checklist/pdf_pages.py"))
        self.assertEqual(run.call_args.kwargs["timeout"], 10)

    def test_every_limit_set_on_a_parse_is_one_pypdf_knows(self):
        # An unknown name would make every parse fail as unreadable.
        with apply_configuration(**pdf_pages.limits(1024)):
            pass

    def test_a_definite_count_is_kept_and_a_failed_one_is_not(self):
        content = pdf(2)
        failed = mock.Mock(return_value=mock.Mock(returncode=-24, stdout=b""))
        with mock.patch.object(models.subprocess, "run", failed):
            for _ in range(2):
                with self.assertRaises(ValueError):
                    models.count_pdf_pages(content, "a.pdf")
        self.assertEqual(failed.call_count, 2)
        with mock.patch.object(models.subprocess, "run", wraps=subprocess.run) as run:
            for _ in range(2):
                self.assertEqual(models.count_pdf_pages(content, "a.pdf"), 2)
        self.assertEqual(run.call_count, 1)
        locked = pdf(1, password="secret")
        with mock.patch.object(models.subprocess, "run", wraps=subprocess.run) as run:
            for name in ("a.pdf", "b.pdf"):
                with self.assertRaisesMessage(ValueError, f"“{name}” is protected"):
                    models.count_pdf_pages(locked, name)
        self.assertEqual(run.call_count, 1)

    def test_without_a_limit_any_page_count_is_accepted(self):
        question = self.question(max_pdf_pages=None)
        serializer, valid = self.validate(question, upload(pdf(30)))
        self.assertTrue(valid, serializer.errors)


class PdfPageLimitSubmitTest(PageCountCacheMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.checklist = factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROJECT_METADATA
        )
        self.question = factories.QuestionFactory(
            checklist=self.checklist,
            description="Project plan",
            question_type=enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            operator="",
            max_pdf_pages=3,
        )
        self.fixture = structure_fixtures.ProjectFixture()
        self.fixture.customer.project_metadata_checklist = self.checklist
        self.fixture.customer.save()
        self.client.force_authenticate(self.fixture.owner)

    def submit(self, content):
        return self.client.post(
            structure_factories.ProjectFactory.get_url(
                self.fixture.project, action="submit_answers"
            ),
            [
                {
                    "question_uuid": str(self.question.uuid),
                    "answer_data": upload(content),
                }
            ],
            format="json",
        )

    def test_a_file_is_counted_once_and_stored(self):
        with mock.patch.object(models.subprocess, "run", wraps=subprocess.run) as run:
            response = self.submit(pdf(2))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(run.call_count, 1)
        answer = models.Answer.objects.get(question=self.question)
        self.assertIn("stored_file_id", answer.answer_data)

    def test_a_file_over_the_limit_is_not_stored(self):
        response = self.submit(pdf(4))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("has 4 pages, limit 3", str(response.data))
        self.assertFalse(models.Answer.objects.filter(question=self.question).exists())


class PdfPageLimitAdminTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.client.force_authenticate(self.fixture.staff)
        self.checklist = factories.ChecklistFactory()
        self.url = factories.QuestionFactory.get_admin_list_url()

    def create(self, **fields):
        return self.client.post(
            self.url,
            {
                "description": "Project plan",
                "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
                "question_type": enums.QuestionTypes.FILE,
                **fields,
            },
            format="json",
        )

    def test_limit_is_stored_on_a_pdf_only_question(self):
        for types in (
            {"allowed_file_types": [".pdf"]},
            {"allowed_mime_types": ["application/pdf"]},
            {"allowed_file_types": [".PDF"], "allowed_mime_types": ["application/pdf"]},
        ):
            with self.subTest(types=types):
                response = self.create(max_pdf_pages=10, **types)
                self.assertEqual(
                    response.status_code, status.HTTP_201_CREATED, response.data
                )
                self.assertEqual(response.data["max_pdf_pages"], 10)

    def test_limit_is_refused_unless_the_question_is_pdf_only(self):
        for fields in (
            {},
            {"allowed_file_types": [".pdf", ".docx"]},
            {"allowed_mime_types": ["application/pdf", "image/*"]},
        ):
            with self.subTest(fields=fields):
                response = self.create(max_pdf_pages=10, **fields)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_limit_is_refused_on_other_question_types(self):
        response = self.create(
            max_pdf_pages=10, question_type=enums.QuestionTypes.TEXT_INPUT
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_widening_the_types_of_a_limited_question_is_refused(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            operator="",
            max_pdf_pages=10,
        )
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"allowed_file_types": [".pdf", ".docx"]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
