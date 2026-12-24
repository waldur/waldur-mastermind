"""Questions required only under a condition, text held to a length, and
numbers held to whole ones."""

from unittest import mock

from django.test import TestCase
from rest_framework import exceptions, status, test

from waldur_core.checklist import answered_changes, copying, enums, models, serializers
from waldur_core.checklist.tests import factories
from waldur_core.checklist.tests.test_repeating_group import RepeatingGroupMixin
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

Types = enums.QuestionTypes


class FormMixin(ApiTestCaseHost):
    def setUp(self):
        super().setUp()
        self.checklist = factories.ChecklistFactory()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        self.user = structure_factories.UserFactory()

    def question(self, question_type=Types.TEXT_INPUT, **kwargs):
        kwargs.setdefault("checklist", self.checklist)
        return factories.QuestionFactory(
            question_type=question_type, operator="", **kwargs
        )

    def required_when(self, other, operator="not_empty", value=(), **kwargs):
        return self.question(
            required_when_question=other,
            required_when_operator=operator,
            required_when_value=list(value) if isinstance(value, tuple) else value,
            **kwargs,
        )

    def answer(self, question, answer_data):
        return models.Answer.objects.update_or_create(
            completion=self.completion,
            question=question,
            user=self.user,
            defaults={"answer_data": answer_data},
        )[0]

    def unanswered(self):
        return self.completion.get_unanswered_required_question_ids()

    def validate(self, question, answer_data):
        """The messages an answer is refused with; none when it is saved."""
        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": question.uuid.hex, "answer_data": answer_data},
            context={"completion": self.completion},
        )
        if serializer.is_valid():
            return ""
        return str(serializer.errors)


class TextLengthTest(FormMixin, TestCase):
    def test_an_answer_outside_the_limits_is_refused_naming_the_limit(self):
        for question_type in (Types.TEXT_INPUT, Types.TEXT_AREA):
            question = self.question(question_type, min_length=5, max_length=10)
            with self.subTest(question_type=question_type):
                self.assertIn(
                    "Write at least 5 characters; the answer has 4.",
                    self.validate(question, "abcd"),
                )
                self.assertIn(
                    "Write at most 10 characters; the answer has 11.",
                    self.validate(question, "a" * 11),
                )
                for length in (5, 10):
                    self.assertEqual(self.validate(question, "a" * length), "")

    def test_characters_are_counted_not_bytes(self):
        question = self.question(max_length=3)
        self.assertEqual(self.validate(question, "õ🎓ž"), "")

    def test_a_blank_answer_can_be_saved_but_answers_nothing(self):
        question = self.question(min_length=5, required=True)
        self.assertEqual(self.validate(question, " "), "")
        self.answer(question, " ")
        self.assertEqual(self.unanswered(), {question.id})

    def test_an_answer_saved_before_the_limit_is_unanswered(self):
        question = self.question(required=True)
        self.answer(question, "abcd")
        self.assertEqual(self.unanswered(), set())
        question.max_length = 3
        question.save()
        self.assertEqual(self.unanswered(), {question.id})
        self.assertEqual(
            self.completion.answer_limit_errors(),
            [
                f"“{question.description}”: "
                "Write at most 3 characters; the answer has 4."
            ],
        )

    def test_without_limits_nothing_changes(self):
        question = self.question(required=True)
        self.assertEqual(self.validate(question, "a"), "")
        self.answer(question, "")
        self.assertEqual(self.unanswered(), set())
        self.assertEqual(self.completion.answer_limit_errors(), [])


