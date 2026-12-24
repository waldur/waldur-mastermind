"""A NUMBER question that holds the sum of other questions of its checklist:
an overall score adding up the criterion scores."""

from rest_framework import status, test

from waldur_core.checklist import copying, enums, models
from waldur_core.checklist.tests import factories
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

Types = enums.QuestionTypes
SCORES = ("0", "0.5", "1", "1.5", "2", "2.5", "3", "3.5", "4", "4.5", "5")


class SumMixin(ApiTestCaseHost):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.PROJECT_METADATA
        )
        self.fixture.customer.project_metadata_checklist = self.checklist
        self.fixture.customer.save()
        self.criteria = [
            self.score_question(order, description)
            for order, description in enumerate(
                ("Excellence", "Impact", "Implementation"), start=1
            )
        ]
        self.total = factories.QuestionFactory(
            checklist=self.checklist,
            description="Overall score",
            question_type=Types.NUMBER,
            operator="",
            order=4,
        )
        self.total.sum_of.set(self.criteria)

    def score_question(self, order, description, checklist=None):
        question = factories.QuestionFactory(
            checklist=checklist or self.checklist,
            description=description,
            question_type=Types.SINGLE_SELECT,
            operator="",
            order=order,
        )
        for index, label in enumerate(SCORES):
            factories.QuestionOptionFactory(question=question, label=label, order=index)
        return question

    def option(self, question, label):
        return question.question_options.get(label=label).uuid.hex

    def submit(self, *answers, user=None):
        self.client.force_authenticate(user or self.fixture.owner)
        return self.client.post(
            structure_factories.ProjectFactory.get_url(
                self.fixture.project, action="submit_answers"
            ),
            [
                {"question_uuid": question.uuid.hex, "answer_data": value}
                for question, value in answers
            ],
            format="json",
        )

    def score(self, question, label, user=None):
        return self.submit((question, [self.option(question, label)]), user=user)

    @property
    def completion(self):
        return models.ChecklistCompletion.objects.get(checklist=self.checklist)

    def stored_total(self):
        completion = models.ChecklistCompletion.objects.filter(
            checklist=self.checklist
        ).first()
        if completion is None:
            return None
        answer = completion.get_latest_answers().get(self.total.id)
        return None if answer is None else answer.answer_data


class SumAnswerTest(SumMixin, test.APITestCase):
    def test_the_sum_follows_each_saved_input(self):
        excellence, impact, implementation = self.criteria
        response = self.score(excellence, "4.5")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # Unanswered inputs count as 0 until they are answered.
        self.assertEqual(self.stored_total(), 4.5)
        self.score(impact, "3")
        self.assertEqual(self.stored_total(), 7.5)
        self.score(implementation, "5")
        self.assertEqual(self.stored_total(), 12.5)
        # A changed input changes it again; a whole sum is stored whole.
        self.score(excellence, "4")
        self.assertEqual(self.stored_total(), 12)
        self.assertIsInstance(self.stored_total(), int)

    def test_several_inputs_in_one_request(self):
        excellence, impact, implementation = self.criteria
        self.submit(
            (excellence, [self.option(excellence, "4.5")]),
            (impact, [self.option(impact, "3")]),
            (implementation, [self.option(implementation, "5")]),
        )
        self.assertEqual(self.stored_total(), 12.5)

    def test_the_sum_is_empty_while_no_input_is_answered(self):
        excellence, impact, _ = self.criteria
        self.assertIsNone(self.stored_total())
        self.score(excellence, "2")
        self.score(impact, "1")
        self.submit((excellence, None))
        self.assertEqual(self.stored_total(), 1)
        self.submit((impact, None))
        self.assertIsNone(self.stored_total())
        self.assertFalse(self.completion.answers.filter(question=self.total).exists())

    def test_number_and_rating_inputs_add_their_number(self):
        number = factories.QuestionFactory(
            checklist=self.checklist, question_type=Types.NUMBER, operator=""
        )
        rating = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=Types.RATING,
            operator="",
            min_value=0,
            max_value=10,
        )
        self.total.sum_of.set([number, rating])
        self.submit((number, 2.25), (rating, 7))
        self.assertEqual(self.stored_total(), 9.25)

    def test_a_sum_of_sums_follows_its_inputs(self):
        excellence, impact, _ = self.criteria
        grand_total = factories.QuestionFactory(
            checklist=self.checklist, question_type=Types.NUMBER, operator=""
        )
        bonus = factories.QuestionFactory(
            checklist=self.checklist, question_type=Types.NUMBER, operator=""
        )
        grand_total.sum_of.set([self.total, bonus])
        self.submit((bonus, 1))
        self.score(excellence, "4")
        self.score(impact, "2.5")
        latest = self.completion.get_latest_answers()
        self.assertEqual(latest[grand_total.id].answer_data, 7.5)

    def test_the_sum_counts_the_latest_answer_of_each_input(self):
        excellence, impact, _ = self.criteria
        self.score(excellence, "4", user=self.fixture.owner)
        self.score(impact, "2", user=self.fixture.manager)
        self.assertEqual(self.stored_total(), 6)
        self.score(excellence, "1", user=self.fixture.manager)
        self.assertEqual(self.stored_total(), 3)


