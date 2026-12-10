from unittest import mock

from ddt import data, ddt, unpack
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import enums, models, serializers, tasks, utils
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import fixtures as structure_fixtures

QuestionTypes = enums.QuestionTypes
TITLE = QuestionTypes.TITLE
INSTRUCTIONS = QuestionTypes.INSTRUCTIONS
SECTION = QuestionTypes.SECTION


class LayoutMixin:
    def make_form(self):
        """A form: a title, instructions, a section holding a required and
        an optional question, and a required question outside it."""
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )

        def question(order, question_type, **kwargs):
            return factories.QuestionFactory(
                checklist=self.checklist,
                order=order,
                question_type=question_type,
                operator="",
                **kwargs,
            )

        self.title = question(0, TITLE, description="Application")
        self.instructions = question(1, INSTRUCTIONS, description="Fill in all.")
        self.consent = question(2, QuestionTypes.BOOLEAN, required=True)
        self.section = question(3, SECTION, description="Team")
        self.lead = question(4, QuestionTypes.TEXT_INPUT, required=True)
        self.lead.section = self.section
        self.lead.save()
        self.note = question(5, QuestionTypes.TEXT_AREA)
        self.note.section = self.section
        self.note.save()
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist,
            scope=structure_fixtures.ProjectFixture().project,
        )

    def answer(self, question, answer_data):
        return factories.AnswerFactory(
            completion=self.completion, question=question, answer_data=answer_data
        )

    def hide_section_unless_consent(self):
        factories.QuestionDependencyFactory(
            question=self.section,
            depends_on_question=self.consent,
            required_answer_value=True,
            operator="equals",
        )


@ddt
class DisplayOnlyAnswerTest(LayoutMixin, TestCase):
    def setUp(self):
        self.make_form()

    @data(TITLE, INSTRUCTIONS, SECTION)
    def test_no_answer_is_valid(self, question_type):
        question = factories.QuestionFactory(question_type=question_type)
        for answer_data in ("text", True, 1, [], None):
            self.assertFalse(question.is_valid_answer(answer_data))
            self.assertFalse(utils.is_valid_answer(answer_data, question_type))

    @data(TITLE, INSTRUCTIONS, SECTION)
    def test_answer_is_refused_on_submit(self, question_type):
        question = factories.QuestionFactory(
            checklist=self.checklist, question_type=question_type
        )
        for answer_data in ("text", None):
            serializer = serializers.AnswerSubmitSerializer(
                data={"question_uuid": question.uuid.hex, "answer_data": answer_data},
                context={"completion": self.completion},
            )
            self.assertFalse(serializer.is_valid())
            self.assertIn("takes no answer", str(serializer.errors))


