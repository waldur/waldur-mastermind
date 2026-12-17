"""Answers to a question hidden from the applicant stay with the call team:
every way the applicant team reads an evaluator's answers leaves them out,
and their files do not open for it."""

import base64
import io
from pathlib import Path

import pypdf
from django.core.cache import cache
from django.urls import reverse
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import serializers, tasks
from waldur_mastermind.proposal.tests.test_proposal_pdf import _flat
from waldur_mastermind.proposal.tests.test_step_inputs import StepInputsTestMixin

NOTE = "Confidential: the call team should check the budget."
PDF = (
    Path(__file__).resolve().parents[3]
    / "waldur_core/checklist/tests/minimal_word_file.pdf"
).read_bytes()


class HiddenFromApplicantTest(StepInputsTestMixin, test.APITestCase):
    def setUp(self):
        # The PDF endpoint is throttled per user.
        cache.clear()
        super().setUp()
        self.notes = {
            form.pk: checklist_factories.QuestionFactory(
                checklist=form,
                order=9,
                description="Note to the call team",
                question_type=checklist_enums.QuestionTypes.TEXT_INPUT,
                **self.hiding(form),
            )
            for form in (self.questions_form, self.report_form)
        }

    def hiding(self, form):
        """The settings that keep a new question of ``form`` from the
        applicant."""
        return {"hidden_from_applicant": True}

    def unhide(self, question):
        question.hidden_from_applicant = False
        question.save()

    def contribute(self, user, call_step, question, text):
        # Every evaluator also leaves a note for the call team.
        contribution = self.instance(call_step).contributions.get(contributor=user)
        response = self.answer(
            user, call_step, self.notes[call_step.checklist_id], NOTE, contribution
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return super().contribute(user, call_step, question, text)

    def answers(self, contribution_data):
        return [a["answer_data"] for a in contribution_data["answers"]]

    def test_step_inputs_leave_the_note_out_for_the_applicant_team(self):
        self.reach_response_step()
        for user in (self.applicant, self.team_member):
            response = self.inputs(user, self.response_step)
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            [question] = response.data[1]["contributions"]
            self.assertEqual(self.answers(question), ["How do you scale?"])
            self.assertNotIn(NOTE, str(response.data))
        response = self.inputs(self.manager, self.response_step)
        [question] = response.data[1]["contributions"]
        self.assertCountEqual(self.answers(question), ["How do you scale?", NOTE])

    def test_evaluators_reading_the_inputs_keep_the_note(self):
        self.reach_response_step()
        self.respond()
        response = self.inputs(self.rapporteur_2, self.individual_step)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIn(NOTE, str(response.data))

    def test_a_released_report_leaves_the_note_out_for_the_applicant_team(self):
        self.reach_consolidated_step()
        response = self.release(self.manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [report] = self.released(self.applicant)
        [contribution] = report["contributions"]
        self.assertEqual(
            self.answers(contribution),
            ["Consolidated: fund it, with a smaller allocation."],
        )
        self.assertNotIn(NOTE, str(report))
        [report] = self.released(self.manager)
        self.assertIn(NOTE, str(report))

    def test_the_results_mail_leaves_the_note_out(self):
        self.reach_consolidated_step()
        response = self.release(self.manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        [report] = tasks.applicant_report_texts(self.proposal)
        self.assertIn(
            "Consolidated: fund it, with a smaller allocation.", report["text"]
        )
        self.assertNotIn(NOTE, report["text"])

    def test_a_step_shown_to_applicants_leaves_the_note_out(self):
        self.call.reviews_visible_to_submitters = True
        self.call.save()
        self.questions_step.applicant_visible = True
        self.questions_step.save()
        self.reach_response_step()
        query = {"step_uuid": self.questions_step.uuid.hex}
        self.client.force_authenticate(self.applicant)
        response = self.client.get(self.url("step-checklist-responses"), query)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [contribution] = response.data
        self.assertEqual(self.answers(contribution), ["How do you scale?"])
        self.client.force_authenticate(self.manager)
        response = self.client.get(self.url("step-checklist-responses"), query)
        self.assertIn(NOTE, str(response.data))

    def test_the_form_of_a_contribution_leaves_the_question_out(self):
        self.reach_response_step()
        contribution = self.instance(self.questions_step).contributions.get(
            contributor=self.rapporteur_1
        )
        query = {
            "step_uuid": self.questions_step.uuid.hex,
            "contribution_uuid": contribution.uuid.hex,
        }
        self.client.force_authenticate(self.applicant)
        response = self.client.get(self.url("step-checklist"), query)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        descriptions = [q["description"] for q in response.data["questions"]]
        self.assertEqual(descriptions, ["Questions to the applicant"])
        self.assertNotIn(NOTE, str(response.data))
        self.client.force_authenticate(self.manager)
        response = self.client.get(self.url("step-checklist"), query)
        self.assertIn(NOTE, str(response.data))

    def test_the_proposal_pdf_leaves_the_note_out(self):
        self.reach_consolidated_step()
        self.release(self.manager)
        for user, shown in ((self.applicant, False), (self.manager, True)):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                response = self.client.get(self.url("pdf"))
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                reader = pypdf.PdfReader(io.BytesIO(response.content))
                text = _flat("\n".join(page.extract_text() for page in reader.pages))
                self.assertIn(_flat("Consolidated: fund it"), text)
                self.assertEqual(_flat(NOTE) in text, shown)

    def test_the_applicant_team_cannot_open_a_hidden_answers_file(self):
        self.reach_response_step()
        contribution = self.instance(self.questions_step).contributions.get(
            contributor=self.rapporteur_1
        )
        file_question = checklist_factories.QuestionFactory(
            checklist=self.questions_form,
            order=10,
            question_type=checklist_enums.QuestionTypes.FILE,
            allowed_file_types=[".pdf"],
            **self.hiding(self.questions_form),
        )
        answer = checklist_models.Answer.objects.create(
            user=self.rapporteur_1,
            question=file_question,
            completion=contribution.get_checklist_completion(self.questions_form),
            answer_data={
                "name": "budget.pdf",
                "content": base64.b64encode(PDF).decode(),
            },
        )
        url = reverse("media", kwargs={"uuid": answer.answer_data["stored_file_id"]})
        for user, expected in (
            (self.applicant, status.HTTP_404_NOT_FOUND),
            (self.team_member, status.HTTP_404_NOT_FOUND),
            (self.manager, status.HTTP_200_OK),
            (self.rapporteur_1, status.HTTP_200_OK),
        ):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                response = self.client.get(url)
                self.assertEqual(response.status_code, expected)
        # Staff on the applicant team are kept from it as from its answers.
        staff = structure_factories.UserFactory(is_staff=True)
        self.proposal.add_user(staff, ProposalRole.MEMBER)
        self.client.force_authenticate(staff)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        # The answer's own question decides, whatever form its step has now.
        self.questions_step.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.questions_step.save()
        self.client.force_authenticate(self.applicant)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_404_NOT_FOUND)
        # The same file unhidden opens for the applicant team, who read the
        # contribution as an input of their step.
        self.unhide(file_question)
        self.assertEqual(self.client.get(url).status_code, status.HTTP_200_OK)

    def test_progress_leaves_the_hidden_questions_out(self):
        self.reach_response_step()
        # Required, and left blank by the evaluator.
        checklist_factories.QuestionFactory(
            checklist=self.questions_form,
            order=10,
            description="Budget concern",
            required=True,
            **self.hiding(self.questions_form),
        )
        contribution = self.instance(self.questions_step).contributions.get(
            contributor=self.rapporteur_1
        )
        query = {
            "step_uuid": self.questions_step.uuid.hex,
            "contribution_uuid": contribution.uuid.hex,
        }
        for user, unanswered in ((self.applicant, 0), (self.manager, 1)):
            with self.subTest(user=user.username):
                self.client.force_authenticate(user)
                response = self.client.get(self.url("step-checklist"), query)
                self.assertEqual(response.status_code, status.HTTP_200_OK)
                completion = response.data["completion"]
                self.assertEqual(
                    len(completion["unanswered_required_questions"]), unanswered
                )
                if not unanswered:
                    # Worked out for the applicant team; stored for the rest.
                    self.assertTrue(completion["is_completed"])
                self.assertEqual(
                    completion["completion_percentage"] == 100, not unanswered
                )
                self.assertEqual(
                    "Budget concern" in str(response.data), bool(unanswered)
                )
                response = self.inputs(user, self.response_step)
                [contribution_data] = response.data[1]["contributions"]
                self.assertEqual(
                    contribution_data["unanswered_required_count"], unanswered
                )
                self.assertEqual(
                    contribution_data["checklist_completed"], not unanswered
                )

    def test_without_a_reader_the_answers_are_kept_back(self):
        self.reach_response_step()
        contribution = self.instance(self.questions_step).contributions.get(
            contributor=self.rapporteur_1
        )

        data = serializers.StepContributionWithAnswersSerializer(contribution).data

        self.assertEqual(self.answers(data), ["How do you scale?"])


class HiddenSectionTest(HiddenFromApplicantTest):
    """The same, for questions in a section hidden from the applicant."""

    def hiding(self, form):
        section = form.questions.filter(
            question_type=checklist_enums.QuestionTypes.SECTION
        ).first() or checklist_factories.QuestionFactory(
            checklist=form,
            order=8,
            description="For the call team",
            question_type=checklist_enums.QuestionTypes.SECTION,
            hidden_from_applicant=True,
        )
        return {"section": section}

    def unhide(self, question):
        question.section = None
        question.save()
