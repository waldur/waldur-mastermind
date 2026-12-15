from unittest import mock

from rest_framework import exceptions, status, test

from waldur_core.checklist import enums, models, tasks, utils
from waldur_core.checklist.tests import factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.fixtures import ProjectFixture

QuestionTypes = enums.QuestionTypes


class ReorderTest(test.APITestCase):
    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.checklist = factories.ChecklistFactory(
            checklist_type=enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.intro = self.question(1, "Intro", QuestionTypes.TITLE)
        self.consent = self.question(2, "Consent", QuestionTypes.BOOLEAN)
        self.team = self.question(3, "Team", QuestionTypes.SECTION)
        self.lead = self.question(4, "Lead", section=self.team)
        self.budget = self.question(5, "Budget", QuestionTypes.SECTION)
        self.total = self.question(6, "Total", QuestionTypes.NUMBER)
        self.group = self.question(7, "Partners", QuestionTypes.REPEATING_GROUP)
        self.partner = self.question(1, "Partner", parent=self.group)

    def question(self, order, description, question_type=None, **kwargs):
        return factories.QuestionFactory(
            checklist=self.checklist,
            order=order,
            description=description,
            question_type=question_type or QuestionTypes.TEXT_INPUT,
            operator="",
            **kwargs,
        )

    def url(self, checklist=None):
        return (
            factories.ChecklistFactory.get_admin_url(checklist or self.checklist)
            + "reorder/"
        )

    def reorder(self, *placements):
        """``placements``: questions, or (question, section) pairs."""
        questions = []
        for placement in placements:
            question, section = (
                placement if isinstance(placement, tuple) else (placement, None)
            )
            questions.append(
                {"uuid": question.uuid.hex, "section": section and section.uuid.hex}
            )
        return self.client.post(self.url(), {"questions": questions}, format="json")

    def layout(self):
        """(description, section description) of each top-level question, in
        the order the form shows them."""
        return [
            (q.description, q.section and q.section.description)
            for q in self.checklist.questions.filter(parent__isnull=True)
            .select_related("section")
            .order_by("order", "id")
        ]

    def assert_refused(self, response, text):
        before = self.layout()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(text, str(response.data))
        self.assertEqual(self.layout(), before)

    def test_moves_within_into_between_and_out_of_sections(self):
        response = self.reorder(
            self.budget,
            (self.lead, self.budget),
            (self.total, self.budget),
            self.intro,
            self.team,
            self.consent,
            self.group,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        expected = [
            ("Budget", None),
            ("Lead", "Budget"),
            ("Total", "Budget"),
            ("Intro", None),
            ("Team", None),
            ("Consent", None),
            ("Partners", None),
        ]
        self.assertEqual(self.layout(), expected)
        # The response is the form as it now is, the group's question included.
        self.assertEqual(
            [q["description"] for q in response.data if not q["parent"]],
            [description for description, _ in expected],
        )
        self.assertIn("Partner", [q["description"] for q in response.data])
        self.partner.refresh_from_db()
        self.assertEqual((self.partner.parent, self.partner.order), (self.group, 1))

    def test_moving_a_section_takes_its_questions_along(self):
        response = self.reorder(
            self.team,
            (self.lead, self.team),
            self.intro,
            self.consent,
            self.budget,
            self.total,
            self.group,
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.layout()[:2], [("Team", None), ("Lead", "Team")])

    def current(self):
        return [
            (self.intro, None),
            (self.consent, None),
            (self.team, None),
            (self.lead, self.team),
            (self.budget, None),
            (self.total, None),
            (self.group, None),
        ]

    def test_a_list_that_misses_a_question_is_refused(self):
        response = self.reorder(*self.current()[:-1])
        self.assert_refused(response, '"Partners"')

    def test_a_list_that_repeats_a_question_is_refused(self):
        response = self.reorder(*self.current(), self.total)
        self.assert_refused(response, '"Total" is listed more than once')

    def test_a_list_naming_a_question_of_another_form_is_refused(self):
        other = factories.QuestionFactory()
        response = self.reorder(*self.current(), other)
        self.assert_refused(response, other.uuid.hex)

    def test_a_list_naming_a_repeating_groups_question_is_refused(self):
        response = self.reorder(*self.current(), self.partner)
        self.assert_refused(response, self.partner.uuid.hex)

    def test_a_question_goes_only_into_a_section_of_the_form(self):
        other_section = factories.QuestionFactory(
            question_type=QuestionTypes.SECTION, operator=""
        )
        for section in (self.consent, other_section):
            placements = self.current()
            placements[5] = (self.total, section)
            response = self.reorder(*placements)
            self.assert_refused(response, "can only be placed in a section")

    def test_a_section_goes_into_no_section(self):
        placements = self.current()
        placements[4] = (self.budget, self.team)
        self.assert_refused(
            self.reorder(*placements), "cannot be placed inside another section"
        )

    def test_a_question_the_section_depends_on_stays_out_of_it(self):
        self.depends(self.budget, on=self.consent)
        placements = self.current()
        placements[1] = (self.consent, self.budget)
        self.assert_refused(
            self.reorder(*placements),
            'Section "Budget" depends on the answer to question "Consent"',
        )

    def depends(self, question, on):
        factories.QuestionDependencyFactory(
            question=question,
            depends_on_question=on,
            operator="not_empty",
            required_answer_value=[],
        )

    def test_a_loop_made_by_two_moves_together_is_refused(self):
        # Neither move alone loops: Consent in Budget waits on Total, Total in
        # Team waits on Consent.
        self.depends(self.budget, on=self.total)
        self.depends(self.team, on=self.consent)
        placements = self.current()
        placements[1] = (self.consent, self.budget)
        placements[5] = (self.total, self.team)
        self.assert_refused(self.reorder(*placements), "depends on the answer to")

    def test_a_locked_form_is_not_reordered(self):
        def refuse(checklist):
            raise exceptions.ValidationError("The form is locked.")

        with mock.patch.object(utils, "CHECKLIST_EDIT_GUARDS", [refuse]):
            self.assert_refused(
                self.reorder(*reversed(self.current())), "The form is locked."
            )

    def test_only_staff_and_the_forms_editors_reorder(self):
        self.client.force_authenticate(structure_factories.UserFactory())
        response = self.reorder(*self.current())
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_saved_order_is_what_the_form_shows(self):
        self.reorder(*reversed(self.current()))
        shown = [q.description for q in self.checklist.get_questions()]
        self.assertEqual(
            shown, ["Partners", "Total", "Budget", "Lead", "Team", "Consent", "Intro"]
        )
        self.assertEqual(
            models.Question.objects.get(pk=self.lead.pk).section, self.team
        )


@mock.patch.object(
    tasks.recompute_checklist_completions,
    "delay",
    side_effect=tasks.recompute_checklist_completions,
)
class ReorderCompletionTest(test.APITestCase):
    """A question's section decides whether it is shown, so moving it in or
    out of a section recomputes the form's completions."""

    def setUp(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        self.checklist = factories.ChecklistFactory()
        self.gate = factories.QuestionFactory(
            checklist=self.checklist,
            order=1,
            question_type=QuestionTypes.BOOLEAN,
        )
        self.extra = factories.QuestionFactory(
            checklist=self.checklist,
            order=2,
            question_type=QuestionTypes.SECTION,
        )
        factories.QuestionDependencyFactory(
            question=self.extra,
            depends_on_question=self.gate,
            operator="equals",
            required_answer_value=True,
        )
        self.details = factories.QuestionFactory(
            checklist=self.checklist, order=3, required=True
        )
        self.completion = models.ChecklistCompletion.objects.create(
            checklist=self.checklist, scope=ProjectFixture().project
        )
        models.Answer.objects.create(
            completion=self.completion,
            question=self.gate,
            user=structure_factories.UserFactory(),
            answer_data=False,
        )

    def is_completed(self):
        self.completion.refresh_from_db()
        return self.completion.is_completed

    def move_details(self, section):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.ChecklistFactory.get_admin_url(self.checklist) + "reorder/",
                {
                    "questions": [
                        {"uuid": self.gate.uuid.hex, "section": None},
                        {"uuid": self.extra.uuid.hex, "section": None},
                        {
                            "uuid": self.details.uuid.hex,
                            "section": section and section.uuid.hex,
                        },
                    ]
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def test_moving_a_question_in_and_out_of_a_hidden_section(self, delay):
        self.assertFalse(self.is_completed())

        # The section is hidden, so its unanswered question no longer counts.
        self.move_details(self.extra)
        self.assertTrue(self.is_completed())

        self.move_details(None)
        self.assertFalse(self.is_completed())

    def test_reordering_without_moves_recomputes_nothing(self, delay):
        self.client.post(
            factories.ChecklistFactory.get_admin_url(self.checklist) + "reorder/",
            {
                "questions": [
                    {"uuid": self.details.uuid.hex, "section": None},
                    {"uuid": self.gate.uuid.hex, "section": None},
                    {"uuid": self.extra.uuid.hex, "section": None},
                ]
            },
            format="json",
        )
        delay.assert_not_called()
