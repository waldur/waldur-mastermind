from typing import Any, cast

from rest_framework import status, test

from waldur_core.checklist import enums, models
from waldur_core.checklist.tests import factories
from waldur_core.checklist.tests.test_export_alias_autofill import AdminMixin

TEXT = enums.QuestionTypes.TEXT_INPUT
GROUP = enums.QuestionTypes.REPEATING_GROUP
SECTION = enums.QuestionTypes.SECTION


class HiddenFromApplicantTest(AdminMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.WORKFLOW_STEP
        )

    def test_flag_is_saved_and_returned(self):
        response = self.create(hidden_from_applicant=True)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(response.data["hidden_from_applicant"])
        question = models.Question.objects.get(uuid=response.data["uuid"])
        self.assertTrue(question.hidden_from_applicant)

    def test_flag_is_off_by_default(self):
        response = self.create()

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(response.data["hidden_from_applicant"])

    def test_a_section_and_a_repeating_group_can_be_hidden(self):
        for question_type in (SECTION, GROUP):
            with self.subTest(question_type=question_type):
                response = self.create(
                    question_type=question_type, hidden_from_applicant=True
                )
                self.assertEqual(
                    response.status_code, status.HTTP_201_CREATED, response.data
                )

    def test_only_a_workflow_step_form_hides_answers(self):
        for checklist_type in (
            enums.ChecklistTypes.PROPOSAL_COMPLIANCE,
            enums.ChecklistTypes.RESOURCE_REQUEST,
            enums.ChecklistTypes.PROJECT_COMPLIANCE,
        ):
            with self.subTest(checklist_type=checklist_type):
                checklist = factories.ChecklistFactory(checklist_type=checklist_type)
                response = self.create(checklist=checklist, hidden_from_applicant=True)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("hidden_from_applicant", response.data)

    def test_a_title_or_instructions_has_nothing_to_hide(self):
        for question_type in (
            enums.QuestionTypes.TITLE,
            enums.QuestionTypes.INSTRUCTIONS,
        ):
            with self.subTest(question_type=question_type):
                response = self.create(
                    question_type=question_type, hidden_from_applicant=True
                )
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                self.assertIn("hidden_from_applicant", response.data)

    def test_a_question_of_a_repeating_group_is_hidden_with_its_group(self):
        group = factories.QuestionFactory(checklist=self.checklist, question_type=GROUP)

        response = self.create(
            parent=group.uuid.hex,
            hidden_from_applicant=True,
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("hidden_from_applicant", response.data)

    def test_clearing_the_flag_is_always_allowed(self):
        question = factories.QuestionFactory(
            checklist=self.checklist, hidden_from_applicant=True
        )
        self.checklist.checklist_type = enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        self.checklist.save()

        response = self.update(question, hidden_from_applicant=False)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class HiddenQuerySetTest(test.APITestCase):
    def test_questions_of_a_hidden_section_are_hidden(self):
        checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.WORKFLOW_STEP
        )
        hidden_section = factories.QuestionFactory(
            checklist=checklist, question_type=SECTION, hidden_from_applicant=True
        )
        shown_section = factories.QuestionFactory(
            checklist=checklist, question_type=SECTION
        )
        own = factories.QuestionFactory(checklist=checklist, hidden_from_applicant=True)
        in_hidden = factories.QuestionFactory(
            checklist=checklist, section=hidden_section
        )
        factories.QuestionFactory(checklist=checklist, section=shown_section)
        factories.QuestionFactory(checklist=checklist)

        group = factories.QuestionFactory(
            checklist=checklist, question_type=GROUP, hidden_from_applicant=True
        )
        cell = factories.QuestionFactory(checklist=checklist, parent=group)

        self.assertCountEqual(
            cast(Any, checklist.questions).hidden_from_applicant(),
            [hidden_section, own, in_hidden, group, cell],
        )