class SumOfShownInputsTest(SumMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.extra = factories.QuestionFactory(
            checklist=self.checklist,
            description="Extra points",
            question_type=Types.NUMBER,
            operator="",
            order=5,
        )
        self.has_extra = factories.QuestionFactory(
            checklist=self.checklist,
            description="Any extra points?",
            question_type=Types.BOOLEAN,
            operator="",
            order=0,
        )
        factories.QuestionDependencyFactory(
            question=self.extra,
            depends_on_question=self.has_extra,
            required_answer_value=True,
            operator="equals",
        )
        self.total.sum_of.add(self.extra)

    def test_an_input_hidden_by_its_condition_is_not_added_up(self):
        self.submit((self.has_extra, True), (self.extra, 5))
        self.score(self.criteria[0], "4")
        self.assertEqual(self.stored_total(), 9)
        # Hiding the input takes its answer out of the sum at once.
        self.submit((self.has_extra, False))
        self.assertEqual(self.stored_total(), 4)
        self.submit((self.has_extra, True))
        self.assertEqual(self.stored_total(), 9)


class SumIsReadOnlyTest(SumMixin, test.APITestCase):
    def test_answering_the_sum_directly_is_refused(self):
        response = self.submit((self.total, 12))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("sum of other questions", str(response.data))
        self.assertIsNone(self.stored_total())

    def test_changing_or_clearing_a_stored_sum_is_refused(self):
        self.score(self.criteria[0], "4")
        for value in (5, None):
            with self.subTest(value=value):
                response = self.submit((self.total, value))
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertEqual(self.stored_total(), 4)

    def test_the_stored_sum_sent_back_unchanged_is_let_through(self):
        # A form sends every answer it shows, the sum among them.
        excellence, impact, _ = self.criteria
        self.score(excellence, "4")
        response = self.submit((self.total, 4), (impact, [self.option(impact, "1")]))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored_total(), 5)

    def test_the_stored_sum_sent_back_as_text_is_kept_a_number(self):
        self.score(self.criteria[0], "4")
        response = self.submit((self.total, "4.0"))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored_total(), 4)
        self.assertIsInstance(self.stored_total(), int)

    def test_the_stored_sum_is_let_through_outside_the_limits_of_its_question(self):
        excellence, impact, _ = self.criteria
        self.total.max_value = 5
        self.total.save()
        self.score(excellence, "4")
        self.score(impact, "3")
        self.assertEqual(self.stored_total(), 7)
        response = self.submit((self.total, 7))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_stored_sum_sent_after_a_changed_input_does_not_undo_it(self):
        # Sent after the input, the value the form was shown would overwrite
        # the sum the input's save just worked out.
        excellence, impact, _ = self.criteria
        self.score(excellence, "4")
        response = self.submit((impact, [self.option(impact, "1")]), (self.total, 4))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.stored_total(), 5)


