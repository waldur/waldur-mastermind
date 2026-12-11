"""The dry run's placeholder answers meet a question's minimum counts."""

from django.test import TestCase

from waldur_core.checklist import enums
from waldur_core.checklist.tests import factories
from waldur_mastermind.proposal import dry_run


class ExampleAnswerCountTest(TestCase):
    def setUp(self):
        self.checklist = factories.ChecklistFactory()

    def question(self, question_type, **kwargs):
        return factories.QuestionFactory(
            checklist=self.checklist,
            question_type=question_type,
            operator="",
            required=True,
            **kwargs,
        )

    def test_multi_select_chooses_as_many_options_as_needed(self):
        question = self.question(
            enums.QuestionTypes.MULTI_SELECT, min_selections=2, max_selections=2
        )
        for label in ("A", "B", "C"):
            factories.QuestionOptionFactory(question=question, label=label)
        answer = dry_run.example_answer(question)
        self.assertEqual(len(answer), 2)
        self.assertTrue(question.is_answer_complete(answer))
        self.assertIsNone(question.answer_limit_error(answer))

    def test_multiple_files_holds_as_many_files_as_needed(self):
        question = self.question(enums.QuestionTypes.MULTIPLE_FILES, min_files_count=2)
        answer = dry_run.example_answer(question)
        self.assertEqual(len(answer), 2)
        self.assertTrue(question.is_answer_complete(answer))

    def test_without_minimums_the_placeholders_are_as_before(self):
        question = self.question(enums.QuestionTypes.MULTIPLE_FILES)
        self.assertEqual(dry_run.example_answer(question), [])