class HiddenConditionTest(AdminMixin, test.APITestCase):
    """A question the applicant reads is never shown or hidden on an answer
    kept from them: whether it shows would tell them that answer."""

    def setUp(self):
        super().setUp()
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.secret = factories.QuestionFactory(
            checklist=self.checklist,
            description="Recommend rejection?",
            hidden_from_applicant=True,
        )
        self.shown = factories.QuestionFactory(
            checklist=self.checklist, description="Reason"
        )
        self.section = factories.QuestionFactory(
            checklist=self.checklist, question_type=SECTION, description="Notes"
        )

    def condition(self, question, depends_on):
        self.client.force_authenticate(self.staff)
        return self.client.post(
            factories.QuestionDependencyFactory.get_admin_list_url(),
            {
                "question": factories.QuestionFactory.get_admin_url(question),
                "depends_on_question": factories.QuestionFactory.get_admin_url(
                    depends_on
                ),
                "operator": "not_empty",
            },
            format="json",
        )

    def depend(self, question, depends_on):
        return factories.QuestionDependencyFactory(
            question=question,
            depends_on_question=depends_on,
            operator="not_empty",
            required_answer_value=[],
        )

    def reorder(self, *placements):
        self.client.force_authenticate(self.staff)
        return self.client.post(
            factories.ChecklistFactory.get_admin_url(self.checklist) + "reorder/",
            {
                "questions": [
                    {"uuid": q.uuid.hex, "section": s and s.uuid.hex}
                    for q, s in placements
                ]
            },
            format="json",
        )

    def assert_refused(self, response):
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Recommend rejection?", str(response.data))

    def test_a_shown_question_cannot_depend_on_a_hidden_one(self):
        self.assert_refused(self.condition(self.shown, self.secret))
        self.assertFalse(models.QuestionDependency.objects.exists())

    def test_nor_on_a_question_of_a_hidden_section(self):
        self.section.hidden_from_applicant = True
        self.section.save()
        self.secret.hidden_from_applicant = False
        self.secret.section = self.section
        self.secret.save()

        self.assert_refused(self.condition(self.shown, self.secret))

    def test_a_hidden_question_may_depend_on_any(self):
        self.shown.hidden_from_applicant = True
        self.shown.save()
        self.assertEqual(
            self.condition(self.shown, self.secret).status_code,
            status.HTTP_201_CREATED,
        )
        other = factories.QuestionFactory(checklist=self.checklist)
        self.assertEqual(
            self.condition(self.secret, other).status_code, status.HTTP_201_CREATED
        )

    def test_a_question_others_depend_on_cannot_be_hidden(self):
        self.secret.hidden_from_applicant = False
        self.secret.save()
        self.depend(self.shown, self.secret)

        self.assert_refused(self.update(self.secret, hidden_from_applicant=True))
        self.secret.refresh_from_db()
        self.assertFalse(self.secret.hidden_from_applicant)

    def test_nor_can_its_section(self):
        self.secret.hidden_from_applicant = False
        self.secret.section = self.section
        self.secret.save()
        self.depend(self.shown, self.secret)

        self.assert_refused(self.update(self.section, hidden_from_applicant=True))

    def test_a_question_depending_on_a_hidden_one_cannot_be_shown(self):
        self.shown.hidden_from_applicant = True
        self.shown.save()
        self.depend(self.shown, self.secret)

        self.assert_refused(self.update(self.shown, hidden_from_applicant=False))

    def test_nor_moved_out_of_a_hidden_section(self):
        self.section.hidden_from_applicant = True
        self.section.save()
        self.shown.section = self.section
        self.shown.save()
        self.depend(self.shown, self.secret)

        self.assert_refused(self.update(self.shown, section=None))
        response = self.reorder(
            (self.secret, None), (self.shown, None), (self.section, None)
        )
        self.assert_refused(response)
        self.shown.refresh_from_db()
        self.assertEqual(self.shown.section, self.section)

    def test_nor_shown_by_deleting_its_hidden_section(self):
        self.section.hidden_from_applicant = True
        self.section.save()
        self.shown.section = self.section
        self.shown.save()
        self.depend(self.shown, self.secret)
        self.client.force_authenticate(self.staff)

        response = self.client.delete(
            factories.QuestionFactory.get_admin_url(self.section)
        )

        self.assert_refused(response)
        self.assertTrue(models.Question.objects.filter(pk=self.section.pk).exists())


class HiddenFormTypeTest(AdminMixin, test.APITestCase):
    def test_a_form_with_hidden_questions_keeps_its_type(self):
        checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.WORKFLOW_STEP
        )
        question = factories.QuestionFactory(
            checklist=checklist, hidden_from_applicant=True
        )
        self.client.force_authenticate(self.staff)
        url = factories.ChecklistFactory.get_admin_url(checklist)

        response = self.client.patch(
            url, {"checklist_type": "proposal_compliance"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("checklist_type", response.data)

        question.hidden_from_applicant = False
        question.save()
        response = self.client.patch(
            url, {"checklist_type": "proposal_compliance"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