class LayoutProgressTest(LayoutMixin, TestCase):
    def setUp(self):
        self.make_form()

    def test_display_only_elements_are_listed_and_shown(self):
        questions = list(self.checklist.get_questions())
        self.assertEqual(
            questions,
            [
                self.title,
                self.instructions,
                self.consent,
                self.section,
                self.lead,
                self.note,
            ],
        )
        self.assertEqual(
            self.checklist.get_visible_questions(self.completion), questions
        )

    def test_display_only_elements_are_not_counted(self):
        progress = self.completion.get_progress()
        self.assertEqual(
            progress.visible_question_ids,
            {self.consent.id, self.lead.id, self.note.id},
        )
        self.assertEqual(
            progress.unanswered_required_question_ids, {self.consent.id, self.lead.id}
        )
        self.assertEqual(progress.percentage, 0)

        self.answer(self.consent, True)
        self.answer(self.lead, "Ada")
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)
        self.assertEqual(self.completion.get_completion_percentage(), 66.7)

    def test_required_question_in_a_section_still_blocks_completion(self):
        self.answer(self.consent, True)
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)
        self.assertEqual(
            self.completion.get_unanswered_required_question_ids(), {self.lead.id}
        )

    def test_form_of_display_only_elements_is_complete(self):
        checklist = factories.ChecklistFactory()
        for question_type in (TITLE, INSTRUCTIONS, SECTION):
            factories.QuestionFactory(checklist=checklist, question_type=question_type)
        progress = checklist.get_progress({})
        self.assertEqual(progress.percentage, 100)
        self.assertEqual(progress.unanswered_required_question_ids, set())

    def test_hidden_section_hides_its_questions(self):
        self.hide_section_unless_consent()
        self.answer(self.consent, False)
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)
        visible = self.checklist.get_visible_questions(self.completion)
        self.assertNotIn(self.section, visible)
        self.assertNotIn(self.lead, visible)
        self.assertNotIn(self.note, visible)
        self.assertIn(self.title, visible)

        self.answer(self.consent, True)
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)
        self.assertIn(self.lead, self.checklist.get_visible_questions(self.completion))

    def test_hidden_section_hides_group_questions_that_depend_on_it(self):
        self.hide_section_unless_consent()
        group = factories.QuestionFactory(
            checklist=self.checklist,
            order=6,
            question_type=QuestionTypes.REPEATING_GROUP,
            required=True,
            operator="",
        )
        name, role = (
            factories.QuestionFactory(
                checklist=self.checklist,
                parent=group,
                order=order,
                question_type=QuestionTypes.TEXT_INPUT,
                required=True,
                operator="",
            )
            for order in (7, 8)
        )
        # The role column is asked only once the lead, inside the section, has
        # an answer.
        factories.QuestionDependencyFactory(
            question=role,
            depends_on_question=self.lead,
            required_answer_value=[],
            operator="not_empty",
        )
        self.answer(self.lead, "Ada")
        self.answer(group, [{name.uuid.hex: "Grace"}])
        consent = self.answer(self.consent, True)
        self.assertEqual(
            self.completion.get_unanswered_required_question_ids(), {group.id}
        )

        consent.answer_data = False
        consent.save()
        self.assertEqual(self.completion.get_unanswered_required_question_ids(), set())

    def test_loop_through_a_section_hides_it_whatever_the_order(self):
        # Saved directly: the admin API refuses this loop.
        self.hide_section_unless_consent()
        factories.QuestionDependencyFactory(
            question=self.consent,
            depends_on_question=self.lead,
            required_answer_value="x",
            operator="equals",
        )
        self.answer(self.consent, True)
        self.answer(self.lead, "x")
        answers = self.completion.get_latest_answers()
        by_id = {q.id: q for q in self.checklist.get_visibility_questions()}
        loop = [self.section.id, self.consent.id, self.lead.id]
        for order in (loop, loop[::-1]):
            questions = [by_id[pk] for pk in order]
            shown = utils.visible_question_ids(questions, answers)
            self.assertFalse(set(loop) & shown, order)

    def test_question_in_a_section_keeps_its_own_conditions(self):
        factories.QuestionDependencyFactory(
            question=self.lead,
            depends_on_question=self.consent,
            required_answer_value=True,
            operator="equals",
        )
        self.answer(self.consent, False)
        visible = self.checklist.get_visible_questions(self.completion)
        self.assertIn(self.section, visible)
        self.assertIn(self.note, visible)
        self.assertNotIn(self.lead, visible)

    @mock.patch.object(
        tasks.recompute_checklist_completions,
        "delay",
        side_effect=tasks.recompute_checklist_completions,
    )
    def test_moving_a_required_question_out_of_a_hidden_section_recomputes(self, delay):
        self.hide_section_unless_consent()
        self.answer(self.consent, False)
        self.completion.refresh_from_db()
        self.assertTrue(self.completion.is_completed)

        self.lead.section = None
        self.lead.save()
        self.completion.refresh_from_db()
        self.assertFalse(self.completion.is_completed)

    def test_deleting_a_section_keeps_its_questions(self):
        self.section.delete()
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.section)

    def test_form_lists_the_section_of_each_question(self):
        data = serializers.QuestionWithAnswerSerializer(
            self.checklist.get_questions(),
            many=True,
            context={"completion": self.completion},
        ).data
        sections = {item["description"]: item["section"] for item in data}
        self.assertEqual(sections[self.lead.description], self.section.uuid)
        self.assertIsNone(sections[self.consent.description])
        self.assertIsNone(sections["Team"])