class StoredSumTest(SumMixin, test.APITestCase):
    def test_a_stored_total_is_kept_until_an_input_is_saved(self):
        excellence, impact, _ = self.criteria
        self.score(excellence, "4")
        self.score(impact, "3")
        # A total stored as it was elsewhere, over only part of the inputs,
        # and written in bulk, as an import does.
        models.Answer.objects.filter(question=self.total).delete()
        models.Answer.objects.bulk_create(
            [
                models.Answer(
                    completion=self.completion,
                    question=self.total,
                    user=self.fixture.owner,
                    answer_data=4,
                )
            ]
        )
        # Changing the rule recalculates nothing.
        self.total.sum_of.remove(impact)
        self.total.sum_of.add(impact)
        self.assertEqual(self.stored_total(), 4)

        self.score(impact, "3.5")
        self.assertEqual(self.stored_total(), 7.5)

    def test_deleting_an_input_keeps_the_sum_and_a_completion_takes_it_along(self):
        excellence, impact, _ = self.criteria
        self.score(excellence, "4")
        self.score(impact, "3")
        # A change of the rule recalculates nothing.
        excellence.delete()
        self.assertEqual(self.stored_total(), 7)
        self.score(impact, "2")
        self.assertEqual(self.stored_total(), 2)
        self.completion.delete()
        self.assertFalse(models.Answer.objects.filter(question=self.total).exists())


