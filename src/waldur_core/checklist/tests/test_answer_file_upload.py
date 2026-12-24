"""A checklist file is uploaded on its own, as multipart, and named by its
stored_file_id in the answers sent to submit_answers afterwards."""

import base64
import datetime
import os

from django.contrib.contenttypes.models import ContentType
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import models, tasks
from waldur_core.checklist.enums import ChecklistTypes, QuestionTypes
from waldur_core.checklist.tests import factories
from waldur_core.checklist.tests.test_pdf_page_limit import pdf
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.media import models as media_models
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures


def _pdf_bytes():
    path = os.path.join(os.path.dirname(__file__), "minimal_word_file.pdf")
    with open(path, "rb") as f:
        return f.read()


def _entry(uploaded):
    """The part of an upload's response an answer names the file by."""
    return {
        key: uploaded[key] for key in ("name", "size", "mime_type", "stored_file_id")
    }


def _pdf(name="plan.pdf"):
    return SimpleUploadedFile(name, _pdf_bytes(), content_type="application/pdf")


class AnswerFileUploadMixin(ApiTestCaseHost):
    def setUp(self):
        self.checklist = factories.ChecklistFactory(
            checklist_type=ChecklistTypes.PROJECT_METADATA
        )
        self.question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=QuestionTypes.MULTIPLE_FILES,
            allowed_file_types=[".pdf"],
            allowed_mime_types=["application/pdf"],
            max_file_size_mb=1,
            max_files_count=2,
        )
        self.fixture = self._project_fixture()
        self.user = self.fixture.owner

    def _project_fixture(self):
        fixture = structure_fixtures.ProjectFixture()
        fixture.customer.project_metadata_checklist = self.checklist
        fixture.customer.save()
        return fixture

    def _completion(self, fixture):
        return models.ChecklistCompletion.objects.get(
            checklist=self.checklist,
            scope_content_type=ContentType.objects.get_for_model(fixture.project),
            scope_object_id=fixture.project.id,
        )

    def _upload(self, upload, question=None, fixture=None, user=None):
        fixture = fixture or self.fixture
        self.client.force_authenticate(user or self.user)
        return self.client.post(
            structure_factories.ProjectFactory.get_url(
                fixture.project, action="upload_answer_file"
            ),
            {
                "question_uuid": str((question or self.question).uuid),
                "file": upload,
            },
            format="multipart",
        )

    def _submit(self, answer_data, question=None, fixture=None, user=None):
        fixture = fixture or self.fixture
        self.client.force_authenticate(user or self.user)
        return self.client.post(
            structure_factories.ProjectFactory.get_url(
                fixture.project, action="submit_answers"
            ),
            [
                {
                    "question_uuid": str((question or self.question).uuid),
                    "answer_data": answer_data,
                }
            ],
            format="json",
        )


