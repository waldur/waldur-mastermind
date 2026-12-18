"""The dry run's placeholder answers meet a question's limits."""

from decimal import Decimal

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

    def test_text_has_the_length_a_question_asks_for(self):
        for limits in (
            {"min_length": 200},
            {"max_length": 5},
            {"min_length": 3, "max_length": 5},
            {"min_length": 64, "max_length": 64},
        ):
            with self.subTest(limits=limits):
                question = self.question(enums.QuestionTypes.TEXT_AREA, **limits)
                answer = dry_run.example_answer(question)
                self.assertTrue(question.is_answer_complete(answer), answer)

    def test_number_is_whole_where_only_whole_numbers_are_taken(self):
        question = self.question(
            enums.QuestionTypes.NUMBER, max_value="10.5", integer_only=True
        )
        answer = dry_run.example_answer(question)
        self.assertEqual(answer, 10)
        self.assertTrue(question.is_valid_answer(answer))

    def test_rows_keep_the_limits_of_their_questions(self):
        group = self.question(enums.QuestionTypes.REPEATING_GROUP, min_items=3)
        code = self.question(
            enums.QuestionTypes.TEXT_INPUT, parent=group, max_length=8, min_length=8
        )
        share = self.question(
            enums.QuestionTypes.NUMBER, parent=group, min_value=0, integer_only=True
        )
        group.unique_columns = [code.uuid.hex]
        group.column_totals = [{"question": share.uuid.hex, "max": 100, "exact": True}]
        group.save()
        rows = dry_run.example_answer(group)
        self.assertEqual(group.group_answer_errors(rows), [])
        self.assertTrue(group.is_group_answer_complete(rows))

    def test_whole_number_stays_within_the_range(self):
        question = self.question(
            enums.QuestionTypes.NUMBER,
            min_value=Decimal("2.5"),
            max_value=Decimal("2.9"),
        )
        question.integer_only = True  # a range the editor would refuse
        self.assertEqual(dry_run.example_answer(question), 3)
        question = self.question(
            enums.QuestionTypes.NUMBER,
            min_value=Decimal("1.5"),
            max_value=Decimal("4.5"),
            integer_only=True,
        )
        answer = dry_run.example_answer(question)
        self.assertEqual(answer, 4)
        self.assertTrue(question.is_valid_answer(answer))

    def test_whole_shares_stay_within_a_fractional_total(self):
        group = self.question(enums.QuestionTypes.REPEATING_GROUP, min_items=2)
        nodes = self.question(
            enums.QuestionTypes.NUMBER, parent=group, min_value=0, integer_only=True
        )
        group.column_totals = [{"question": nodes.uuid.hex, "max": 10.5}]
        group.save()
        rows = dry_run.example_answer(group)
        self.assertEqual([row[nodes.uuid.hex] for row in rows], [4, 6])
        self.assertEqual(group.group_answer_errors(rows), [])