class WholeNumberTest(FormMixin, TestCase):
    def test_a_decimal_is_refused(self):
        question = self.question(Types.NUMBER, integer_only=True)
        for value in (2.5, "2.5", -0.1, "1e-3"):
            with self.subTest(value=value):
                self.assertIn("Enter a whole number.", self.validate(question, value))

    def test_a_whole_number_is_accepted_however_it_is_written(self):
        question = self.question(Types.NUMBER, integer_only=True)
        for value in (2, -3, 0, "4", 5.0, "6.00", 10**30):
            with self.subTest(value=value):
                self.assertEqual(self.validate(question, value), "")

    def test_the_range_still_applies(self):
        question = self.question(
            Types.NUMBER, integer_only=True, min_value=1, max_value=10
        )
        for value in (0, 11, "nan", "inf", True, "many"):
            with self.subTest(value=value):
                self.assertNotEqual(self.validate(question, value), "")
        self.assertEqual(self.validate(question, 10), "")

    def test_decimals_are_accepted_otherwise(self):
        self.assertEqual(self.validate(self.question(Types.NUMBER), 2.5), "")


class RequiredWhenTest(FormMixin, TestCase):
    def test_it_is_required_only_while_the_condition_holds(self):
        other = self.question()
        question = self.required_when(other)
        self.assertEqual(self.unanswered(), set())
        self.assertTrue(self.completion.get_completion_status()[0])

        self.answer(other, "Something")
        self.assertEqual(self.unanswered(), {question.id})
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)

        self.answer(other, " ")
        self.assertEqual(self.unanswered(), set())

        self.answer(other, "Something")
        self.answer(question, "An answer")
        self.assertEqual(self.unanswered(), set())
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

    def test_it_is_shown_either_way(self):
        other = self.question()
        question = self.required_when(other)
        self.assertIn(question, self.checklist.get_visible_questions(self.completion))
        self.assertEqual(self.completion.get_completion_percentage(), 0)

    def test_operators_compare_as_in_a_dependency(self):
        number = self.question(Types.NUMBER)
        select = self.question(Types.SINGLE_SELECT)
        yes, no = (
            factories.QuestionOptionFactory(question=select, label=label).uuid.hex
            for label in ("Yes", "No")
        )
        for other, operator, value, met, unmet in (
            (number, "equals", 3, 3, 4),
            (number, "not_equals", 3, 4, 3),
            (select, "in", [yes], [yes], [no]),
            (select, "not_in", [yes], [no], [yes]),
        ):
            question = self.required_when(other, operator, value)
            with self.subTest(operator=operator):
                self.answer(other, met)
                self.assertIn(question.id, self.unanswered())
                self.answer(other, unmet)
                self.assertNotIn(question.id, self.unanswered())

    def test_an_answer_no_longer_shown_requires_nothing(self):
        gate = self.question(Types.BOOLEAN)
        other = self.question()
        factories.QuestionDependencyFactory(
            question=other,
            depends_on_question=gate,
            operator="equals",
            required_answer_value=True,
        )
        question = self.required_when(other)
        self.answer(gate, True)
        self.answer(other, "Kept once hidden")
        self.assertEqual(self.unanswered(), {question.id})
        self.answer(gate, False)
        self.assertEqual(self.unanswered(), set())

    def test_a_hidden_question_is_not_required(self):
        other = self.question()
        question = self.required_when(other)
        factories.QuestionDependencyFactory(
            question=question,
            depends_on_question=self.question(Types.BOOLEAN),
            operator="equals",
            required_answer_value=True,
        )
        self.answer(other, "Something")
        self.assertEqual(self.unanswered(), set())

    def test_deleting_the_other_question_makes_it_optional(self):
        other = self.question()
        question = self.required_when(other)
        other.delete()
        question.refresh_from_db()
        self.assertFalse(question.can_be_required)

    @mock.patch("waldur_core.checklist.tasks.recompute_checklist_completions.delay")
    def test_completions_are_recomputed_when_a_rule_changes(self, recompute):
        other = self.question()
        question = self.question()
        number = self.question(Types.NUMBER)
        for target, values in (
            (
                question,
                {
                    "required_when_question": other,
                    "required_when_operator": "not_empty",
                },
            ),
            (question, {"min_length": 5}),
            (question, {"max_length": 9}),
            (number, {"integer_only": True}),
        ):
            recompute.reset_mock()
            with (
                self.subTest(values=values),
                self.captureOnCommitCallbacks(execute=True),
            ):
                for name, value in values.items():
                    setattr(target, name, value)
                target.save()
            recompute.assert_called_once_with(self.checklist.id)

    def test_progress_takes_no_query_per_question(self):
        other = self.question()
        self.answer(other, "Something")
        for _ in range(3):
            self.required_when(other)
        answers = self.completion.get_latest_answers()
        questions = list(self.checklist.get_visibility_questions())
        with self.assertNumQueries(0):
            progress = self.checklist.get_progress(answers, questions)
        self.assertEqual(len(progress.unanswered_required_question_ids), 3)


