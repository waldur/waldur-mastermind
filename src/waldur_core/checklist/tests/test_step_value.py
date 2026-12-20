"""A NUMBER or RATING question that takes answers in steps: 0 to 5 in half
points, say."""

from decimal import Decimal

from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers
from waldur_core.checklist.tests import factories, test_answer_rules
from waldur_core.checklist.tests.test_repeating_group import RepeatingGroupMixin
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

Types = enums.QuestionTypes
FormMixin = test_answer_rules.FormMixin


class StepValidationTest(FormMixin, TestCase):
    def test_an_answer_off_the_step_is_refused(self):
        for question_type in (Types.NUMBER, Types.RATING):
            question = self.question(
                question_type, min_value=0, max_value=5, step_value="0.5"
            )
            with self.subTest(question_type=question_type):
                for answer in (0, 4.5, 5, "2.5", 3):
                    self.assertTrue(question.is_valid_answer(answer), answer)
                for answer in (4.3, "4.3", 0.1, 5.5, -0.5):
                    self.assertFalse(question.is_valid_answer(answer), answer)

    def test_the_steps_count_from_the_minimum(self):
        question = self.question(Types.NUMBER, min_value=1, step_value=2)
        self.assertTrue(question.is_valid_answer(3))
        self.assertTrue(question.is_valid_answer(101))
        self.assertFalse(question.is_valid_answer(4))

    def test_without_a_minimum_the_steps_count_from_zero(self):
        question = self.question(Types.NUMBER, step_value="0.25")
        self.assertTrue(question.is_valid_answer(1.75))
        self.assertTrue(question.is_valid_answer(-0.25))
        self.assertFalse(question.is_valid_answer(1.8))

    def test_steps_are_counted_in_decimals_not_floats(self):
        # 0.3 % 0.1 is 0.09999999999999998 in floats.
        question = self.question(Types.NUMBER, min_value=0, step_value="0.1")
        for answer in (0.3, 0.7, 1.1, "2.9"):
            self.assertTrue(question.is_valid_answer(answer), answer)
        self.assertFalse(question.is_valid_answer(0.35))

    def test_huge_answers_are_checked_never_raised(self):
        # Without a maximum nothing bounds the count of steps.
        question = self.question(Types.NUMBER, step_value="0.5")
        self.assertTrue(question.is_valid_answer(1e30))
        self.assertTrue(question.is_valid_answer("-1e30"))
        for answer in (1e100, "1e100", -1e100, "1e30001", 10**400, "1" * 400 + ".5"):
            with self.subTest(answer=str(answer)[:20]):
                self.assertFalse(question.is_valid_answer(answer))
                self.assertNotEqual(self.validate(question, answer), "")
                self.assertIsNotNone(question.number_range_error(answer))

    def test_a_number_too_large_for_a_float_is_refused(self):
        for question_type in (Types.NUMBER, Types.RATING, Types.YEAR):
            question = self.question(question_type, min_value=0)
            with self.subTest(question_type=question_type):
                self.assertFalse(question.is_valid_answer(10**400))
                self.assertNotEqual(self.validate(question, 10**400), "")

    def test_without_a_step_validation_is_unchanged(self):
        number = self.question(Types.NUMBER, min_value=0, max_value=5)
        self.assertTrue(number.is_valid_answer(4.3))
        self.assertFalse(number.is_valid_answer(5.5))
        # A rating takes whole points, as before.
        rating = self.question(Types.RATING, min_value=0, max_value=5)
        self.assertTrue(rating.is_valid_answer(4))
        self.assertTrue(rating.is_valid_answer("3"))
        self.assertFalse(rating.is_valid_answer(4.5))
        self.assertFalse(rating.is_valid_answer(True))

    def test_a_refusal_names_the_scale(self):
        question = self.question(
            Types.RATING, min_value=0, max_value=5, step_value="0.5"
        )
        for answer in (4.3, 5.5):
            with self.subTest(answer=answer):
                self.assertIn(
                    "Enter a number between 0 and 5 in steps of 0.5.",
                    self.validate(question, answer),
                )
        self.assertEqual(self.validate(question, 4.5), "")

    def test_a_refusal_names_the_range_a_question_sets(self):
        cases = [
            ({"min_value": 1, "max_value": 5}, 6, "Enter a number between 1 and 5."),
            ({"min_value": 1}, 0, "Enter a number of at least 1."),
            ({"max_value": 5}, 6, "Enter a number of at most 5."),
            ({"step_value": "0.5"}, 0.3, "Enter a number in steps of 0.5."),
            (
                {"min_value": 1, "step_value": 2},
                4,
                "Enter a number of at least 1 in steps of 2.",
            ),
        ]
        for limits, answer, message in cases:
            with self.subTest(limits=limits):
                question = self.question(Types.NUMBER, **limits)
                self.assertIn(message, self.validate(question, answer))

    def test_a_number_too_large_to_check_is_told_so(self):
        cases = [
            (Types.NUMBER, {"step_value": "0.5"}),
            (Types.NUMBER, {"min_value": 0, "step_value": "0.5"}),
            (Types.RATING, {"min_value": 0, "step_value": "0.5"}),
            (Types.NUMBER, {"max_value": 0, "step_value": "0.5"}),
        ]
        for question_type, limits in cases:
            question = self.question(question_type, **limits)
            for value in (1e61, 10**400, -(10**400)):
                if (value < 0) == ("max_value" not in limits):
                    continue
                with self.subTest(limits=limits, value=value):
                    error = self.validate(question, value)
                    self.assertIn("too large to check against steps of 0.5", error)
                    self.assertNotIn("Enter a number in steps", error)
        # Outside the range, the range is named as before.
        question = self.question(
            Types.NUMBER, min_value=0, max_value=5, step_value="0.5"
        )
        self.assertIn(
            "Enter a number between 0 and 5 in steps of 0.5.",
            self.validate(question, 10**400),
        )

    def test_a_fraction_on_a_whole_point_rating_names_the_rule(self):
        cases = [
            ({"min_value": 1, "max_value": 5}, "Enter a whole number between 1 and 5."),
            ({"min_value": 1}, "Enter a whole number of at least 1."),
            ({"max_value": 5}, "Enter a whole number of at most 5."),
            ({}, "Enter a whole number."),
        ]
        for limits, message in cases:
            with self.subTest(limits=limits):
                question = self.question(Types.RATING, **limits)
                self.assertIn(message, self.validate(question, 4.5))

    def test_a_condition_on_a_stepped_rating_takes_its_steps(self):
        rating = self.question(Types.RATING, min_value=0, max_value=5, step_value="0.5")
        self.assertIsNone(serializers.condition_value_error(rating, "equals", 4.5))
        self.assertIn(
            "between two steps",
            serializers.condition_value_error(rating, "equals", 4.3),
        )
        # Without a step of its own the question may take a call's scale,
        # which only its app knows: a fraction is let through.
        plain = self.question(Types.RATING)
        self.assertIsNone(serializers.condition_value_error(plain, "equals", 4.5))

    def test_a_step_is_enforced_on_any_checklist(self):
        # An onboarding form, not a call's: the step is the question's own.
        checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.ONBOARDING_CUSTOMER_DATA
        )
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=checklist, scope=structure_fixtures.ProjectFixture().project
        )
        question = self.question(
            Types.NUMBER, checklist=checklist, min_value=0, step_value=10
        )
        self.assertIn("in steps of 10", self.validate(question, 15))
        self.assertEqual(self.validate(question, 20), "")

    def test_an_app_may_validate_against_other_limits(self):
        # The app owning the checklist gives the question limits of its own.
        question = self.question(Types.RATING)

        def scaled(found):
            found.min_value = Decimal(0)
            found.max_value = Decimal(5)
            found.step_value = Decimal("0.5")
            return found

        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": question.uuid.hex, "answer_data": 4.3},
            context={"completion": self.completion, "effective_question": scaled},
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("between 0 and 5 in steps of 0.5", str(serializer.errors))
        question.refresh_from_db()
        self.assertIsNone(question.step_value)

    def test_the_step_is_served_with_the_form(self):
        question = self.question(Types.RATING, min_value=0, step_value="0.5")
        group = self.question(Types.REPEATING_GROUP)
        self.question(Types.NUMBER, parent=group, step_value=2)
        data = {
            entry["uuid"]: entry
            for entry in serializers.QuestionWithAnswerSerializer(
                self.checklist.get_questions(),
                many=True,
                context={"completion": self.completion},
            ).data
        }
        self.assertEqual(
            Decimal(data[str(question.uuid)]["step_value"]), Decimal("0.5")
        )
        column = data[str(group.uuid)]["children"][0]
        self.assertEqual(Decimal(column["step_value"]), 2)


