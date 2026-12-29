"""A compliance answer saved before its question's limits were set or changed
is held to them at submission, as a PDF is to its page limit."""

from unittest import mock

from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_mastermind.proposal.enums import ChangeRequestParts
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.fixtures import ensure_checklist_completion
from waldur_mastermind.proposal.tests.test_pdf_page_limits import SubmitMixin


@mock.patch(
    "waldur_mastermind.proposal.views.tasks.notify_user_about_proposal_state_update.delay"
)
class ComplianceAnswerLimitsTest(SubmitMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.PROPOSAL_COMPLIANCE
        )
        self.abstract = self.question("Abstract", "text_area", min_length=10, order=1)
        self.call.compliance_checklist = self.checklist
        self.call.save()
        self.completion = ensure_checklist_completion(self.proposal, self.checklist)

    def question(self, description, question_type, **kwargs):
        return checklist_factories.QuestionFactory(
            checklist=self.checklist,
            description=description,
            question_type=question_type,
            operator="",
            **kwargs,
        )

    def answer(self, question, answer_data):
        checklist_models.Answer.objects.create(
            completion=self.completion,
            question=question,
            user=self.proposal.created_by,
            answer_data=answer_data,
        )

    def test_an_optional_answer_outside_its_limits_refuses_submission(self, _notify):
        self.answer(self.abstract, "Short")
        response = self.submit()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        message = "“Abstract”: Write at least 10 characters; the answer has 5."
        self.assertEqual(response.data, {"compliance_checklist": [message]})
        self.assert_draft()
        # The form reports the same before the applicant tries.
        self.assertEqual(self.proposal.can_submit(), (False, message))
        self.assertEqual(
            self.proposal.can_submit_changes({ChangeRequestParts.COMPLIANCE}),
            (False, message),
        )

    def test_a_decimal_in_a_row_refuses_submission(self, _notify):
        group = self.question("Partitions", "repeating_group", order=2)
        nodes = self.question("Nodes", "number", parent=group, integer_only=True)
        self.answer(group, [{nodes.uuid.hex: 2}, {nodes.uuid.hex: 2.5}])
        response = self.submit()
        self.assertEqual(
            response.data,
            {
                "compliance_checklist": [
                    "“Partitions”, row 2, “Nodes”: Enter a whole number."
                ]
            },
        )

    def test_answers_within_the_limits_submit(self, _notify):
        self.answer(self.abstract, "Long enough to be read")
        self.assertEqual(self.submit().status_code, status.HTTP_200_OK)

    def test_a_hidden_answer_is_not_checked(self, _notify):
        shown = self.question("Is there an abstract?", "boolean", order=0)
        checklist_factories.QuestionDependencyFactory(
            question=self.abstract,
            depends_on_question=shown,
            operator="equals",
            required_answer_value=True,
        )
        self.answer(shown, False)
        self.answer(self.abstract, "Short")
        self.assertEqual(self.submit().status_code, status.HTTP_200_OK)

    def test_a_question_is_required_only_while_its_condition_holds(self, _notify):
        ethics = self.question("Ethical issues?", "boolean", order=2)
        details = self.question(
            "Which ones?",
            "text_input",
            order=3,
            required_when_question=ethics,
            required_when_operator="equals",
            required_when_value=True,
        )
        self.answer(ethics, True)
        response = self.submit()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [q["uuid"] for q in response.data["unanswered_questions"]],
            [details.uuid.hex],
        )
        checklist_models.Answer.objects.filter(question=ethics).update(
            answer_data=False
        )
        self.assertEqual(self.submit().status_code, status.HTTP_200_OK)

    def test_every_required_confirmation_is_ticked_to_submit(self, _notify):
        read, agreed = (
            self.question(text, "confirmation", required=True, order=order)
            for order, text in enumerate(("I have read the terms", "I agree"), start=2)
        )
        self.answer(read, True)
        self.answer(agreed, False)
        response = self.submit()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            [q["uuid"] for q in response.data["unanswered_questions"]],
            [agreed.uuid.hex],
        )
        self.assert_draft()
        self.assertFalse(self.proposal.can_submit()[0])
        checklist_models.Answer.objects.filter(question=agreed).update(answer_data=True)
        self.assertEqual(self.submit().status_code, status.HTTP_200_OK)

    def test_the_last_tick_or_untick_of_the_team_counts(self, _notify):
        self.abstract.delete()
        agreed = self.question("I agree", "confirmation", required=True, order=2)
        url = factories.ProposalFactory.get_url(self.proposal, "submit_answers")
        author, teammate = self.proposal.created_by, self.fixture.staff
        for role_permission in (
            PermissionEnum.UPDATE_PROPOSAL,
            PermissionEnum.MANAGE_PROPOSAL,
        ):
            ProposalRole.MANAGER.add_permission(role_permission)
        for user, answer_data, completed in (
            (author, True, True),
            (teammate, False, False),
            (author, True, True),
            # Clearing an answer clears it for the team, the author's too.
            (teammate, None, False),
            (author, True, True),
            (author, False, False),
            (author, True, True),
        ):
            with self.subTest(user=user.username, answer_data=answer_data):
                self.client.force_authenticate(user)
                response = self.client.post(
                    url,
                    [{"question_uuid": agreed.uuid.hex, "answer_data": answer_data}],
                    format="json",
                )
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(response.data["completion"]["is_completed"], completed)
        self.assertEqual(self.submit().status_code, status.HTTP_200_OK)