class SumConfigurationTest(SumMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        # Only a call's form holds a sum: a workflow step's here.
        self.checklist.checklist_type = enums.ChecklistTypes.WORKFLOW_STEP
        self.checklist.save()
        self.client.force_authenticate(self.fixture.staff)

    def configure(self, question, inputs):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question),
            {"sum_of": [item.uuid.hex for item in inputs]},
            format="json",
        )

    def test_staff_set_and_read_the_inputs(self):
        excellence, impact, _ = self.criteria
        response = self.configure(self.total, [excellence, impact])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            {str(item) for item in response.data["sum_of"]},
            {excellence.uuid.hex, impact.uuid.hex},
        )
        self.assertEqual(set(self.total.sum_of.all()), {excellence, impact})

    def test_a_sum_is_shown_with_its_inputs_to_whoever_answers(self):
        self.client.force_authenticate(self.fixture.owner)
        response = self.client.get(
            structure_factories.ProjectFactory.get_url(
                self.fixture.project, action="checklist"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        questions = {
            question["uuid"]: question for question in response.data["questions"]
        }
        self.assertEqual(
            {str(item) for item in questions[self.total.uuid.hex]["sum_of"]},
            {question.uuid.hex for question in self.criteria},
        )
        self.assertEqual(questions[self.criteria[0].uuid.hex]["sum_of"], [])

    def assert_refused(self, response, reason):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(reason, str(response.data))

    def test_an_input_of_another_checklist_is_refused(self):
        other = self.score_question(1, "Elsewhere", factories.ChecklistFactory())
        self.assert_refused(self.configure(self.total, [other]), "another checklist")

    def test_the_question_itself_is_refused(self):
        self.assert_refused(
            self.configure(self.total, [self.total]), "part of its own sum"
        )

    def test_a_cycle_is_refused(self):
        other = factories.QuestionFactory(
            checklist=self.checklist, question_type=Types.NUMBER, operator=""
        )
        other.sum_of.set([self.total])
        self.assert_refused(self.configure(self.total, [other]), "depend on itself")

    def test_a_question_of_a_repeating_group_is_refused(self):
        group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=Types.REPEATING_GROUP,
            operator="",
        )
        row_score = factories.QuestionFactory(
            checklist=self.checklist,
            parent=group,
            question_type=Types.NUMBER,
            operator="",
        )
        self.assert_refused(self.configure(self.total, [row_score]), "repeating group")

    def test_a_select_with_an_option_that_is_not_a_number_is_refused(self):
        select = self.score_question(5, "Recommendation")
        factories.QuestionOptionFactory(question=select, label="Not applicable")
        self.assert_refused(self.configure(self.total, [select]), "Not applicable")

    def test_an_input_of_another_type_is_refused(self):
        text = factories.QuestionFactory(
            checklist=self.checklist, question_type=Types.TEXT_INPUT, operator=""
        )
        self.assert_refused(self.configure(self.total, [text]), "text_input")

    def test_only_a_number_question_holds_a_sum(self):
        rating = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=Types.RATING,
            operator="",
            min_value=0,
            max_value=5,
        )
        self.assert_refused(
            self.configure(rating, [self.criteria[0]]), "Only a NUMBER question"
        )

    def test_a_form_other_than_a_calls_is_refused(self):
        self.checklist.checklist_type = enums.ChecklistTypes.PROJECT_METADATA
        self.checklist.save()
        self.assert_refused(
            self.configure(self.total, [self.criteria[0]]), "form of a call"
        )

    def test_a_required_sum_is_refused(self):
        self.total.required = True
        self.total.save()
        self.assert_refused(
            self.configure(self.total, [self.criteria[0]]), "cannot be required"
        )
        self.total.required = False
        self.total.save()
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.total),
            {"required": True},
            format="json",
        )
        self.assert_refused(response, "cannot be required")

    def test_a_sum_required_under_a_condition_is_refused(self):
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.total),
            {
                "required_when_question": self.criteria[1].uuid.hex,
                "required_when_operator": "not_empty",
            },
            format="json",
        )
        self.assert_refused(response, "cannot be required")

    def test_a_sum_the_applicant_reads_over_a_hidden_input_is_refused(self):
        excellence = self.criteria[0]
        self.total.sum_of.clear()
        excellence.hidden_from_applicant = True
        excellence.save()
        self.assert_refused(self.configure(self.total, [excellence]), "hidden")
        self.assertFalse(self.total.sum_of.filter(pk=excellence.pk).exists())
        # Hidden from the applicant too, the sum may add it up.
        self.total.hidden_from_applicant = True
        self.total.save()
        response = self.configure(self.total, [excellence])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_hiding_an_input_of_a_sum_the_applicant_reads_is_refused(self):
        excellence = self.criteria[0]
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(excellence),
            {"hidden_from_applicant": True},
            format="json",
        )
        self.assert_refused(response, "hidden")
        excellence.refresh_from_db()
        self.assertFalse(excellence.hidden_from_applicant)

    def test_an_input_cannot_move_to_another_form(self):
        other = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.WORKFLOW_STEP
        )
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(self.criteria[0]),
            {"checklist": factories.ChecklistFactory.get_url(other)},
            format="json",
        )
        self.assert_refused(response, "another form")

    def test_a_new_sum_the_applicant_reads_over_a_hidden_input_is_refused(self):
        excellence = self.criteria[0]
        excellence.hidden_from_applicant = True
        excellence.save()
        response = self.client.post(
            factories.QuestionFactory.get_admin_list_url(),
            {
                "checklist": factories.ChecklistFactory.get_url(self.checklist),
                "description": "Another total",
                "question_type": Types.NUMBER,
                "sum_of": [excellence.uuid.hex],
            },
            format="json",
        )
        self.assert_refused(response, "hidden")
        self.assertFalse(
            models.Question.objects.filter(description="Another total").exists()
        )

    def test_a_form_holding_a_sum_keeps_to_the_forms_of_a_call(self):
        response = self.client.patch(
            factories.ChecklistFactory.get_url(self.checklist),
            {"checklist_type": enums.ChecklistTypes.FEEDBACK},
            format="json",
        )
        self.assert_refused(response, "sum")

    def test_an_input_keeps_to_what_a_sum_takes(self):
        excellence = self.criteria[0]
        response = self.client.patch(
            factories.QuestionFactory.get_admin_url(excellence),
            {"question_type": Types.TEXT_INPUT},
            format="json",
        )
        self.assert_refused(response, "part of a sum")
        option = excellence.question_options.first()
        response = self.client.patch(
            factories.QuestionOptionFactory.get_admin_url(option),
            {"label": "Excellent"},
            format="json",
        )
        self.assert_refused(response, "must be a number")
        response = self.client.patch(
            factories.QuestionOptionFactory.get_admin_url(option),
            {"label": "0.0"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class SumCopyTest(SumMixin, test.APITestCase):
    def test_a_copied_checklist_sums_its_own_questions(self):
        copy = copying.copy_checklist(self.checklist, "Copy")
        total = copy.questions.get(description="Overall score")
        self.assertEqual(
            set(total.sum_of.all()),
            set(copy.questions.filter(question_type=Types.SINGLE_SELECT)),
        )
        # The original keeps its own.
        self.assertEqual(set(self.total.sum_of.all()), set(self.criteria))
