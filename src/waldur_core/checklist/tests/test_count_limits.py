"""Minimum and maximum counts on MULTI_SELECT and MULTIPLE_FILES questions."""

import base64
import os
import uuid
from unittest import mock

from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers, tasks
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import fixtures as structure_fixtures

STORED_FILE = {"name": "a.pdf", "stored_file_id": "x", "mime_type": "application/pdf"}


with open(os.path.join(os.path.dirname(__file__), "minimal_word_file.pdf"), "rb") as f:
    PDF_UPLOAD = {"name": "a.pdf", "content": base64.b64encode(f.read()).decode()}


def stored_files(count):
    return [{**STORED_FILE, "stored_file_id": str(i)} for i in range(count)]


class CountLimitMixin:
    def setUp(self):
        self.checklist = factories.ChecklistFactory()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def multi_select(self, **kwargs):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            description="Answer",
            question_type=enums.QuestionTypes.MULTI_SELECT,
            operator="",
            **kwargs,
        )
        self.yes = factories.QuestionOptionFactory(question=question, label="Yes")
        self.no = factories.QuestionOptionFactory(question=question, label="No")
        return question

    def multiple_files(self, **kwargs):
        return factories.QuestionFactory(
            checklist=self.checklist,
            description="Documents",
            question_type=enums.QuestionTypes.MULTIPLE_FILES,
            operator="",
            **kwargs,
        )

    def validate(self, question, answer_data):
        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": question.uuid.hex, "answer_data": answer_data},
            context={"completion": self.completion},
        )
        return serializer, serializer.is_valid()

    def answer(self, question, answer_data):
        models.Answer.objects.create(
            completion=self.completion,
            question=question,
            user=structure_fixtures.UserFixture().user,
            answer_data=answer_data,
        )


class MultiSelectLimitTest(CountLimitMixin, TestCase):
    def test_choosing_more_than_the_maximum_is_refused(self):
        question = self.multi_select(max_selections=1)
        serializer, valid = self.validate(
            question, [self.yes.uuid.hex, self.no.uuid.hex]
        )
        self.assertFalse(valid)
        self.assertIn("Choose at most 1 option.", str(serializer.errors))

    def test_choosing_up_to_the_maximum_is_accepted(self):
        question = self.multi_select(max_selections=1)
        serializer, valid = self.validate(question, [self.yes.uuid.hex])
        self.assertTrue(valid, serializer.errors)

    def test_an_option_sent_twice_counts_once(self):
        question = self.multi_select(max_selections=1)
        _, valid = self.validate(question, [self.yes.uuid.hex, self.yes.uuid.hex])
        self.assertTrue(valid)

    def test_below_the_minimum_is_saved_but_unanswered(self):
        question = self.multi_select(min_selections=2, required=True)
        serializer, valid = self.validate(question, [self.yes.uuid.hex])
        self.assertTrue(valid, serializer.errors)
        self.answer(question, [self.yes.uuid.hex])
        self.assertIn(
            question.id, self.completion.get_unanswered_required_question_ids()
        )

        models.Answer.objects.filter(question=question).update(
            answer_data=[self.yes.uuid.hex, self.no.uuid.hex]
        )
        self.assertEqual(self.completion.get_unanswered_required_question_ids(), set())

    def test_other_spellings_and_unknown_options_do_not_meet_the_minimum(self):
        question = self.multi_select(min_selections=2, required=True)
        dashed = str(uuid.UUID(self.yes.uuid.hex))
        for answer_data in (
            [self.yes.uuid.hex, dashed],
            [self.yes.uuid.hex, self.yes.uuid.hex.upper()],
            [self.yes.uuid.hex, uuid.uuid4().hex],
        ):
            with self.subTest(answer_data=answer_data):
                self.assertFalse(question.is_answer_complete(answer_data))
        self.assertTrue(question.is_answer_complete([dashed, self.no.uuid.hex]))

    def test_two_spellings_of_one_option_count_once_against_the_maximum(self):
        question = self.multi_select(max_selections=1)
        _, valid = self.validate(
            question, [self.yes.uuid.hex, str(uuid.UUID(self.yes.uuid.hex))]
        )
        self.assertTrue(valid)

    def test_without_limits_any_count_is_accepted(self):
        question = self.multi_select(required=True)
        _, valid = self.validate(question, [self.yes.uuid.hex, self.no.uuid.hex])
        self.assertTrue(valid)
        self.answer(question, [self.yes.uuid.hex])
        self.assertEqual(self.completion.get_unanswered_required_question_ids(), set())


