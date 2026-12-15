"""Once people have answered a call's form, its managers change it only in ways
that keep their answers valid. Staff are not limited."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.enums import QuestionTypes
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.structure.tests import factories as structure_factories

from .test_call_owned_forms import (
    CHECKLISTS_URL,
    DEPENDENCIES_URL,
    OPTIONS_URL,
    QUESTIONS_URL,
    OwnedFormsMixin,
    checklist_url,
    question_url,
)


def option_url(option):
    return checklist_factories.QuestionOptionFactory.get_admin_url(option)


def dependency_url(dependency):
    return checklist_factories.QuestionDependencyFactory.get_admin_url(dependency)


class AnsweredFormMixin(OwnedFormsMixin):
    def setUp(self):
        super().setUp()
        Question = checklist_factories.QuestionFactory
        self.number = Question(
            checklist=self.form,
            description="Budget",
            question_type=QuestionTypes.NUMBER,
            max_value=100,
        )
        self.select = Question(
            checklist=self.form,
            description="Field",
            question_type=QuestionTypes.SINGLE_SELECT,
        )
        self.first = checklist_factories.QuestionOptionFactory(question=self.select)
        self.second = checklist_factories.QuestionOptionFactory(question=self.select)
        self.blank = Question(checklist=self.form, description="Comments")
        self.condition = checklist_factories.QuestionDependencyFactory(
            question=self.number,
            depends_on_question=self.select,
            operator="not_empty",
            required_answer_value=[],
        )
        self.completion = self.complete(self.number, self.select, self.question)

    def complete(self, *questions):
        # A scope holds one completion of a form.
        completion = checklist_models.ChecklistCompletion.objects.create(
            checklist=self.form, scope=structure_factories.UserFactory()
        )
        for question in questions:
            checklist_factories.AnswerFactory(question=question, completion=completion)
        return completion

    def snapshot(self):
        """Everything a refused change must leave as it is."""
        return (
            list(
                checklist_models.Question.objects.filter(checklist=self.form)
                .order_by("pk")
                .values()
            ),
            list(
                checklist_models.QuestionOption.objects.filter(
                    question__checklist=self.form
                )
                .order_by("pk")
                .values()
            ),
            list(
                checklist_models.QuestionDependency.objects.filter(
                    question__checklist=self.form
                )
                .order_by("pk")
                .values()
            ),
        )

    def refused_changes(self):
        """A change from each "Refused" row, and the question it names."""
        section = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Funding",
            question_type=QuestionTypes.SECTION,
        )
        self.number.section = section
        self.number.save(update_fields=["section"])
        required = checklist_factories.QuestionFactory(
            checklist=self.form, description="Mandatory", required=True
        )
        add_required = {
            "checklist": checklist_url(self.form),
            "description": "Needed",
            "question_type": QuestionTypes.TEXT_INPUT,
            "required": True,
        }
        condition_on_answered = {
            "question": question_url(self.question),
            "depends_on_question": question_url(self.blank),
            "operator": "not_empty",
        }
        condition_on_section = {
            "question": question_url(section),
            "depends_on_question": question_url(self.blank),
            "operator": "not_empty",
        }
        return [
            ("post", QUESTIONS_URL, add_required, "Needed"),
            ("patch", question_url(self.blank), {"required": True}, "Comments"),
            ("post", question_url(required) + "duplicate/", None, "Mandatory"),
            ("patch", question_url(self.number), {"max_value": 50}, "Budget"),
            (
                "patch",
                question_url(self.number),
                {"dependency_logic_operator": "or"},
                "Budget",
            ),
            (
                "patch",
                question_url(self.number),
                {"question_type": QuestionTypes.TEXT_INPUT, "max_value": None},
                "Budget",
            ),
            (
                "post",
                DEPENDENCIES_URL,
                condition_on_answered,
                self.question.description,
            ),
            ("delete", dependency_url(self.condition), None, "Budget"),
            ("post", DEPENDENCIES_URL, condition_on_section, "Funding"),
            ("delete", question_url(self.number), None, "Budget"),
            ("delete", option_url(self.first), None, "Field"),
        ]

    def send(self, method, url, payload):
        return getattr(self.client, method)(url, payload, format="json")


class AnsweredFormManagerTest(AnsweredFormMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.call_manager)

    def test_safe_changes_are_allowed(self):
        plain_section = checklist_factories.QuestionFactory(
            checklist=self.form, question_type=QuestionTypes.SECTION
        )
        changes = [
            (
                "patch",
                checklist_url(self.form),
                {"name": "Renamed", "description": "Why"},
            ),
            (
                "patch",
                question_url(self.number),
                {
                    "description": "Total budget",
                    "user_guidance": "In euros",
                    "order": 99,
                    "section": plain_section.uuid.hex,
                },
            ),
            (
                "post",
                QUESTIONS_URL,
                {
                    "checklist": checklist_url(self.form),
                    "description": "Optional",
                    "question_type": QuestionTypes.TEXT_INPUT,
                },
            ),
            (
                "post",
                OPTIONS_URL,
                {"question": question_url(self.select), "label": "New"},
            ),
            ("patch", option_url(self.first), {"label": "Renamed", "order": 5}),
            ("post", question_url(self.blank) + "duplicate/", None),
            # Anything but required for a question nobody has answered.
            (
                "patch",
                question_url(self.blank),
                {"question_type": QuestionTypes.NUMBER, "max_value": 3},
            ),
            (
                "post",
                DEPENDENCIES_URL,
                {
                    "question": question_url(self.blank),
                    "depends_on_question": question_url(self.number),
                    "operator": "not_empty",
                },
            ),
            ("delete", question_url(self.blank), None),
        ]
        for method, url, payload in changes:
            response = self.send(method, url, payload)
            self.assertIn(
                response.status_code,
                (
                    status.HTTP_200_OK,
                    status.HTTP_201_CREATED,
                    status.HTTP_204_NO_CONTENT,
                ),
                (url, payload, response.data),
            )

    def test_risky_changes_are_refused_naming_the_question(self):
        for method, url, payload, name in self.refused_changes():
            before = self.snapshot()
            response = self.send(method, url, payload)
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                (method, url, payload, response.data),
            )
            self.assertIn(f'"{name}"', str(response.data), (url, payload))
            self.assertEqual(self.snapshot(), before, (url, payload))

    def test_an_answered_question_keeps_out_of_sections_with_conditions(self):
        section = checklist_factories.QuestionFactory(
            checklist=self.form, question_type=QuestionTypes.SECTION
        )
        checklist_factories.QuestionDependencyFactory(
            question=section,
            depends_on_question=self.select,
            operator="not_empty",
            required_answer_value=[],
        )
        response = self.client.patch(
            question_url(self.number), {"section": section.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Budget"', str(response.data))
        response = self.client.patch(
            question_url(self.blank), {"section": section.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def add_condition(self, question, on=None):
        return checklist_factories.QuestionDependencyFactory(
            question=question,
            depends_on_question=on or self.blank,
            operator="not_empty",
            required_answer_value=[],
        )

    def test_a_sections_condition_logic_stays_while_it_holds_answers(self):
        section = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Funding",
            question_type=QuestionTypes.SECTION,
        )
        self.add_condition(section)
        self.add_condition(section, on=self.select)
        self.number.section = section
        self.number.save(update_fields=["section"])
        before = self.snapshot()
        response = self.client.patch(
            question_url(section), {"dependency_logic_operator": "or"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Funding" holds question "Budget"', str(response.data))
        self.assertEqual(self.snapshot(), before)

    def test_a_hidden_required_question_stays_hidden(self):
        # Shown, it would be required in forms people have already sent.
        hidden = checklist_factories.QuestionFactory(
            checklist=self.form, description="Ethics", required=True
        )
        hiding = self.add_condition(hidden)
        section = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Annex",
            question_type=QuestionTypes.SECTION,
        )
        section_condition = self.add_condition(section)
        inner = checklist_factories.QuestionFactory(
            checklist=self.form, description="Data plan", required=True, section=section
        )
        refused = [
            ("delete", dependency_url(hiding), None, '"Ethics" is required'),
            (
                "patch",
                question_url(hidden),
                {"dependency_logic_operator": "or"},
                '"Ethics" is required',
            ),
            (
                "patch",
                question_url(inner),
                {"section": None},
                '"Data plan" is required',
            ),
            (
                "delete",
                dependency_url(section_condition),
                None,
                '"Annex" holds question "Data plan"',
            ),
            (
                "delete",
                question_url(section),
                None,
                '"Annex" holds question "Data plan"',
            ),
            # Deleting it deletes the condition hiding them.
            ("delete", question_url(self.blank), None, "is required"),
        ]
        for method, url, payload, message in refused:
            before = self.snapshot()
            response = self.send(method, url, payload)
            self.assertEqual(
                response.status_code,
                status.HTTP_400_BAD_REQUEST,
                (method, url, payload, response.data),
            )
            self.assertIn(message, str(response.data), url)
            self.assertEqual(self.snapshot(), before, url)

        self.client.force_authenticate(self.staff)
        response = self.client.delete(dependency_url(hiding))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)

    def test_a_question_an_answered_questions_condition_uses_stays(self):
        # Deleting it would delete the condition.
        self.condition.delete()
        checklist_factories.QuestionDependencyFactory(
            question=self.number,
            depends_on_question=self.blank,
            operator="not_empty",
            required_answer_value=[],
        )
        response = self.client.delete(question_url(self.blank))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Budget"', str(response.data))
        self.assertTrue(
            checklist_models.Question.objects.filter(pk=self.blank.pk).exists()
        )

    def test_a_repeating_groups_questions_count_as_answered(self):
        group = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Team",
            question_type=QuestionTypes.REPEATING_GROUP,
        )
        member = checklist_factories.QuestionFactory(
            checklist=self.form, parent=group, description="Member"
        )
        self.complete(group)

        response = self.client.get(checklist_url(self.form, "questions"))
        flags = {q["description"]: q["has_answers"] for q in response.data}
        self.assertTrue(flags["Member"])

        response = self.client.patch(
            question_url(member), {"question_type": QuestionTypes.NUMBER}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Member"', str(response.data))
        response = self.client.delete(question_url(member))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.patch(
            question_url(self.blank), {"parent": group.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.client.patch(
            question_url(member), {"description": "Team member"}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_form_without_answers_changes_freely(self):
        checklist_models.Answer.objects.filter(question__checklist=self.form).delete()
        for method, url, payload, _name in self.refused_changes():
            response = self.send(method, url, payload)
            self.assertIn(
                response.status_code,
                (
                    status.HTTP_200_OK,
                    status.HTTP_201_CREATED,
                    status.HTTP_204_NO_CONTENT,
                ),
                (method, url, payload, response.data),
            )

    def test_the_answer_count_and_flags_are_returned(self):
        self.complete(self.number)
        # A completion nobody has answered yet does not count.
        checklist_models.ChecklistCompletion.objects.create(
            checklist=self.form, scope=structure_factories.UserFactory()
        )
        response = self.client.get(checklist_url(self.form))
        self.assertEqual(response.data["answered_completions_count"], 2)
        second = self.own_step_form(self.call, "Second review", "expert_review")
        response = self.client.get(checklist_url(second))
        self.assertEqual(response.data["answered_completions_count"], 0)

        response = self.client.get(checklist_url(self.form, "questions"))
        flags = {q["description"]: q["has_answers"] for q in response.data}
        self.assertTrue(flags["Budget"])
        self.assertFalse(flags["Comments"])
        response = self.client.get(question_url(self.blank))
        self.assertFalse(response.data["has_answers"])

    def test_a_form_the_manager_only_reads_says_so_without_its_count(self):
        # Other calls' applicants may have answered a form the call shares.
        shared = self.step_form("Shared review")
        self.call.workflow_steps.filter(key="technical_assessment").update(
            checklist=shared
        )
        checklist_models.ChecklistCompletion.objects.create(
            checklist=shared, scope=structure_factories.UserFactory()
        ).answers.create(
            user=self.staff,
            question=checklist_factories.QuestionFactory(checklist=shared),
        )
        response = self.client.get(CHECKLISTS_URL)
        forms = {f["name"]: f for f in response.data}
        self.assertFalse(forms["Shared review"]["can_edit"])
        self.assertIsNone(forms["Shared review"]["answered_completions_count"])
        self.assertTrue(forms["Own review"]["can_edit"])
        self.assertEqual(forms["Own review"]["answered_completions_count"], 1)
        response = self.client.get(checklist_url(shared))
        self.assertFalse(response.data["can_edit"])
        self.assertIsNone(response.data["answered_completions_count"])

        self.client.force_authenticate(self.staff)
        response = self.client.get(checklist_url(shared))
        self.assertTrue(response.data["can_edit"])
        self.assertEqual(response.data["answered_completions_count"], 1)

    def test_lists_ask_once_whatever_their_length(self):
        def count(url):
            """The queries that look for answers."""
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return sum('"checklist_answer"' in q["sql"] for q in queries)

        questions = checklist_url(self.form, "questions")
        checklists = CHECKLISTS_URL
        before = count(questions), count(checklists)
        for _ in range(3):
            checklist_factories.QuestionFactory(checklist=self.form)
        self.own_step_form(self.call, "Second review", "expert_review")
        self.assertEqual((count(questions), count(checklists)), before)


class AnsweredFormStaffTest(AnsweredFormMixin, test.APITestCase):
    def test_staff_make_every_change(self):
        self.client.force_authenticate(self.staff)
        for method, url, payload, _name in self.refused_changes():
            if url == question_url(self.number) and method == "delete":
                # Nobody deletes an answered question: its answers would go too.
                continue
            response = self.send(method, url, payload)
            self.assertIn(
                response.status_code,
                (
                    status.HTTP_200_OK,
                    status.HTTP_201_CREATED,
                    status.HTTP_204_NO_CONTENT,
                ),
                (method, url, payload, response.data),
            )


class AnsweredFormReorderTest(AnsweredFormMixin, test.APITestCase):
    """Reordering keeps answers, so it stays open on an answered form; only a
    move that would show or hide an answered question is refused."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.call_manager)
        self.section = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Details",
            question_type=QuestionTypes.SECTION,
        )

    def reorder(self, *placements, form=None):
        return self.client.post(
            checklist_url(form or self.form, "reorder"),
            {
                "questions": [
                    {"uuid": q.uuid.hex, "section": s and s.uuid.hex}
                    for q, s in placements
                ]
            },
            format="json",
        )

    def placements(self, **sections):
        """Every top-level question, newest first, in the named sections."""
        return [
            (q, sections.get(q.description))
            for q in self.form.questions.filter(parent__isnull=True).order_by("-pk")
        ]

    def test_call_manager_reorders_an_answered_form(self):
        response = self.reorder(*self.placements(Budget=self.section))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.number.refresh_from_db()
        self.assertEqual(self.number.section, self.section)
        first = self.form.questions.order_by("order", "id").first()
        self.assertEqual(first, self.section)

    def test_an_answered_question_keeps_out_of_sections_with_conditions(self):
        checklist_factories.QuestionDependencyFactory(
            question=self.section,
            depends_on_question=self.select,
            operator="not_empty",
            required_answer_value=[],
        )
        before = self.snapshot()
        response = self.reorder(*self.placements(Budget=self.section))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('"Budget"', str(response.data))
        self.assertEqual(self.snapshot(), before)

        response = self.reorder(*self.placements(Comments=self.section))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_staff_move_answered_questions_anywhere(self):
        checklist_factories.QuestionDependencyFactory(
            question=self.section,
            depends_on_question=self.select,
            operator="not_empty",
            required_answer_value=[],
        )
        self.client.force_authenticate(self.staff)
        response = self.reorder(*self.placements(Budget=self.section))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_another_calls_manager_cannot_reorder_the_form(self):
        self.client.force_authenticate(self.other_manager)
        before = self.snapshot()
        response = self.reorder(*self.placements())
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.snapshot(), before)


