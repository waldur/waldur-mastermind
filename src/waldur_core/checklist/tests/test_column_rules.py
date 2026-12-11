"""A repeating group's rules across rows: column totals and unique columns."""

import uuid
from unittest import mock

from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers, tasks
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import fixtures as structure_fixtures


class ColumnRuleMixin:
    def make_group(self, totals=(), unique=(), **kwargs):
        self.checklist = factories.ChecklistFactory()
        self.group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.REPEATING_GROUP,
            operator="",
            required=True,
            **kwargs,
        )
        self.technology = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Technology",
            question_type=enums.QuestionTypes.SINGLE_SELECT,
            operator="",
            order=1,
        )
        self.other = factories.QuestionOptionFactory(
            question=self.technology, label="Other"
        )
        self.llm = factories.QuestionOptionFactory(
            question=self.technology, label="LLM"
        )
        self.share = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Share (%)",
            question_type=enums.QuestionTypes.NUMBER,
            min_value=0,
            max_value=100,
            operator="",
            order=2,
        )
        self.name = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Name",
            question_type=enums.QuestionTypes.TEXT_INPUT,
            operator="",
            order=3,
        )
        self.group.column_totals = [
            {"question": self.share.uuid.hex, **total} for total in totals
        ]
        self.group.unique_columns = [getattr(self, key).uuid.hex for key in unique]
        self.group.save()

    def row(self, technology=None, share=None, name=None):
        cells = {
            self.technology: [technology] if technology is not None else None,
            self.share: share,
            self.name: name,
        }
        return {
            question.uuid.hex: value
            for question, value in cells.items()
            if value is not None
        }