class MultipleFilesLimitTest(CountLimitMixin, TestCase):
    def test_required_question_is_unanswered_until_the_minimum_is_stored(self):
        question = self.multiple_files(min_files_count=2, required=True)
        serializer, valid = self.validate(question, [PDF_UPLOAD])
        self.assertTrue(valid, serializer.errors)

        self.answer(question, stored_files(1))
        is_completed, _ = self.completion.get_completion_status()
        self.assertFalse(is_completed)
        self.assertIn(
            question.id, self.completion.get_unanswered_required_question_ids()
        )

        models.Answer.objects.filter(question=question).update(
            answer_data=stored_files(2)
        )
        is_completed, _ = self.completion.get_completion_status()
        self.assertTrue(is_completed)

    def test_one_stored_file_named_twice_counts_once_and_is_refused(self):
        question = self.multiple_files(min_files_count=2, required=True)
        twice = [STORED_FILE, dict(STORED_FILE, name="b.pdf")]
        self.assertFalse(question.is_answer_complete(twice))
        self.answer(question, [STORED_FILE])
        serializer, valid = self.validate(question, twice)
        self.assertFalse(valid)
        self.assertIn("same file more than once", str(serializer.errors))

    def test_more_than_the_maximum_is_refused_with_the_count(self):
        question = self.multiple_files(max_files_count=2)
        serializer, valid = self.validate(question, [PDF_UPLOAD] * 3)
        self.assertFalse(valid)
        self.assertIn("Upload at most 2 files.", str(serializer.errors))

    @mock.patch.object(models, "count_pdf_pages")
    def test_too_many_files_are_refused_before_any_is_read(self, count_pdf_pages):
        question = self.multiple_files(
            max_files_count=2, allowed_file_types=[".pdf"], max_pdf_pages=3
        )
        serializer, valid = self.validate(question, [PDF_UPLOAD] * 50)
        self.assertFalse(valid)
        self.assertIn("Upload at most 2 files.", str(serializer.errors))
        count_pdf_pages.assert_not_called()


@mock.patch.object(
    tasks.recompute_checklist_completions,
    "delay",
    side_effect=tasks.recompute_checklist_completions,
)
class CompletionRecomputeTest(CountLimitMixin, TestCase):
    def test_setting_a_minimum_recomputes_the_stored_completion(self, delay):
        question = self.multiple_files(required=True)
        self.answer(question, stored_files(1))
        self.completion.update_completion_status()
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

        with self.captureOnCommitCallbacks(execute=True):
            question.min_files_count = 2
            question.save()
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)


class GroupCellLimitTest(CountLimitMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.REPEATING_GROUP,
            operator="",
            required=True,
        )
        self.choice = self.multi_select(
            parent=self.group, required=True, min_selections=2, max_selections=2
        )

    def test_a_required_cell_below_its_minimum_leaves_the_group_unanswered(self):
        hex_ = self.choice.uuid.hex
        self.assertFalse(
            self.group.is_group_answer_complete([{hex_: [self.yes.uuid.hex]}])
        )
        self.assertTrue(
            self.group.is_group_answer_complete(
                [{hex_: [self.yes.uuid.hex, self.no.uuid.hex]}]
            )
        )

    def test_a_cell_above_its_maximum_is_refused_with_the_count(self):
        self.choice.max_selections = 1
        self.choice.save()
        errors = self.group.group_answer_errors(
            [{self.choice.uuid.hex: [self.yes.uuid.hex, self.no.uuid.hex]}]
        )
        self.assertEqual(errors, ["Row 1: “Answer”: Choose at most 1 option."])


class CountLimitAdminTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.CustomerFixture()
        self.client.force_authenticate(self.fixture.staff)
        self.checklist = factories.ChecklistFactory()
        self.url = factories.QuestionFactory.get_admin_list_url()

    def create(self, question_type, **fields):
        return self.client.post(
            self.url,
            {
                "description": "Q",
                "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
                "question_type": question_type,
                **fields,
            },
            format="json",
        )

    def test_limits_are_stored_on_their_own_types(self):
        response = self.create(
            enums.QuestionTypes.MULTI_SELECT,
            min_selections=1,
            max_selections=2,
            required=True,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["max_selections"], 2)
        response = self.create(
            enums.QuestionTypes.MULTIPLE_FILES,
            min_files_count=2,
            max_files_count=3,
            required=True,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["min_files_count"], 2)

    def test_limits_are_refused_on_other_types(self):
        for question_type, fields in (
            (enums.QuestionTypes.SINGLE_SELECT, {"max_selections": 1}),
            (enums.QuestionTypes.MULTIPLE_FILES, {"min_selections": 1}),
            (enums.QuestionTypes.FILE, {"min_files_count": 1}),
        ):
            with self.subTest(question_type=question_type):
                response = self.create(question_type, **fields)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_minimum_above_maximum_is_refused(self):
        response = self.create(
            enums.QuestionTypes.MULTI_SELECT, min_selections=3, max_selections=2
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.create(
            enums.QuestionTypes.MULTIPLE_FILES, min_files_count=3, max_files_count=2
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_minimum_needs_a_required_question(self):
        for question_type, fields in (
            (enums.QuestionTypes.MULTI_SELECT, {"min_selections": 1}),
            (enums.QuestionTypes.MULTIPLE_FILES, {"min_files_count": 1}),
        ):
            with self.subTest(question_type=question_type):
                response = self.create(question_type, **fields)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.MULTIPLE_FILES,
            operator="",
            required=True,
            min_files_count=1,
        )
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"required": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_minimum_above_the_number_of_options_is_refused(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.MULTI_SELECT,
            operator="",
            required=True,
        )
        factories.QuestionOptionFactory(question=question, label="Yes")
        factories.QuestionOptionFactory(question=question, label="No")
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"min_selections": 3},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_patch_checks_against_the_stored_maximum(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.MULTI_SELECT,
            operator="",
            required=True,
            max_selections=1,
        )
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"min_selections": 2},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