class GroupRulesTest(RepeatingGroupMixin, TestCase):
    """The rules on the questions of a repeating group."""

    def setUp(self):
        self.make_group(required=True)
        self.cpu = factories.QuestionOptionFactory(question=self.kind, label="CPU")
        self.model = factories.QuestionFactory(
            checklist=self.checklist,
            parent=self.group,
            description="Model",
            operator="",
        )
        self.top = factories.QuestionFactory(checklist=self.checklist, operator="")
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def require_model(self, other, operator, value):
        self.model.required_when_question = other
        self.model.required_when_operator = operator
        self.model.required_when_value = value
        self.model.save()

    def complete(self, *rows):
        models.Answer.objects.filter(question=self.group).delete()
        factories.AnswerFactory(
            completion=self.completion, question=self.group, answer_data=list(rows)
        )
        return not self.completion.get_unanswered_required_question_ids()

    def test_another_answer_of_the_row_requires_a_cell_in_that_row(self):
        self.require_model(self.kind, "in", [self.gpu.uuid.hex])
        gpu = self.row(kind=[self.gpu.uuid.hex])
        cpu = self.row(kind=[self.cpu.uuid.hex])
        self.assertTrue(self.complete(cpu, self.row()))
        self.assertFalse(self.complete(cpu, gpu))
        self.assertTrue(self.complete(cpu, {**gpu, self.model.uuid.hex: "A100"}))

    def test_a_top_level_answer_requires_a_cell_in_every_row(self):
        self.require_model(self.top, "not_empty", [])
        self.assertTrue(self.complete(self.row()))
        factories.AnswerFactory(
            completion=self.completion, question=self.top, answer_data="Yes"
        )
        filled = {**self.row(), self.model.uuid.hex: "A100"}
        self.assertFalse(self.complete(filled, self.row()))
        self.assertTrue(self.complete(filled))

    def test_a_cell_hidden_in_the_row_requires_nothing(self):
        # The model is asked for where cores are given, which are asked only
        # of a GPU row.
        self.require_model(self.cores, "not_empty", [])
        factories.QuestionDependencyFactory(
            question=self.cores,
            depends_on_question=self.kind,
            operator="in",
            required_answer_value=[self.gpu.uuid.hex],
        )
        self.assertTrue(self.complete(self.row(cores=4, kind=[self.cpu.uuid.hex])))
        self.assertFalse(self.complete(self.row(cores=4, kind=[self.gpu.uuid.hex])))

    def test_cells_are_held_to_length_and_whole_numbers(self):
        self.model.min_length = 4
        self.model.save()
        self.cores.integer_only = True
        self.cores.save()
        self.assertEqual(
            self.group.group_answer_errors(
                [{**self.row(cores=1.5), self.model.uuid.hex: "A1"}]
            ),
            [
                "Row 1: “Cores”: Enter a whole number.",
                "Row 1: “Model”: Write at least 4 characters; the answer has 2.",
            ],
        )