@ddt
class LayoutAdminTest(LayoutMixin, test.APITestCase):
    def setUp(self):
        self.make_form()
        self.client.force_authenticate(structure_fixtures.UserFixture().staff)
        self.url = factories.QuestionFactory.get_admin_list_url()

    def payload(self, **kwargs):
        payload = {
            "checklist": factories.ChecklistFactory.get_admin_url(self.checklist),
            "description": "Budget",
            "question_type": QuestionTypes.NUMBER,
        }
        payload.update(kwargs)
        return payload

    def post(self, **kwargs):
        return self.client.post(self.url, self.payload(**kwargs), format="json")

    def patch(self, question, payload):
        return self.client.patch(
            factories.QuestionFactory.get_admin_url(question), payload, format="json"
        )

    def add_dependency(self, question, depends_on, value=True):
        return self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(question),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    depends_on
                ),
                "required_answer_value": value,
                "operator": "equals",
            },
            format="json",
        )

    @data(TITLE, INSTRUCTIONS, SECTION)
    def test_display_only_element_is_created(self, question_type):
        response = self.post(question_type=question_type, description="Heading")
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(response.data["required"])

    @data(
        {"required": True},
        {"always_requires_review": True},
        {"operator": "equals", "review_answer_value": "x"},
        {
            "always_show_guidance": False,
            "guidance_operator": "equals",
            "guidance_answer_value": "x",
        },
    )
    def test_display_only_element_takes_no_answer_settings(self, settings):
        for question_type in (TITLE, INSTRUCTIONS, SECTION):
            response = self.post(question_type=question_type, **settings)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, question_type
            )

    @data(
        ({"required": True}, "cannot be required"),
        ({"always_requires_review": True}, "cannot trigger a review"),
        ({"operator": "equals", "review_answer_value": "x"}, "cannot trigger a review"),
        # A review or guidance on a "No" answer is still a setting.
        (
            {"operator": "equals", "review_answer_value": False},
            "cannot trigger a review",
        ),
        (
            {
                "always_show_guidance": False,
                "guidance_operator": "equals",
                "guidance_answer_value": "x",
            },
            "guidance cannot depend on one",
        ),
        (
            {"guidance_operator": "equals", "guidance_answer_value": False},
            "guidance cannot depend on one",
        ),
    )
    @unpack
    def test_question_keeping_answer_settings_cannot_become_display_only(
        self, settings, message
    ):
        models.Question.objects.filter(pk=self.note.pk).update(**settings)
        response = self.patch(self.note, {"question_type": TITLE})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(message, str(response.data))

    @data(*(value for value, _ in enums.ChecklistTypes.CHOICES))
    def test_display_only_elements_are_for_call_forms_only(self, checklist_type):
        checklist = factories.ChecklistFactory(checklist_type=checklist_type)
        question = factories.QuestionFactory(checklist=checklist, operator="")
        url = factories.ChecklistFactory.get_admin_url(checklist)
        created = self.post(checklist=url, question_type=TITLE)
        changed = self.patch(question, {"question_type": SECTION})
        moved = self.patch(self.instructions, {"checklist": url})
        if checklist_type in ("proposal_compliance", "workflow_step"):
            self.assertEqual(created.status_code, status.HTTP_201_CREATED)
            self.assertEqual(changed.status_code, status.HTTP_200_OK)
            self.assertEqual(moved.status_code, status.HTTP_200_OK)
            return
        for response in (created, changed, moved):
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("only be used in the forms of a call", str(response.data))

    def test_form_with_display_only_elements_stays_a_call_form(self):
        url = factories.ChecklistFactory.get_admin_url(self.checklist)
        offering = {"checklist_type": enums.ChecklistTypes.OFFERING_COMPLIANCE}
        response = self.client.patch(url, offering)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklist_type", response.data)
        response = self.client.patch(
            url, {"checklist_type": enums.ChecklistTypes.WORKFLOW_STEP}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        self.checklist.questions.filter(
            question_type__in=QuestionTypes.DISPLAY_ONLY_TYPES
        ).delete()
        response = self.client.patch(url, offering)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_title_cannot_become_required(self):
        response = self.patch(self.title, {"required": True})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_is_placed_in_a_section(self):
        response = self.post(section=self.section.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(str(response.data["section"]), self.section.uuid.hex)
        question = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertEqual(question.section, self.section)

    def test_question_is_moved_out_of_a_section(self):
        response = self.patch(self.lead, {"section": None})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.lead.refresh_from_db()
        self.assertIsNone(self.lead.section)

    @data(TITLE, INSTRUCTIONS)
    def test_title_and_instructions_can_be_in_a_section(self, question_type):
        response = self.post(question_type=question_type, section=self.section.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_section_must_be_a_section(self):
        response = self.post(section=self.consent.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("SECTION", str(response.data))

    def test_section_must_be_in_the_same_checklist(self):
        other = factories.ChecklistFactory()
        response = self.post(
            checklist=factories.ChecklistFactory.get_admin_url(other),
            section=self.section.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_section_cannot_be_inside_a_section(self):
        response = self.post(question_type=SECTION, section=self.section.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.patch(self.section, {"section": self.section.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_repeating_group_can_be_in_a_section(self):
        response = self.post(
            question_type=QuestionTypes.REPEATING_GROUP,
            section=self.section.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        group = models.Question.objects.get(uuid=response.data["uuid"])

        # Its questions follow the group; they are not placed on their own.
        response = self.post(
            question_type=QuestionTypes.TEXT_INPUT,
            parent=group.uuid.hex,
            section=self.section.uuid.hex,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("repeating group", str(response.data))

    @data(TITLE, INSTRUCTIONS, SECTION)
    def test_display_only_element_cannot_go_in_a_repeating_group(self, question_type):
        group = factories.QuestionFactory(
            checklist=self.checklist,
            question_type=QuestionTypes.REPEATING_GROUP,
            operator="",
        )
        response = self.post(question_type=question_type, parent=group.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_section_with_questions_keeps_its_type(self):
        response = self.patch(self.section, {"question_type": TITLE})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

        empty = factories.QuestionFactory(
            checklist=self.checklist, question_type=SECTION, operator=""
        )
        response = self.patch(empty, {"question_type": TITLE})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_section_holding_questions_stays_in_its_checklist(self):
        other = factories.ChecklistFactory.get_admin_url(
            factories.ChecklistFactory(checklist_type=self.checklist.checklist_type)
        )
        response = self.patch(self.section, {"checklist": other})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another checklist", str(response.data))

        models.Question.objects.filter(section=self.section).update(section=None)
        response = self.patch(self.section, {"checklist": other})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_listing_questions_in_a_section_costs_no_query_per_question(self):
        url = factories.ChecklistFactory.get_admin_url(self.checklist) + "questions/"

        def queries():
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return len(captured)

        models.Question.objects.filter(section=self.section).update(section=None)
        outside = queries()
        models.Question.objects.filter(pk__in=[self.lead.pk, self.note.pk]).update(
            section=self.section
        )
        self.assertEqual(queries(), outside)

    def test_elements_of_the_same_order_keep_their_places(self):
        self.checklist.questions.update(order=0)
        # Into a section and back: the database then reads the title last.
        for section in (self.section, None):
            models.Question.objects.filter(pk=self.title.pk).update(section=section)
        expected = list(self.checklist.questions.order_by("id"))
        self.assertEqual(list(self.checklist.get_questions()), expected)
        self.assertEqual(list(self.checklist.get_visibility_questions()), expected)

        uuids = [question.uuid.hex for question in expected]
        for url in (
            factories.ChecklistFactory.get_admin_url(self.checklist) + "questions/",
            self.url,
        ):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual([row["uuid"] for row in response.data], uuids)

    def test_question_others_depend_on_cannot_become_display_only(self):
        self.hide_section_unless_consent()
        response = self.patch(self.consent, {"question_type": TITLE, "required": False})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("depend", str(response.data))

    def test_answered_question_cannot_become_display_only(self):
        self.answer(self.note, "Some notes")
        response = self.patch(self.note, {"question_type": INSTRUCTIONS})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("answers", str(response.data))

    def test_unanswered_question_can_become_display_only(self):
        response = self.patch(self.note, {"question_type": INSTRUCTIONS})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    @data(TITLE, INSTRUCTIONS, SECTION)
    def test_no_condition_can_depend_on_a_display_only_element(self, question_type):
        element = factories.QuestionFactory(
            checklist=self.checklist, question_type=question_type, operator=""
        )
        response = self.add_dependency(self.note, element, "x")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no question can depend on it", str(response.data))

    def test_display_only_element_can_have_conditions(self):
        for element in (self.title, self.instructions, self.section):
            response = self.add_dependency(element, self.consent)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )

    def test_section_cannot_depend_on_a_question_inside_it(self):
        response = self.add_dependency(self.section, self.note, "x")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_a_section_depends_on_cannot_be_placed_in_it(self):
        self.hide_section_unless_consent()
        response = self.patch(self.consent, {"section": self.section.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_condition_looping_through_a_section_is_refused(self):
        self.hide_section_unless_consent()
        response = self.add_dependency(self.consent, self.lead, "x")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("depend on itself", str(response.data))

    def test_condition_looping_outside_sections_is_accepted_as_before(self):
        # Shown for either of two answers, a question still opens through the
        # first when the second waits on it.
        source, funding = (
            factories.QuestionFactory(
                checklist=self.checklist,
                question_type=QuestionTypes.BOOLEAN,
                dependency_logic_operator="or",
            )
            for _ in range(2)
        )
        for question, depends_on in (
            (source, self.consent),
            (source, funding),
            (funding, source),
        ):
            response = self.add_dependency(question, depends_on)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )

    def test_question_a_section_waits_on_indirectly_cannot_be_placed_in_it(self):
        self.hide_section_unless_consent()
        funded = factories.QuestionFactory(
            checklist=self.checklist, question_type=QuestionTypes.BOOLEAN
        )
        factories.QuestionDependencyFactory(
            question=self.consent,
            depends_on_question=funded,
            required_answer_value=True,
            operator="equals",
        )
        response = self.patch(funded, {"section": self.section.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot be inside it", str(response.data))