class AnswerFileUploadTest(AnswerFileUploadMixin, test.APITestCase):
    def test_upload_returns_the_entry_an_answer_names_the_file_by(self):
        response = self._upload(_pdf())

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        entry = response.data
        self.assertEqual(entry["name"], "plan.pdf")
        self.assertEqual(entry["size"], len(_pdf_bytes()))
        self.assertEqual(entry["mime_type"], "application/pdf")
        stored = media_models.File.objects.get(uuid=entry["stored_file_id"])
        self.assertEqual(bytes(stored.content), _pdf_bytes())
        self.assertEqual(entry["limit"], 2)
        self.assertEqual(entry["discarded"], [])

    def test_uploaded_file_is_accepted_by_submit_answers_for_the_same_completion(
        self,
    ):
        entry = _entry(self._upload(_pdf()).data)

        response = self._submit([entry])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        answer = self._completion(self.fixture).answers.get(user=self.user)
        self.assertEqual(answer.answer_data, [entry])
        download = self.client.get(
            reverse("media", kwargs={"uuid": entry["stored_file_id"]})
        )
        self.assertEqual(download.status_code, status.HTTP_200_OK)

    def test_uploaded_file_is_refused_by_submit_answers_for_another_completion(
        self,
    ):
        entry = _entry(self._upload(_pdf()).data)
        other = self._project_fixture()

        response = self._submit([entry], fixture=other, user=other.owner)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self._completion(other).answers.exists())

    def test_uploaded_file_is_refused_for_another_question(self):
        entry = _entry(self._upload(_pdf()).data)
        other_question = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.FILE
        )

        response = self._submit(entry, question=other_question)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_uploaded_file_is_refused_for_another_user(self):
        entry = _entry(self._upload(_pdf()).data)

        response = self._submit([entry], user=self.fixture.manager)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_file_over_the_size_limit_is_refused_naming_the_limit(self):
        big = SimpleUploadedFile(
            "big.pdf", _pdf_bytes() + b"\0" * (1024 * 1024), "application/pdf"
        )

        response = self._upload(big)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("the limit is 1 MB", str(response.data["file"]))
        self.assertFalse(models.UploadedAnswerFile.objects.exists())

    def test_file_of_a_type_not_allowed_is_refused_naming_the_type(self):
        text = SimpleUploadedFile("notes.txt", b"plain text", "text/plain")

        response = self._upload(text)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(".txt", str(response.data["file"]))
        self.assertFalse(models.UploadedAnswerFile.objects.exists())

    def test_content_of_a_type_not_allowed_is_refused_naming_the_type(self):
        disguised = SimpleUploadedFile("plan.pdf", b"plain text", "application/pdf")

        response = self._upload(disguised)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("text/plain", str(response.data["file"]))

    def test_pdf_over_the_page_limit_is_refused_naming_the_limit(self):
        self.question.max_pdf_pages = 1
        self.question.save()
        models._pdf_page_count_cache.clear()
        self.addCleanup(models._pdf_page_count_cache.clear)

        response = self._upload(SimpleUploadedFile("long.pdf", pdf(2)))

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("limit 1", str(response.data["file"]))

    def test_question_that_takes_no_files_is_refused(self):
        text_question = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.TEXT_INPUT
        )

        response = self._upload(_pdf(), question=text_question)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("question_uuid", response.data)

    def test_question_of_another_checklist_is_refused(self):
        foreign = factories.QuestionFactory(question_type=QuestionTypes.FILE)

        response = self._upload(_pdf(), question=foreign)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("question_uuid", response.data)

    def test_upload_needs_the_permission_submit_answers_needs(self):
        # Support reads the checklist but does not answer it.
        response = self._upload(_pdf(), user=self.fixture.global_support)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(models.UploadedAnswerFile.objects.exists())

    def test_unnamed_uploads_beyond_what_one_answer_holds_are_discarded(self):
        first = self._upload(_pdf("first.pdf")).data
        second = self._upload(_pdf("second.pdf")).data
        self.assertEqual(second["discarded"], [])

        third = self._upload(_pdf("third.pdf")).data

        self.assertEqual(third["limit"], 2)
        self.assertEqual(
            third["discarded"],
            [{"stored_file_id": first["stored_file_id"], "name": "first.pdf"}],
        )
        self.assertFalse(
            media_models.File.objects.filter(uuid=first["stored_file_id"]).exists()
        )
        response = self._submit([_entry(second), _entry(third)])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_discarded_upload_is_refused_saying_it_was_replaced(self):
        first = self._upload(_pdf("first.pdf")).data
        self._upload(_pdf("second.pdf"))
        third = self._upload(_pdf("third.pdf")).data

        response = self._submit([_entry(first), _entry(third)])

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = str(response.data)
        self.assertIn("“first.pdf”: replaced by a newer upload", message)
        self.assertIn("at most 2 unsaved file(s)", message)
        self.assertFalse(self._completion(self.fixture).answers.exists())

    def test_discarded_upload_of_another_user_is_refused_as_foreign(self):
        first = self._upload(_pdf("first.pdf")).data
        for name in ("second.pdf", "third.pdf"):
            self._upload(_pdf(name))

        response = self._submit([_entry(first)], user=self.fixture.manager)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("replaced", str(response.data))

    def test_files_an_answer_names_are_not_dropped(self):
        named = _entry(self._upload(_pdf("named.pdf")).data)
        self._submit([named])
        for name in ("a.pdf", "b.pdf", "c.pdf"):
            self._upload(_pdf(name))

        self.assertTrue(
            media_models.File.objects.filter(uuid=named["stored_file_id"]).exists()
        )

    def test_single_file_question_keeps_the_latest_unnamed_upload(self):
        single = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.FILE
        )
        first = self._upload(_pdf("first.pdf"), question=single).data
        second = self._upload(_pdf("second.pdf"), question=single).data

        self.assertEqual(second["limit"], 1)
        self.assertEqual([file["name"] for file in second["discarded"]], ["first.pdf"])
        response = self._submit(_entry(first), question=single)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("replaced by a newer upload", str(response.data))
        self.assertEqual(
            self._submit(_entry(second), question=single).status_code,
            status.HTTP_200_OK,
        )

    def test_question_without_a_file_count_limit_discards_nothing(self):
        self.question.max_files_count = None
        self.question.save()

        uploads = [self._upload(_pdf(f"{n}.pdf")).data for n in range(3)]

        self.assertIsNone(uploads[-1]["limit"])
        self.assertEqual([upload["discarded"] for upload in uploads], [[], [], []])

    def test_only_the_entry_keys_of_an_uploaded_file_are_saved(self):
        uploaded = dict(self._upload(_pdf()).data)
        sent = {**uploaded, "url": "https://example.com/plan.pdf"}
        self.assertIn("discarded", sent)

        response = self._submit(
            [
                sent,
                {
                    "name": "inline.pdf",
                    "content": base64.b64encode(_pdf_bytes()).decode(),
                },
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        stored, inline = self._completion(self.fixture).answers.get().answer_data
        self.assertEqual(stored, _entry(uploaded))
        self.assertEqual(set(inline), {"name", "size", "mime_type", "stored_file_id"})
        self.assertEqual(inline["name"], "inline.pdf")

    def test_only_the_entry_keys_of_a_single_file_are_saved(self):
        single = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.FILE
        )
        uploaded = dict(self._upload(_pdf(), question=single).data)

        response = self._submit(uploaded, question=single)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        answer = self._completion(self.fixture).answers.get(question=single)
        self.assertEqual(answer.answer_data, _entry(uploaded))

    def test_base64_answers_still_work(self):
        response = self._submit(
            [
                {
                    "name": "inline.pdf",
                    "content": base64.b64encode(_pdf_bytes()).decode(),
                }
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [entry] = self._completion(self.fixture).answers.get().answer_data
        self.assertEqual(entry["name"], "inline.pdf")
        self.assertEqual(entry["mime_type"], "application/pdf")
        self.assertNotIn("content", entry)
        stored = media_models.File.objects.get(uuid=entry["stored_file_id"])
        self.assertEqual(bytes(stored.content), _pdf_bytes())

    def test_base64_answer_beside_an_uploaded_file(self):
        entry = _entry(self._upload(_pdf()).data)

        response = self._submit(
            [
                entry,
                {
                    "name": "inline.pdf",
                    "content": base64.b64encode(_pdf_bytes()).decode(),
                },
            ]
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        answer = self._completion(self.fixture).answers.get()
        self.assertEqual(len(answer.answer_data), 2)
        self.assertEqual(answer.answer_data[0], entry)


class CleanupUnclaimedAnswerFilesTest(AnswerFileUploadMixin, test.APITestCase):
    def _age(self, days):
        models.UploadedAnswerFile.objects.update(
            created=timezone.now() - datetime.timedelta(days=days)
        )

    def test_expired_files_no_answer_names_are_deleted(self):
        entry = self._upload(_pdf()).data
        self._age(8)

        tasks.cleanup_unclaimed_answer_files()

        self.assertFalse(models.UploadedAnswerFile.objects.exists())
        self.assertFalse(
            media_models.File.objects.filter(uuid=entry["stored_file_id"]).exists()
        )

    def test_expired_files_an_answer_names_are_kept(self):
        entry = _entry(self._upload(_pdf()).data)
        self._submit([entry])
        self._age(8)

        tasks.cleanup_unclaimed_answer_files()

        self.assertFalse(models.UploadedAnswerFile.objects.exists())
        self.assertTrue(
            media_models.File.objects.filter(uuid=entry["stored_file_id"]).exists()
        )

    def test_recent_files_are_kept(self):
        entry = self._upload(_pdf()).data
        self._age(1)

        tasks.cleanup_unclaimed_answer_files()

        self.assertTrue(models.UploadedAnswerFile.objects.exists())
        self.assertTrue(
            media_models.File.objects.filter(uuid=entry["stored_file_id"]).exists()
        )

    def test_expired_records_of_discarded_uploads_are_deleted(self):
        for name in ("first.pdf", "second.pdf", "third.pdf"):
            self._upload(_pdf(name))
        self._age(8)

        tasks.cleanup_unclaimed_answer_files()

        self.assertFalse(models.UploadedAnswerFile.objects.exists())

    def test_files_of_a_deleted_completion_are_deleted(self):
        entry = self._upload(_pdf()).data
        models.ChecklistCompletion.objects.all().delete()
        self._age(8)

        tasks.cleanup_unclaimed_answer_files()

        self.assertFalse(
            media_models.File.objects.filter(uuid=entry["stored_file_id"]).exists()
        )