class AdminRulesTest(FormMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def create(self, **values):
        return self.client.post(
            factories.QuestionFactory.get_admin_list_url(),
            {
                "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
                "description": "Question",
                "question_type": "text_input",
                **values,
            },
            format="json",
        )

    def patch(self, question, **values):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), values, format="json"
        )

    def assert_saved(self, response, **values):
        self.assertIn(response.status_code, (200, 201), response.data)
        for name, value in values.items():
            self.assertEqual(response.json()[name], value, name)

    def assert_refused(self, response, text):
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        self.assertIn(text, str(response.data))

    def condition(self, other, operator="not_empty", **values):
        return {
            "required_when_question": other.uuid.hex,
            "required_when_operator": operator,
            **values,
        }

    def test_length_is_saved_and_checked(self):
        self.assert_saved(
            self.create(min_length=200, max_length=2500),
            min_length=200,
            max_length=2500,
        )
        self.assert_refused(
            self.create(min_length=5, max_length=4), "cannot be greater than"
        )
        self.assert_refused(self.create(min_length=0), "min_length")
        self.assert_refused(
            self.create(question_type="number", max_length=4), "TEXT_INPUT"
        )
        # Against the limit already stored.
        question = self.question(max_length=4)
        self.assert_refused(self.patch(question, min_length=5), "cannot be greater")

    def test_whole_numbers_are_for_number_questions(self):
        self.assert_saved(
            self.create(question_type="number", integer_only=True), integer_only=True
        )
        for question_type in ("year", "text_input"):
            self.assert_refused(
                self.create(question_type=question_type, integer_only=True), "NUMBER"
            )

    def test_settings_of_an_earlier_type_are_dropped(self):
        question = self.question(min_length=5, max_length=10)
        self.assert_saved(
            self.patch(question, question_type="number"),
            min_length=None,
            max_length=None,
        )

    def test_condition_is_saved_changed_and_cleared(self):
        other = self.question(Types.NUMBER)
        response = self.create(**self.condition(other, "equals", required_when_value=3))
        self.assert_saved(
            response,
            required=False,
            required_when_question=other.uuid.hex,
            required_when_operator="equals",
            required_when_value=3,
        )
        question = models.Question.objects.get(uuid=response.data["uuid"])
        # A value means nothing to not_empty.
        self.assert_saved(
            self.patch(question, required_when_operator="not_empty"),
            required_when_value=[],
        )
        self.assert_saved(
            self.patch(question, required_when_question=None),
            required_when_question=None,
            required_when_operator="",
            required_when_value=[],
        )

    def test_condition_is_refused_where_required_is(self):
        self.checklist.checklist_type = enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        self.checklist.save()
        other = self.question()
        for question_type in enums.DISPLAY_ONLY_TYPES:
            for values in ({"required": True}, self.condition(other)):
                with self.subTest(question_type=question_type, values=values):
                    self.assert_refused(
                        self.create(question_type=question_type, **values),
                        "cannot be required",
                    )

    def test_invalid_conditions_are_refused(self):
        other = self.question()
        elsewhere = self.question(checklist=factories.ChecklistFactory())
        title = self.question(Types.TITLE)
        group = self.question(Types.REPEATING_GROUP)
        cell = self.question(parent=group)
        for values, text in (
            ({"required": True, **self.condition(other)}, "either always or only"),
            (self.condition(elsewhere), "own checklist"),
            (self.condition(title), "takes no answer"),
            (self.condition(cell), "same repeating group"),
            (self.condition(other, ""), "required_when_operator"),
            (self.condition(other, "equals", required_when_value="a"), "not valid"),
            (self.condition(other, "contains", required_when_value=3), "not valid"),
            ({"required_when_operator": "not_empty"}, "required_when_question"),
            ({"parent": group.uuid.hex, **self.condition(group)}, "its own group"),
        ):
            with self.subTest(values=values):
                self.assert_refused(self.create(**values), text)
        self.assert_refused(self.patch(other, **self.condition(other)), "own answer")

    def test_a_group_question_may_name_its_row_or_a_top_level_question(self):
        group = self.question(Types.REPEATING_GROUP)
        for other in (self.question(parent=group), self.question()):
            self.assert_saved(
                self.create(parent=group.uuid.hex, **self.condition(other))
            )

    def test_two_questions_may_require_each_other(self):
        first = self.question()
        second = self.required_when(first)
        self.assert_saved(self.patch(first, **self.condition(second)))

    def test_the_other_question_keeps_what_the_condition_needs(self):
        self.checklist.checklist_type = enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        self.checklist.save()
        other = self.question(Types.NUMBER)
        self.required_when(other, "equals", 3)
        group = self.question(Types.REPEATING_GROUP)
        target = factories.ChecklistFactory()
        for values, text in (
            ({"question_type": "text_input"}, "match an answer of the new type"),
            ({"question_type": "title"}, "depend on this question's answer"),
            ({"parent": group.uuid.hex}, "cannot be moved"),
            (
                {"checklist": factories.ChecklistFactory.get_admin_url(target)},
                "cannot be moved",
            ),
        ):
            with self.subTest(values=values):
                self.assert_refused(self.patch(other, **values), text)

    def test_a_minimum_count_suits_a_conditionally_required_question(self):
        other = self.question()
        self.assert_saved(
            self.create(
                question_type="multi_select", min_selections=2, **self.condition(other)
            )
        )

    def test_an_answer_hidden_from_the_applicant_requires_no_question_they_read(self):
        self.checklist.checklist_type = enums.ChecklistTypes.WORKFLOW_STEP
        self.checklist.save()
        secret = self.question(hidden_from_applicant=True)
        self.assert_refused(
            self.create(**self.condition(secret)), "hidden from the applicant"
        )
        self.assertEqual(self.checklist.questions.count(), 1)
        self.assert_saved(
            self.create(hidden_from_applicant=True, **self.condition(secret))
        )
        shown = self.question()
        self.required_when(shown)
        self.assert_refused(
            self.patch(shown, hidden_from_applicant=True), "hidden from the applicant"
        )

    def test_deleting_the_other_question_leaves_an_editable_optional_question(self):
        other = self.question()
        question = self.required_when(
            other, "contains", ["x"], question_type=Types.MULTI_SELECT, min_selections=2
        )
        self.assertEqual(
            self.client.delete(
                factories.QuestionFactory.get_admin_url(other)
            ).status_code,
            status.HTTP_204_NO_CONTENT,
        )
        question.refresh_from_db()
        self.assertIsNone(question.required_when_question)
        self.assertEqual(question.required_when_operator, "")
        self.assertEqual(question.required_when_value, [])
        self.assertIsNone(question.min_selections)
        self.assert_saved(self.patch(question, description="Still editable"))

    def test_whole_numbers_need_a_whole_number_in_range(self):
        self.assert_refused(
            self.create(
                question_type="number",
                integer_only=True,
                min_value="0.5",
                max_value="0.9",
            ),
            "No whole number",
        )
        self.assert_saved(
            self.create(
                question_type="number", integer_only=True, min_value="0.5", max_value=1
            )
        )

    def test_an_exact_total_of_whole_numbers_is_whole(self):
        group = self.question(Types.REPEATING_GROUP)
        nodes = self.question(Types.NUMBER, parent=group, min_value=0)
        self.assert_saved(
            self.patch(
                group,
                column_totals=[
                    {"question": nodes.uuid.hex, "max": 10.5, "exact": True}
                ],
            )
        )
        self.assert_refused(self.patch(nodes, integer_only=True), "exact column total")
        self.assert_saved(
            self.patch(
                group,
                column_totals=[{"question": nodes.uuid.hex, "max": 10.5}],
            )
        )
        self.assert_saved(self.patch(nodes, integer_only=True))
        self.assert_refused(
            self.patch(
                group,
                column_totals=[
                    {"question": nodes.uuid.hex, "max": 10.5, "exact": True}
                ],
            ),
            "whole numbers only",
        )