class AnsweredHiddenFromApplicantTest(AnsweredFormMixin, test.APITestCase):
    """Answers given while hidden from the applicant stay hidden: a call's
    managers cannot show them. Staff can."""

    def setUp(self):
        super().setUp()
        self.client.force_authenticate(self.call_manager)
        self.section = checklist_factories.QuestionFactory(
            checklist=self.form,
            description="Confidential",
            question_type=QuestionTypes.SECTION,
            hidden_from_applicant=True,
        )

    def patch(self, question, **fields):
        return self.client.patch(question_url(question), fields, format="json")

    def assert_refused(self, response, *names):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        for name in names:
            self.assertIn(name, str(response.data))

    def test_an_answered_hidden_question_stays_hidden(self):
        self.question.hidden_from_applicant = True
        self.question.save()
        before = self.snapshot()

        self.assert_refused(
            self.patch(self.question, hidden_from_applicant=False), "Own question"
        )
        self.assertEqual(self.snapshot(), before)

    def test_and_in_its_hidden_section(self):
        self.question.section = self.section
        self.question.save()

        self.assert_refused(self.patch(self.question, section=None), "Own question")
        self.assert_refused(
            self.patch(self.section, hidden_from_applicant=False),
            "Confidential",
            "Own question",
        )
        response = self.client.delete(question_url(self.section))
        self.assert_refused(response, "Own question")
        response = self.client.post(
            checklist_url(self.form, "reorder"),
            {
                "questions": [
                    {"uuid": q.uuid.hex, "section": None}
                    for q in self.form.questions.filter(parent__isnull=True)
                ]
            },
            format="json",
        )
        self.assert_refused(response, "Own question")
        self.question.refresh_from_db()
        self.assertEqual(self.question.section, self.section)

    def test_an_answered_question_can_still_be_hidden(self):
        response = self.patch(self.question, hidden_from_applicant=True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_an_unanswered_hidden_question_can_be_shown(self):
        self.blank.hidden_from_applicant = True
        self.blank.section = self.section
        self.blank.save()

        response = self.patch(self.blank, hidden_from_applicant=False, section=None)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.patch(self.section, hidden_from_applicant=False)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_staff_show_them(self):
        self.question.hidden_from_applicant = True
        self.question.save()
        self.client.force_authenticate(self.staff)

        response = self.patch(self.question, hidden_from_applicant=False)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
