"""CONFIRMATION questions: declarations that only a ticked box answers."""

from unittest import mock

from django.test import TestCase
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers, tasks, utils
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

CONFIRMATION = enums.QuestionTypes.CONFIRMATION


class ConfirmationQuestionTest(TestCase):
    def setUp(self):
        self.checklist = factories.ChecklistFactory()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )
        self.question = self.confirmation(required=True)

    def confirmation(self, **kwargs):
        return factories.QuestionFactory(
            checklist=self.checklist,
            description="I have read the terms of reference",
            question_type=CONFIRMATION,
            operator="",
            **kwargs,
        )

    def answer(self, value, question=None, user=None):
        models.Answer.objects.create(
            completion=self.completion,
            question=question or self.question,
            user=user or structure_fixtures.UserFixture().user,
            answer_data=value,
        )

    def validate(self, value):
        serializer = serializers.AnswerSubmitSerializer(
            data={"question_uuid": self.question.uuid.hex, "answer_data": value},
            context={"completion": self.completion},
        )
        return serializer.is_valid()

    @property
    def unanswered(self):
        return self.completion.get_unanswered_required_question_ids()

    def test_ticked_box_answers_the_question(self):
        self.answer(True)
        self.assertEqual(self.unanswered, set())
        self.assertEqual(self.completion.get_completion_percentage(), 100)

    def test_unticked_box_leaves_a_required_question_unanswered(self):
        self.answer(False)
        self.assertEqual(self.unanswered, {self.question.id})
        self.assertEqual(self.completion.get_completion_percentage(), 0)

    def test_unticking_overrides_the_tick_of_another_user(self):
        self.answer(True)
        self.answer(False)
        self.assertEqual(self.unanswered, {self.question.id})

    def test_progress_names_only_ticked_ones_as_answered(self):
        unticked = self.confirmation(required=False)
        self.confirmation(required=False)
        self.answer(True)
        self.answer(False, question=unticked)
        self.assertEqual(
            self.completion.get_progress().answered_question_ids, {self.question.id}
        )

    def test_progress_leaves_out_a_hidden_answer(self):
        hidden = self.confirmation(required=True)
        factories.QuestionDependencyFactory(
            question=hidden,
            depends_on_question=self.question,
            operator="equals",
            required_answer_value=True,
        )
        self.answer(True, question=hidden)
        self.answer(False)
        progress = self.completion.get_progress()
        self.assertEqual(progress.answered_question_ids, set())
        self.assertEqual(progress.unanswered_required_question_ids, {self.question.id})

    def test_questions_that_depend_on_it_follow_the_tick(self):
        shown = factories.QuestionFactory(
            checklist=self.checklist, required=True, operator=""
        )
        factories.QuestionDependencyFactory(
            question=shown,
            depends_on_question=self.question,
            operator="equals",
            required_answer_value=True,
        )
        conditional = factories.QuestionFactory(
            checklist=self.checklist,
            operator="",
            required_when_question=self.question,
            required_when_operator="equals",
            required_when_value=True,
        )
        self.answer(False)
        self.assertEqual(self.unanswered, {self.question.id})
        self.answer(True)
        self.assertEqual(self.unanswered, {shown.id, conditional.id})

    def test_each_confirmation_is_needed(self):
        other = self.confirmation(required=True)
        self.answer(True)
        self.assertEqual(self.unanswered, {other.id})

    def test_optional_confirmation_may_stay_unticked(self):
        optional = self.confirmation(required=False)
        self.answer(True)
        self.answer(False, question=optional)
        self.assertEqual(self.unanswered, set())

    def test_draft_may_be_saved_unticked(self):
        self.assertTrue(self.validate(True))
        self.assertTrue(self.validate(False))

    def test_other_values_are_refused(self):
        for value in ("true", 1, [True], {}):
            with self.subTest(value=value):
                self.assertFalse(self.validate(value))

    def test_required_confirmation_in_a_group_is_ticked_in_every_row(self):
        group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.REPEATING_GROUP,
            operator="",
        )
        child = self.confirmation(parent=group, required=True)
        key = child.uuid.hex
        self.assertTrue(group.is_group_answer_complete([{key: True}, {key: True}]))
        self.assertFalse(group.is_group_answer_complete([{key: True}, {key: False}]))

    def test_conditions_ask_only_whether_it_is_ticked(self):
        for operator, _label in enums.ConditionOperators.choices:
            with self.subTest(operator=operator):
                self.assertEqual(
                    utils.is_valid_operator_for_question_type(CONFIRMATION, operator),
                    operator == "equals",
                )
        self.assertTrue(utils.is_valid_condition_value(True, CONFIRMATION, "equals"))
        self.assertFalse(utils.is_valid_condition_value(False, CONFIRMATION, "equals"))

    def test_changing_a_yes_no_question_makes_no_unanswered(self):
        question = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=enums.QuestionTypes.BOOLEAN,
            required=True,
            operator="",
        )
        self.answer(True)
        self.answer(False, question=question)
        self.assertEqual(self.unanswered, set())
        question.question_type = CONFIRMATION
        question.save()
        self.assertEqual(self.unanswered, {question.id})