class AnswerFormTest(FormMixin, TestCase):
    def test_the_rules_are_served_with_the_form(self):
        other = self.question()
        question = self.required_when(other, min_length=2, max_length=9)
        number = self.question(Types.NUMBER, integer_only=True)
        group = self.question(Types.REPEATING_GROUP)
        self.required_when(other, parent=group, max_length=5)
        data = {
            entry["uuid"]: entry
            for entry in serializers.QuestionWithAnswerSerializer(
                self.checklist.get_questions(),
                many=True,
                context={"completion": self.completion},
            ).data
        }
        entry = data[str(question.uuid)]
        self.assertEqual(str(entry["required_when_question"]), other.uuid.hex)
        self.assertEqual(entry["required_when_operator"], "not_empty")
        self.assertEqual((entry["min_length"], entry["max_length"]), (2, 9))
        self.assertFalse(entry["required"])
        self.assertTrue(data[str(number.uuid)]["integer_only"])
        self.assertIsNone(data[str(number.uuid)]["required_when_question"])
        column = data[str(group.uuid)]["children"][0]
        self.assertEqual(str(column["required_when_question"]), other.uuid.hex)
        self.assertEqual(column["max_length"], 5)


class AnsweredFormTest(FormMixin, TestCase):
    """What editors who are not staff may change once people have answered."""

    def setUp(self):
        super().setUp()
        self.other = self.question()
        self.free = self.question()
        self.answer(self.other, "Something")

    def refused(self, question, **attrs):
        try:
            answered_changes.check_question_update(question, attrs)
        except exceptions.ValidationError:
            return True
        return False

    def test_no_new_condition_makes_a_question_required(self):
        condition = {
            "required_when_question": self.other,
            "required_when_operator": "not_empty",
        }
        self.assertTrue(self.refused(self.free, **condition))
        with self.assertRaises(exceptions.ValidationError):
            answered_changes.check_question_create(self.checklist, condition)
        question = self.required_when(self.other, "contains", ["x"])
        self.assertTrue(self.refused(question, required_when_operator="not_empty"))
        self.assertFalse(self.refused(question, description="Reworded"))
        with self.assertRaises(exceptions.ValidationError):
            answered_changes.check_question_copy(question)

    def test_a_requirement_may_be_relaxed(self):
        question = self.required_when(self.other)
        self.assertFalse(self.refused(question, required_when_question=None))
        always = self.question(required=True)
        self.assertFalse(
            self.refused(
                always,
                required=False,
                required_when_question=self.other,
                required_when_operator="not_empty",
            )
        )

    def test_the_limits_of_an_answered_question_stay(self):
        self.assertTrue(self.refused(self.other, max_length=3))
        self.assertTrue(self.refused(self.other, min_length=3))
        self.assertFalse(self.refused(self.free, min_length=3))


class CopyRulesTest(FormMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.kind = self.question(Types.SINGLE_SELECT, description="Kind")
        self.option = factories.QuestionOptionFactory(question=self.kind, label="Other")
        self.details = self.required_when(
            self.kind, "in", [self.option.uuid.hex], description="Details", max_length=9
        )

    def test_a_copied_form_points_at_its_own_question_and_option(self):
        copy = copying.copy_checklist(self.checklist, "Copy")
        kind = copy.questions.get(description="Kind")
        details = copy.questions.get(description="Details")
        self.assertEqual(details.required_when_question, kind)
        self.assertEqual(details.required_when_operator, "in")
        self.assertEqual(
            details.required_when_value, [kind.question_options.get().uuid.hex]
        )
        self.assertEqual(details.max_length, 9)

    def test_a_question_copied_alone_keeps_its_condition(self):
        copy = copying.copy_question(self.details)
        self.assertEqual(copy.required_when_question, self.kind)
        self.assertEqual(copy.required_when_value, [self.option.uuid.hex])
