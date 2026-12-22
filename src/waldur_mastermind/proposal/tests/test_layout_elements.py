"""Titles, instructions and sections in the forms of a call."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_mastermind.proposal import dry_run, panel_exports, views
from waldur_mastermind.proposal.tests import factories, fixtures
from waldur_mastermind.proposal.tests.fixtures import ensure_checklist_completion

QuestionTypes = checklist_enums.QuestionTypes


def make_form(checklist):
    """A title, a section and a required question in the section."""

    def question(order, question_type, description, **kwargs):
        return checklist_factories.QuestionFactory(
            checklist=checklist,
            order=order,
            question_type=question_type,
            description=description,
            operator="",
            **kwargs,
        )

    title = question(0, QuestionTypes.TITLE, "Proposal details")
    instructions = question(1, QuestionTypes.INSTRUCTIONS, "Answer every question.")
    section = question(2, QuestionTypes.SECTION, "Team")
    lead = question(3, QuestionTypes.TEXT_INPUT, "Lead", required=True, section=section)
    return title, instructions, section, lead


class ApplicantFormLayoutTest(test.APITestCase):
    def setUp(self):
        ProposalRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        ProposalRole.MANAGER.add_permission(PermissionEnum.UPDATE_PROPOSAL)
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.title, self.instructions, self.section, self.lead = make_form(
            self.checklist
        )
        self.fixture = fixtures.ProposalFixture()
        self.fixture.call.compliance_checklist = self.checklist
        self.fixture.call.save()
        self.proposal = self.fixture.proposal
        ensure_checklist_completion(self.proposal, self.checklist)
        if not self.proposal.has_user(
            self.fixture.proposal_creator, ProposalRole.MANAGER
        ):
            self.proposal.add_user(
                self.fixture.proposal_creator,
                ProposalRole.MANAGER,
                created_by=self.fixture.proposal_creator,
            )
        self.client.force_authenticate(self.fixture.proposal_creator)

    def url(self, action):
        return factories.ProposalFactory.get_url(self.proposal) + f"{action}/"

    def submit(self, question, answer_data):
        return self.client.post(
            self.url("submit_answers"),
            [{"question_uuid": question.uuid.hex, "answer_data": answer_data}],
            format="json",
        )

    def test_form_lists_the_elements_with_the_section_of_each_question(self):
        response = self.client.get(self.url("checklist"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        questions = [
            (q["question_type"], q["description"], q["section"] and str(q["section"]))
            for q in response.data["questions"]
        ]
        self.assertEqual(
            questions,
            [
                (QuestionTypes.TITLE, "Proposal details", None),
                (QuestionTypes.INSTRUCTIONS, "Answer every question.", None),
                (QuestionTypes.SECTION, "Team", None),
                (QuestionTypes.TEXT_INPUT, "Lead", self.section.uuid.hex),
            ],
        )

    def test_only_the_question_in_the_section_blocks_submission(self):
        self.assertEqual(self.proposal.unanswered_compliance_questions(), 1)
        can_submit, _ = self.proposal.can_submit()
        self.assertFalse(can_submit)

        response = self.submit(self.lead, "Ada")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["completion"]["is_completed"])
        self.assertEqual(response.data["completion"]["completion_percentage"], 100)
        self.proposal.refresh_from_db()
        can_submit, error = self.proposal.can_submit()
        self.assertTrue(can_submit, error)

    def test_answer_to_a_title_is_refused(self):
        response = self.submit(self.title, "text")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_question_counts_leave_out_layout_elements(self):
        self.client.force_authenticate(self.fixture.staff)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.fixture.call)
            + "compliance_overview/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["checklist"]["total_questions"], 1)

        response = self.client.get(
            checklist_factories.ChecklistFactory.get_admin_url(self.checklist)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["questions_count"], 1)

    def test_available_checklists_cost_no_query_per_checklist(self):
        self.client.force_authenticate(self.fixture.staff)
        url = factories.CallFactory.get_protected_list_url(
            action="available_compliance_checklists"
        )

        def available():
            with CaptureQueriesContext(connection) as captured:
                response = self.client.get(
                    url, {"customer_uuid": self.fixture.customer.uuid.hex}
                )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            return [row["questions_count"] for row in response.data], len(captured)

        counts, queries = available()
        self.assertEqual(counts, [1])
        make_form(
            checklist_factories.ChecklistFactory(
                checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
            )
        )
        self.assertEqual(available(), ([1, 1], queries))


class LayoutInStepFormsTest(test.APITestCase):
    def setUp(self):
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.title, self.instructions, self.section, self.lead = make_form(
            self.checklist
        )

    def test_export_has_no_column_for_display_only_elements(self):
        fixture = fixtures.ProposalFixture()
        step = fixture.call.workflow_steps.filter(is_enabled=True).first()
        step.checklist = self.checklist
        step.save()
        columns = panel_exports.question_columns(fixture.call, call_step=step)
        self.assertEqual([c.question for c in columns], [self.lead])

    def test_unanswered_form_of_only_layout_elements_is_complete(self):
        context = {
            "completion": checklist_models.ChecklistCompletion(checklist=self.checklist)
        }

        def blank(questions):
            return views.ProposalViewSet._blank_step_checklist(
                self.checklist, questions, context
            )["completion"]

        completion = blank([self.title, self.instructions])
        self.assertTrue(completion["is_completed"])
        self.assertEqual(completion["completion_percentage"], 100)

        completion = blank([self.title, self.instructions, self.lead])
        self.assertFalse(completion["is_completed"])
        self.assertEqual(completion["completion_percentage"], 0)

    def test_dry_run_gives_display_only_elements_no_answer(self):
        for element in (self.title, self.instructions, self.section):
            self.assertIsNone(dry_run.example_answer(element))