class ColumnTotalTest(ColumnRuleMixin, TestCase):
    def test_total_above_the_limit_is_refused_naming_column_and_total(self):
        self.make_group(totals=[{"max": 100}])
        errors = self.group.group_answer_errors(
            [self.row(share=70), self.row(share=70)]
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("“Share (%)”", errors[0])
        self.assertIn("140", errors[0])
        self.assertIn("100", errors[0])

    def test_total_at_or_below_the_limit_is_accepted(self):
        self.make_group(totals=[{"max": 100}])
        for rows in (
            [self.row(share=70), self.row(share=30)],
            [self.row(share=33.3), self.row(share=33.3), self.row(share=33.4)],
            [self.row(share=10)],
        ):
            with self.subTest(rows=rows):
                self.assertEqual(self.group.group_answer_errors(rows), [])
                self.assertTrue(self.group.is_group_answer_complete(rows))

    def test_exact_total_may_fall_short_in_a_draft_but_not_on_submit(self):
        self.make_group(totals=[{"max": 100, "exact": True}])
        short = [self.row(share=60)]
        self.assertEqual(self.group.group_answer_errors(short), [])
        self.assertFalse(self.group.is_group_answer_complete(short))
        full = [self.row(share=60), self.row(share="40")]
        self.assertTrue(self.group.is_group_answer_complete(full))

    def test_exact_total_keeps_a_required_group_unanswered(self):
        self.make_group(totals=[{"max": 100, "exact": True}])
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        answer = factories.AnswerFactory(
            completion=completion,
            question=self.group,
            answer_data=[self.row(share=60)],
        )
        self.assertIn(self.group.id, completion.get_unanswered_required_question_ids())
        answer.answer_data = [self.row(share=60), self.row(share=40)]
        answer.save()
        self.assertEqual(completion.get_unanswered_required_question_ids(), set())


class NonFiniteNumberTest(ColumnRuleMixin, TestCase):
    def test_nan_infinity_and_booleans_are_not_numbers(self):
        self.make_group(totals=[{"max": 100}])
        for value in ("NaN", "nan", "inf", "-Infinity", "1e99999999", True):
            with self.subTest(value=value):
                self.assertFalse(self.share.is_valid_answer(value))
                self.assertTrue(self.group.group_answer_errors([self.row(share=value)]))

    def test_rows_stored_before_the_check_do_not_break_progress(self):
        self.make_group(totals=[{"max": 100, "exact": True}])
        rows = [self.row(share="NaN"), self.row(share="1e99999999")]
        self.assertEqual(self.group.column_total(rows, self.share), 0)
        self.assertEqual(self.group.column_rule_errors(rows), [])
        self.assertFalse(self.group.is_group_answer_complete(rows))

    def test_a_huge_total_is_written_briefly(self):
        self.make_group(totals=[{"max": 100}])
        self.share.max_value = None
        self.share.save()
        errors = self.group.column_rule_errors([self.row(share="1e300")])
        self.assertIn("1e+300", errors[0])
        self.assertLess(len(errors[0]), 200)


class UniqueColumnTest(ColumnRuleMixin, TestCase):
    def test_same_choice_in_two_rows_is_refused_naming_the_column(self):
        self.make_group(unique=["technology"])
        errors = self.group.group_answer_errors(
            [
                self.row(technology=self.other.uuid.hex),
                self.row(technology=self.other.uuid.hex),
            ]
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("“Technology”", errors[0])
        self.assertIn("rows 1 and 2", errors[0])

    def test_one_option_written_two_ways_is_the_same_choice(self):
        self.make_group(unique=["technology"])
        dashed = str(uuid.UUID(self.other.uuid.hex))
        self.assertNotEqual(dashed, self.other.uuid.hex)
        self.assertTrue(self.group.is_valid_answer([self.row(technology=dashed)]))
        self.assertTrue(
            self.group.group_answer_errors(
                [self.row(technology=self.other.uuid.hex), self.row(technology=dashed)]
            )
        )

    def test_text_differing_only_in_case_and_space_is_the_same(self):
        self.make_group(unique=["name"])
        self.assertTrue(
            self.group.group_answer_errors(
                [self.row(name="Lumi"), self.row(name=" lumi ")]
            )
        )

    def test_one_date_written_two_ways_is_the_same(self):
        self.make_group()
        day = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Day",
            question_type=enums.QuestionTypes.DATE,
            operator="",
        )
        self.group.unique_columns = [day.uuid.hex]
        self.group.save()
        rows = [{day.uuid.hex: "2026-01-05"}, {day.uuid.hex: "Jan 5 2026"}]
        self.assertTrue(self.group.group_answer_errors(rows))

    def test_an_option_alone_or_in_a_list_is_the_same_choice(self):
        self.make_group(unique=["technology"])
        self.assertEqual(
            models._comparable(self.technology, self.other.uuid.hex),
            models._comparable(self.technology, [self.other.uuid.hex]),
        )

    def test_text_differing_in_unicode_form_or_inner_spaces_is_the_same(self):
        self.make_group(unique=["name"])
        self.assertTrue(
            self.group.group_answer_errors(
                [self.row(name="Lumi  AI"), self.row(name="ＬＵＭＩ ai")]
            )
        )

    def test_different_values_and_empty_cells_are_accepted(self):
        self.make_group(unique=["technology"])
        rows = [
            self.row(technology=self.other.uuid.hex),
            self.row(technology=self.llm.uuid.hex),
            self.row(share=5),
            self.row(share=6),
        ]
        self.assertEqual(self.group.group_answer_errors(rows), [])

    def test_group_without_rules_accepts_duplicates_as_before(self):
        self.make_group()
        rows = [self.row(self.other.uuid.hex, 70), self.row(self.other.uuid.hex, 70)]
        self.assertEqual(self.group.group_answer_errors(rows), [])

    def test_rule_on_a_question_no_longer_in_the_group_is_skipped(self):
        self.make_group(unique=["technology"], totals=[{"max": 100}])
        self.technology.delete()
        self.share.delete()
        self.group.refresh_from_db()
        self.assertEqual(self.group.column_rules(), ([], []))


class ColumnRuleSubmitTest(ColumnRuleMixin, TestCase):
    def test_the_issue_example_is_refused_on_both_counts(self):
        self.make_group(totals=[{"max": 100}], unique=["technology"])
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        serializer = serializers.AnswerSubmitSerializer(
            data={
                "question_uuid": self.group.uuid.hex,
                "answer_data": [
                    self.row(self.other.uuid.hex, 70),
                    self.row(self.other.uuid.hex, 70),
                ],
            },
            context={"completion": completion},
        )
        self.assertFalse(serializer.is_valid())
        message = str(serializer.errors)
        self.assertIn("adds up to 140", message)
        self.assertIn("same answer in rows 1 and 2", message)


@mock.patch.object(
    tasks.recompute_checklist_completions,
    "delay",
    side_effect=tasks.recompute_checklist_completions,
)
class ColumnRuleRecomputeTest(ColumnRuleMixin, TestCase):
    def test_adding_a_rule_recomputes_the_stored_completion(self, delay):
        self.make_group()
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        factories.AnswerFactory(
            completion=completion, question=self.group, answer_data=[self.row(share=60)]
        )
        completion.update_completion_status()
        completion.refresh_from_db()
        self.assertTrue(completion.is_completed)

        with self.captureOnCommitCallbacks(execute=True):
            self.group.column_totals = [
                {"question": self.share.uuid.hex, "max": 100, "exact": True}
            ]
            self.group.save()
        completion.refresh_from_db()
        self.assertFalse(completion.is_completed)


class ColumnRuleAdminTest(ColumnRuleMixin, test.APITestCase):
    def setUp(self):
        self.make_group()
        self.client.force_authenticate(structure_fixtures.CustomerFixture().staff)
        self.url = factories.QuestionFactory.get_admin_url(self.group)

    def patch(self, **fields):
        return self.client.patch(self.url, fields, format="json")

    def test_rules_naming_the_groups_questions_are_stored_in_hex(self):
        response = self.patch(
            column_totals=[
                {"question": str(uuid.UUID(self.share.uuid.hex)), "max": 100}
            ],
            unique_columns=[
                str(uuid.UUID(self.technology.uuid.hex)),
                self.name.uuid.hex,
            ],
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.group.refresh_from_db()
        self.assertEqual(
            self.group.column_totals,
            [{"question": self.share.uuid.hex, "max": 100, "exact": False}],
        )
        self.assertEqual(
            self.group.unique_columns, [self.technology.uuid.hex, self.name.uuid.hex]
        )
        self.assertEqual(response.data["column_totals"][0]["max"], 100)

    def test_a_question_outside_the_group_is_refused(self):
        outsider = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.NUMBER,
            operator="",
        )
        for fields in (
            {"column_totals": [{"question": outsider.uuid.hex, "max": 1}]},
            {"unique_columns": [outsider.uuid.hex]},
            {"unique_columns": ["not-a-uuid"]},
        ):
            with self.subTest(fields=fields):
                response = self.patch(**fields)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_total_needs_a_number_question_and_a_valid_limit(self):
        for rule in (
            {"question": self.technology.uuid.hex, "max": 1},
            {"question": self.share.uuid.hex, "max": -1},
            {"question": self.share.uuid.hex},
        ):
            with self.subTest(rule=rule):
                response = self.patch(column_totals=[rule])
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.patch(
            column_totals=[
                {"question": self.share.uuid.hex, "max": 1},
                {"question": self.share.uuid.hex, "max": 2},
            ]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_total_needs_a_column_of_answers_at_least_zero(self):
        self.share.min_value = None
        self.share.save()
        response = self.patch(
            column_totals=[{"question": self.share.uuid.hex, "max": 100}]
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("min_value", str(response.data))

    def test_rules_are_refused_on_other_question_types(self):
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.share),
            {"unique_columns": [self.name.uuid.hex]},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
