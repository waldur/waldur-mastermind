"""Work of a completed step reopened after the proposal moved on: the
contribution goes back to its contributor while the step stays completed and
the proposal where it is."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any
from unittest import mock

from django.core import mail
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist import enums as checklist_enums
from waldur_core.checklist import models as checklist_models
from waldur_core.checklist.tasks import cleanup_unclaimed_answer_files
from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.models import Notification
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.media import models as media_models
from waldur_mastermind.proposal import (
    activity,
    models,
    my_tasks,
    provider_calls,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ChangeRequestResolutions,
    ContributionOutcomes,
    ProposalStates,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_held_steps import HeldStepMixin
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)

Statuses = StepContributionStatuses
COMPLETED = WorkflowStepInstanceStatuses.COMPLETED
MESSAGE = "Table 2 is wrong."


# What the mixin is mixed into, for the type checker.
if TYPE_CHECKING:
    ApiTestCase = test.APITestCase
else:
    ApiTestCase = object


class ReopenMixin(ApiTestCase):
    proposal: Any
    manager: Any

    def reopen(self, user, contribution, **extra):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                factories.ProposalFactory.get_url(
                    self.proposal, action="reopen_contribution"
                ),
                {
                    "contribution_uuid": contribution.uuid.hex,
                    "message": MESSAGE,
                    **extra,
                },
                format="json",
            )

    def assertReopened(self, user, contribution, **extra):
        response = self.reopen(user, contribution, **extra)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        contribution.refresh_from_db()
        return models.ProposalChangeRequest.objects.get(uuid=response.data["uuid"])

    def assertRefused(self, contribution):
        response = self.reopen(self.manager, contribution)
        self.assertEqual(
            response.status_code, status.HTTP_400_BAD_REQUEST, response.data
        )
        contribution.refresh_from_db()
        self.assertEqual(contribution.status, Statuses.SUBMITTED)
        self.assertFalse(models.StepContributionVersion.objects.exists())

    def events(self, event_type):
        return Event.objects.filter(event_type=event_type)


class ReopenReportTest(ReopenMixin, HeldStepMixin, test.APITestCase):
    """At the consolidated report, both individual reports being in."""

    def setUp(self):
        super().setUp()
        self.checklist = checklist_factories.ChecklistFactory(
            checklist_type=checklist_enums.ChecklistTypes.WORKFLOW_STEP
        )
        self.question = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type=checklist_enums.QuestionTypes.TEXT_INPUT,
        )
        self.individual.checklist = self.checklist
        self.individual.duration_in_days = 10
        self.individual.save()
        self.reach_individual_step()
        self.answer(self.lead, "Strong")
        self.answer(self.second, "Weak")
        self.report(self.lead)
        self.report(self.second)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "consolidated-report")
        self.slot = self.instance(self.individual).contributions.get(
            contributor=self.second
        )

    def answer(self, user, text):
        self.client.force_authenticate(user)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="submit-step-checklist-answers"
            )
            + f"?step_uuid={self.individual.uuid.hex}",
            [{"question_uuid": str(self.question.uuid), "answer_data": text}],
            format="json",
        )
        return response

    def inputs(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="step_inputs"),
            {"step_uuid": self.consolidated.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        (individual,) = response.data
        return {
            row["uuid"].replace("-", ""): row for row in individual["contributions"]
        }

    def input_of_slot(self, user):
        return self.inputs(user)[self.slot.uuid.hex]

    def assertStandsAtConsolidated(self):
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.assertEqual(self.proposal.workflow_step, "consolidated-report")
        self.assertEqual(self.instance(self.individual).status, COMPLETED)

    def test_the_report_is_revised_while_the_proposal_stays_where_it_is(self):
        due_at = timezone.now() + timedelta(days=3)
        self.assertReopened(self.manager, self.slot, due_at=due_at.isoformat())
        self.assertEqual(self.slot.status, Statuses.PENDING)
        self.assertEqual(self.slot.due_at, due_at)
        self.assertStandsAtConsolidated()
        self.assertEqual(
            self.instance(self.individual).outcome, WorkflowStepOutcomes.DONE
        )
        completion = self.slot.get_checklist_completion(self.checklist)
        self.assertEqual(completion.answers.get().answer_data, "Weak")

        self.assertEqual(
            self.answer(self.second, "Fair").status_code, status.HTTP_200_OK
        )
        # The colleague's report is not open with it.
        self.assertEqual(
            self.submit_contribution(self.lead, self.individual).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        response = self.report(self.second)
        self.assertFalse(response.data["step_completed"])
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.status, Statuses.SUBMITTED)
        self.assertStandsAtConsolidated()
        self.assertEqual(self.slots(), {self.lead: Statuses.PENDING})
        # Submitted again, it is closed again.
        self.assertNotEqual(
            self.answer(self.second, "Good").status_code, status.HTTP_200_OK
        )

    def test_the_author_is_told_what_to_change_and_by_when(self):
        Notification.objects.update_or_create(
            key="proposal.workflow_step_event", defaults={"enabled": True}
        )
        mail.outbox = []
        with mock.patch.object(
            tasks.notify_change_request,
            "delay",
            side_effect=tasks.notify_change_request,
        ):
            self.assertReopened(self.manager, self.slot)
        self.assertEqual([m.to for m in mail.outbox], [[self.second.email]])
        self.assertIn(MESSAGE, mail.outbox[0].body)
        self.assertIn("submit it again by", mail.outbox[0].body)

    def test_it_is_due_after_the_steps_duration_by_default(self):
        change_request = self.assertReopened(self.manager, self.slot)
        self.assertAlmostEqual(
            self.slot.due_at,
            timezone.now() + timedelta(days=10),
            delta=timedelta(minutes=5),
        )
        self.assertEqual(change_request.due_at, self.slot.due_at)

    def test_a_past_date_is_refused(self):
        response = self.reopen(
            self.manager,
            self.slot,
            due_at=(timezone.now() - timedelta(days=1)).isoformat(),
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_consolidated_reports_author_sees_it_being_revised(self):
        self.assertReopened(self.manager, self.slot)
        self.answer(self.second, "Half a draft")

        row = self.input_of_slot(self.lead)
        self.assertTrue(row["reopening"]["is_being_revised"])
        self.assertEqual(row["reopening"]["message"], MESSAGE)
        self.assertIsNone(row["reopening"]["reopened_by_name"])
        self.assertEqual(row["answers"], [])

        self.answer(self.second, "Fair")
        self.report(self.second)
        row = self.input_of_slot(self.lead)
        self.assertFalse(row["reopening"]["is_being_revised"])
        self.assertIsNotNone(row["reopening"]["resubmitted_at"])
        self.assertEqual([a["answer_data"] for a in row["answers"]], ["Fair"])

    def test_the_contributions_show_who_reopened_which_and_when(self):
        self.assertReopened(self.manager, self.slot)
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="contributions"),
            {"step_uuid": self.individual.uuid.hex},
        )
        reopening = {row["contributor_uuid"]: row["reopening"] for row in response.data}
        self.assertIsNone(reopening[self.lead.uuid.hex])
        shown = reopening[self.second.uuid.hex]
        self.assertEqual(shown["reopened_by_name"], self.manager.full_name)
        self.assertIsNotNone(shown["reopened_at"])
        self.assertTrue(shown["is_being_revised"])
        self.assertIsNone(shown["resubmitted_at"])

    def test_it_is_a_task_of_its_author_until_resubmitted(self):
        def own_tasks(user):
            return [
                task
                for task in my_tasks.tasks_of(user)
                if task.instance == self.instance(self.individual)
            ]

        self.assertEqual(own_tasks(self.second), [])
        self.assertReopened(self.manager, self.slot)
        (task,) = own_tasks(self.second)
        self.assertEqual(task.needed, my_tasks.Needs.CONTRIBUTE)
        self.assertEqual(task.due_at, self.slot.due_at)
        self.assertEqual(own_tasks(self.lead), [])
        self.assertEqual(own_tasks(self.manager), [])
        self.report(self.second)
        self.assertEqual(own_tasks(self.second), [])

    def test_the_submitted_version_is_kept_as_it_was(self):
        submitted_at = self.slot.submitted_at
        change_request = self.assertReopened(self.manager, self.slot)
        self.answer(self.second, "Fair")
        self.report(self.second)

        version = change_request.submitted_version
        self.assertEqual(version.contribution, self.slot)
        self.assertEqual(version.submitted_by, self.second)
        self.assertEqual(version.submitted_at, submitted_at)
        (answer,) = version.answers
        self.assertEqual(answer["question_uuid"], self.question.uuid.hex)
        self.assertEqual(answer["user_uuid"], self.second.uuid.hex)
        self.assertEqual(answer["answer_data"], "Weak")

    def test_a_file_of_the_submitted_version_outlives_its_replacement(self):
        question = checklist_factories.QuestionFactory(
            checklist=self.checklist,
            question_type=checklist_enums.QuestionTypes.FILE,
        )
        completion = self.slot.get_checklist_completion(self.checklist)
        entry = checklist_models.UploadedAnswerFile.store(
            completion, question, self.second, "report.pdf", b"%PDF", "application/pdf"
        )
        answer = checklist_factories.AnswerFactory(
            completion=completion,
            question=question,
            user=self.second,
            answer_data={
                "name": "report.pdf",
                "stored_file_id": entry["stored_file_id"],
            },
        )
        self.assertReopened(self.manager, self.slot)
        answer.delete()

        with mock.patch.object(
            checklist_models, "UPLOADED_ANSWER_FILE_RETENTION", timedelta(days=-1)
        ):
            cleanup_unclaimed_answer_files()

        self.assertTrue(
            media_models.File.objects.filter(uuid=entry["stored_file_id"]).exists()
        )

    def test_a_revision_not_handed_in_leaves_the_submitted_version_standing(self):
        change_request = self.assertReopened(self.manager, self.slot)
        self.answer(self.second, "Half a draft")

        self.proposal.refresh_from_db()
        self.proposal.state = ProposalStates.REJECTED
        self.proposal.save()

        self.slot.refresh_from_db()
        self.assertEqual(self.slot.status, Statuses.SUBMITTED)
        self.assertIsNotNone(self.slot.submitted_at)
        completion = self.slot.get_checklist_completion(self.checklist)
        self.assertEqual(completion.answers.get().answer_data, "Weak")
        change_request.refresh_from_db()
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.CANCELLED)

    def test_the_same_holds_on_withdrawal(self):
        change_request = self.assertReopened(self.manager, self.slot)
        workflow_service.utils.withdraw_proposal(self.proposal, self.manager)
        self.slot.refresh_from_db()
        self.assertEqual(self.slot.status, Statuses.SUBMITTED)
        change_request.refresh_from_db()
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.WITHDRAWN)

    def test_only_the_call_team_reopens(self):
        for user in (self.lead, self.second):
            response = self.reopen(user, self.slot)
            self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_it_may_be_reopened_again(self):
        self.assertReopened(self.manager, self.slot)
        self.answer(self.second, "Fair")
        self.report(self.second)
        second = self.assertReopened(self.manager, self.slot)
        self.assertEqual(second.submitted_version.answers[0]["answer_data"], "Fair")
        self.assertEqual(self.slot.versions.count(), 2)


class ReopenTechnicalAssessmentTest(ReopenMixin, PerOfferingAssessmentBase):
    """At the allocation decision, both offerings assessed."""

    def setUp(self):
        super().setUp()
        self.manager = self.call_manager
        self.slot_a = self.assess(self.manager_a, self.requested_a)
        self.slot_b = self.assess(self.manager_b, self.requested_b)
        self.proposal.refresh_from_db()
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.status, COMPLETED)
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.FEASIBLE)
        self.decision = self.proposal.current_step

    def assess(self, user, requested, outcome=ContributionOutcomes.ACCEPTED):
        slot = self._slot(requested)
        self._answer(user, slot)
        response = self._submit(user, slot, outcome)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        slot.refresh_from_db()
        return slot

    def test_a_changed_outcome_is_recorded_and_logged(self):
        self.assertReopened(self.manager, self.slot_a)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.FEASIBLE)

        self.assess(self.manager_a, self.requested_a, ContributionOutcomes.REJECTED)

        self.instance.refresh_from_db()
        self.proposal.refresh_from_db()
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.INFEASIBLE)
        self.assertEqual(self.instance.status, COMPLETED)
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.assertEqual(self.proposal.current_step, self.decision)
        event = self.events(EventType.PROPOSAL_STEP_REVISED).get()
        self.assertEqual(event.context["previous_outcome"], "feasible")
        self.assertEqual(event.context["outcome"], "infeasible")

    def test_an_unchanged_outcome_is_not_logged(self):
        self.assertReopened(self.manager, self.slot_a)
        self.assess(self.manager_a, self.requested_a)
        self.assertFalse(self.events(EventType.PROPOSAL_STEP_REVISED).exists())

    def test_the_outcome_waits_for_every_revision(self):
        self.assertReopened(self.manager, self.slot_a)
        self.assertReopened(self.manager, self.slot_b)
        self.assess(self.manager_a, self.requested_a, ContributionOutcomes.REJECTED)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.FEASIBLE)
        self.assess(self.manager_b, self.requested_b)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.INFEASIBLE)

    def test_the_offerings_team_is_shown_its_open_slot(self):
        self.assertEqual(provider_calls.open_team_slots(self.requested_a), [])
        self.assertReopened(self.manager, self.slot_a)
        (slot,) = provider_calls.open_team_slots(self.requested_a)
        self.assertEqual(slot["uuid"], self.slot_a.uuid)
        self.assertEqual(provider_calls.open_team_slots(self.requested_b), [])

    def test_the_conclusions_submitted_are_kept(self):
        change_request = self.assertReopened(self.manager, self.slot_a)
        self.assertEqual(self.slot_a.outcome, "")
        self.assertEqual(
            change_request.submitted_version.outcome, ContributionOutcomes.ACCEPTED
        )

    def test_the_applicant_is_never_told(self):
        self.assertReopened(self.manager, self.slot_a)
        self.assess(self.manager_a, self.requested_a, ContributionOutcomes.REJECTED)
        for event_type in (
            EventType.PROPOSAL_CONTRIBUTION_REOPENED,
            EventType.PROPOSAL_STEP_REVISED,
        ):
            self.assertTrue(self.events(event_type).exists())
            self.assertNotIn(event_type, activity.APPLICANT_EVENT_TYPES)
        self.client.force_authenticate(self.proposal.created_by)
        response = self.client.get(self._url("change_requests"))
        self.assertEqual(response.data, [])
        response = self.client.get(self._url("contributions"))
        for row in response.data:
            self.assertIsNone(row["reopening"])

    def test_the_decision_is_made_on_what_was_submitted(self):
        change_request = self.assertReopened(self.manager, self.slot_a)
        self._answer(self.manager_a, self.slot_a, "Half a draft")
        workflow_service.complete_step(
            self.proposal,
            self.decision,
            WorkflowStepOutcomes.APPROVED,
            "",
            self.manager,
        )
        self.slot_a.refresh_from_db()
        self.assertEqual(self.slot_a.status, Statuses.SUBMITTED)
        self.assertEqual(self.slot_a.outcome, ContributionOutcomes.ACCEPTED)
        completion = self.slot_a.get_checklist_completion(self.checklist)
        self.assertEqual(completion.answers.get().answer_data, "Fits")
        change_request.refresh_from_db()
        self.assertEqual(change_request.resolution, ChangeRequestResolutions.CANCELLED)

    def test_refused_once_the_decision_is_made(self):
        self.decision.status = COMPLETED
        self.decision.save()
        self.assertRefused(self.slot_a)

    def test_refused_while_the_decision_is_held(self):
        self.proposal.decision_held = True
        self.proposal.save()
        self.assertRefused(self.slot_a)