class ConfirmationQuestionAdminTest(test.APITestCase):
    """Editing a confirmation through the checklists administration."""

    def setUp(self):
        self.staff = structure_fixtures.UserFixture().staff
        self.client.force_authenticate(self.staff)
        self.checklist = factories.ChecklistFactory()

    def create(self, **kwargs):
        return self.client.post(
            factories.QuestionFactory.get_admin_list_url(),
            {
                "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
                "description": "I have read the terms of reference",
                "question_type": CONFIRMATION,
                "required": True,
                "order": 1,
                **kwargs,
            },
            format="json",
        )

    def patch(self, question, **kwargs):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), kwargs, format="json"
        )

    def question(self, question_type=CONFIRMATION, **kwargs):
        kwargs.setdefault("operator", "")
        return factories.QuestionFactory(
            checklist=self.checklist, question_type=question_type, **kwargs
        )

    def test_create_and_edit(self):
        response = self.create()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        question = models.Question.objects.get(uuid=response.data["uuid"])
        response = self.patch(question, description="I agree")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_trigger_and_guidance_ask_whether_it_is_ticked(self):
        response = self.create(
            operator="equals",
            review_answer_value=True,
            always_show_guidance=False,
            guidance_operator="equals",
            guidance_answer_value=True,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        question = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertTrue(question.should_trigger_review(True))
        self.assertFalse(question.should_trigger_review(False))

    def test_other_triggers_and_guidance_are_refused(self):
        guidance = {"always_show_guidance": False}
        for trigger in (
            {"operator": "equals", "review_answer_value": False},
            {"review_answer_value": False},
            {"operator": "not_equals", "review_answer_value": True},
            {
                **guidance,
                "guidance_operator": "equals",
                "guidance_answer_value": False,
            },
            {
                **guidance,
                "guidance_operator": "not_equals",
                "guidance_answer_value": True,
            },
        ):
            with self.subTest(trigger=trigger):
                self.assertEqual(
                    self.create(**trigger).status_code, status.HTTP_400_BAD_REQUEST
                )

    def test_guidance_for_an_unticked_box_is_refused_without_sending_the_type(self):
        response = self.patch(
            self.question(),
            always_show_guidance=False,
            guidance_operator="equals",
            guidance_answer_value=False,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_yes_no_question_keeps_guidance_for_no(self):
        response = self.create(
            question_type=enums.QuestionTypes.BOOLEAN,
            always_show_guidance=False,
            guidance_operator="equals",
            guidance_answer_value=False,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    @mock.patch.object(
        tasks.recompute_checklist_completions,
        "delay",
        side_effect=tasks.recompute_checklist_completions,
    )
    def test_changing_an_answered_yes_no_question(self, _delay):
        """A "No" no longer counts, and a review trigger on it is cleared."""
        question = self.question(
            enums.QuestionTypes.BOOLEAN,
            required=True,
            operator="equals",
            review_answer_value=False,
        )
        completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist, scope=structure_factories.ProjectFactory()
        )
        models.Answer.objects.create(
            completion=completion, question=question, user=self.staff, answer_data=False
        )
        completion.update_completion_status()
        self.assertTrue(completion.is_completed)

        with self.captureOnCommitCallbacks(execute=True):
            response = self.patch(question, question_type=CONFIRMATION)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        completion.refresh_from_db()
        self.assertFalse(completion.is_completed)
        question.refresh_from_db()
        self.assertEqual(question.review_answer_value, [])

    def test_type_change_needs_conditions_it_can_meet(self):
        for value, expected in (
            (False, status.HTTP_400_BAD_REQUEST),
            (True, status.HTTP_200_OK),
        ):
            with self.subTest(value=value):
                question = self.question(enums.QuestionTypes.BOOLEAN)
                factories.QuestionDependencyFactory(
                    question=self.question(enums.QuestionTypes.TEXT_INPUT),
                    depends_on_question=question,
                    operator="equals",
                    required_answer_value=value,
                )
                response = self.patch(question, question_type=CONFIRMATION)
                self.assertEqual(response.status_code, expected, response.data)