class GroupStepTest(RepeatingGroupMixin, TestCase):
    def test_a_cell_off_the_step_is_refused_naming_it(self):
        self.make_group()
        self.cores.step_value = 2
        self.cores.save()
        self.assertEqual(
            self.group.group_answer_errors([self.row(cores=4)]),
            ["Row 1: “Cores”: Enter a number of at least 1 in steps of 2."],
        )
        self.assertEqual(self.group.group_answer_errors([self.row(cores=5)]), [])

    def test_a_huge_cell_is_refused_not_raised(self):
        self.make_group()
        self.cores.step_value = 2
        self.cores.save()
        for cores in (10**100, 10**400):
            with self.subTest(cores=str(cores)[:10]):
                self.assertEqual(
                    len(self.group.group_answer_errors([self.row(cores=cores)])), 1
                )


class AdminStepTest(FormMixin, test.APITestCase):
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

    def test_a_step_is_saved_for_number_and_rating_questions(self):
        for question_type in ("number", "rating"):
            with self.subTest(question_type=question_type):
                response = self.create(
                    question_type=question_type,
                    min_value="0",
                    max_value="5",
                    step_value="0.5",
                )
                self.assert_saved(response)
                self.assertEqual(Decimal(response.json()["step_value"]), Decimal("0.5"))

    def test_a_step_is_refused_on_other_types(self):
        for question_type in ("year", "text_input", "boolean"):
            with self.subTest(question_type=question_type):
                self.assert_refused(
                    self.create(question_type=question_type, step_value="1"),
                    "NUMBER and RATING",
                )

    def test_a_step_must_be_positive(self):
        for step in ("0", "-1"):
            with self.subTest(step=step):
                self.assert_refused(
                    self.create(question_type="number", step_value=step), "step_value"
                )

    def test_a_step_must_divide_the_range(self):
        self.assert_refused(
            self.create(
                question_type="rating", min_value="0", max_value="5", step_value="2"
            ),
            "divide",
        )
        # Against the range already stored.
        question = self.question(Types.RATING, min_value=0, max_value=4, step_value=2)
        self.assert_refused(self.patch(question, max_value="5"), "divide")

    def test_a_trigger_on_a_stepped_rating_takes_its_steps(self):
        values = {
            "question_type": "rating",
            "min_value": "0",
            "max_value": "5",
            "step_value": "0.5",
            "operator": "equals",
        }
        self.assert_saved(self.create(**values, review_answer_value=4.5))
        self.assert_refused(
            self.create(**values, review_answer_value=4.3), "between two steps"
        )

    def test_whole_numbers_must_lie_on_the_steps(self):
        self.assert_refused(
            self.create(
                question_type="number",
                integer_only=True,
                min_value="0.5",
                step_value="1",
            ),
            "No whole number lies on the steps",
        )
        self.assert_saved(
            self.create(
                question_type="number",
                integer_only=True,
                min_value="0.5",
                step_value="0.5",
            )
        )
        self.assert_refused(
            self.create(
                question_type="number",
                integer_only=True,
                min_value="0.5",
                max_value="0.9",
                step_value="0.2",
            ),
            "No whole number",
        )

    def test_a_step_is_dropped_with_its_type(self):
        question = self.question(Types.NUMBER, step_value=2)
        response = self.patch(question, question_type="text_input")
        self.assert_saved(response, step_value=None)


class AdminServesStepTest(FormMixin, test.APITestCase):
    def test_admin_serializer_returns_the_step(self):
        question = self.question(Types.NUMBER, step_value="0.5")
        data = serializers.QuestionAdminSerializer(
            question, context={"request": None}
        ).data
        self.assertEqual(Decimal(data["step_value"]), Decimal("0.5"))
