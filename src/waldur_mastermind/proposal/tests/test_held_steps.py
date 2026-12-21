"""A step held at its deadline, and completed once its contributions are in.

Two rapporteurs write an individual report each. The step waits for both:
past its deadline it stays where it is, marked overdue, and the last report
completes it and opens the lead's consolidated report.
"""

from datetime import timedelta

from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone
from rest_framework import status, test

from waldur_mastermind.proposal import (
    models,
    round_schedule,
    round_steps,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    DeadlineRules,
    OnDeadline,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_lead_only_contributions import (
    LeadOnlyStepMixin,
)

Statuses = StepContributionStatuses


class HeldStepMixin(LeadOnlyStepMixin):
    hold = True
    completes = True

    def setUp(self):
        super().setUp()
        self.individual.min_contributions = 2
        self.individual.max_contributions = 2
        self.individual.completes_on_contributions = self.completes
        self.individual.on_deadline = OnDeadline.HOLD if self.hold else OnDeadline.LAPSE
        self.individual.save()

    def report(self, user):
        response = self.submit_contribution(user, self.individual)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response

    def pass_deadline(self):
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance(self.individual).pk
        ).update(deadline=timezone.now() - timedelta(hours=1))
        return tasks.mark_expired_workflow_steps()

    def status_of(self, call_step):
        return self.instance(call_step).status


class HoldAtDeadlineTest(HeldStepMixin, test.APITestCase):
    def test_an_overdue_report_holds_the_proposal_at_the_step(self):
        self.reach_individual_step()
        self.report(self.lead)

        self.pass_deadline()

        self.proposal.refresh_from_db()
        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.ACTIVE)
        self.assertEqual(self.proposal.workflow_step, "individual-report")
        self.assertEqual(
            self.status_of(self.consolidated), WorkflowStepInstanceStatuses.PENDING
        )
        self.assertTrue(workflow_service.is_overdue(individual))
        self.assertIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )
        # The missing report can still be written.
        self.assertEqual(
            self.slots(self.individual),
            {self.lead: Statuses.SUBMITTED, self.second: Statuses.PENDING},
        )

    def test_the_sweep_leaves_a_held_step_alone_afterwards(self):
        self.reach_individual_step()
        self.assertEqual(self.pass_deadline(), 1)
        self.assertEqual(self.pass_deadline(), 0)
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.ACTIVE
        )

    def test_a_late_report_completes_the_step_and_opens_the_lead_report(self):
        self.reach_individual_step()
        self.report(self.lead)
        self.pass_deadline()

        response = self.report(self.second)

        self.assertTrue(response.data["step_completed"])
        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.COMPLETED)
        self.assertEqual(individual.outcome, WorkflowStepOutcomes.DONE)
        self.assertFalse(workflow_service.is_overdue(individual))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "consolidated-report")
        self.assertEqual(self.slots(), {self.lead: Statuses.PENDING})

    def test_the_overdue_flag_is_shown_on_the_step(self):
        self.reach_individual_step()
        self.pass_deadline()
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="workflow_states")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        overdue = {item["call_step_uuid"]: item["is_overdue"] for item in response.data}
        self.assertTrue(overdue[self.individual.uuid.hex])
        self.assertFalse(overdue[self.consolidated.uuid.hex])

    def test_a_later_date_makes_the_step_overdue_again_once_it_passes(self):
        self.reach_individual_step()
        self.pass_deadline()
        individual = self.instance(self.individual)

        round_steps._rearm(
            individual,
            round_schedule.Deadline(
                timezone.now() + timedelta(days=3), DeadlineRules.MANUAL
            ),
        )

        individual.refresh_from_db()
        self.assertNotIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )
        self.assertFalse(workflow_service.is_overdue(individual))
        self.assertEqual(self.pass_deadline(), 1)

    def test_a_reopened_step_is_overdue_again_at_its_new_deadline(self):
        self.reach_individual_step()
        self.report(self.lead)
        self.pass_deadline()
        self.report(self.second)
        individual = self.instance(self.individual)
        self.proposal.refresh_from_db()

        workflow_service._reactivate(self.proposal, individual)

        individual.refresh_from_db()
        self.assertNotIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )

    def test_the_hold_cannot_be_dropped_while_a_proposal_stands_on_it(self):
        self.reach_individual_step()
        self.pass_deadline()
        self.client.force_authenticate(self.manager)

        for payload in (
            {"on_deadline": OnDeadline.LAPSE},
            {"completes_on_contributions": False},
        ):
            response = self.client.patch(
                factories.CallWorkflowStepFactory.get_url(self.call, self.individual),
                payload,
            )
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
            self.assertIn(next(iter(payload)), response.data)


class CompleteOnContributionsTest(HeldStepMixin, test.APITestCase):
    def test_the_last_report_completes_the_step(self):
        self.reach_individual_step()
        first = self.report(self.lead)
        self.assertFalse(first.data["step_completed"])
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.ACTIVE
        )

        second = self.report(self.second)

        self.assertTrue(second.data["step_completed"])
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.COMPLETED
        )
        self.assertEqual(
            self.status_of(self.consolidated), WorkflowStepInstanceStatuses.ACTIVE
        )
        self.assertEqual(self.slots(), {self.lead: Statuses.PENDING})


class DefaultsUnchangedTest(HeldStepMixin, test.APITestCase):
    hold = False
    completes = False

    def test_an_overdue_step_lapses_and_the_next_starts(self):
        self.reach_individual_step()
        self.report(self.lead)

        self.pass_deadline()

        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.EXPIRED)
        self.assertFalse(workflow_service.is_overdue(individual))
        self.assertEqual(
            self.status_of(self.consolidated), WorkflowStepInstanceStatuses.ACTIVE
        )

    def test_the_reports_in_leave_the_step_to_its_completer(self):
        self.reach_individual_step()
        self.report(self.lead)
        response = self.report(self.second)

        self.assertFalse(response.data["step_completed"])
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.ACTIVE
        )


class HeldStepValidationTest(HeldStepMixin, test.APITestCase):
    def assertRefused(self, field, **values):
        for name, value in values.items():
            setattr(self.individual, name, value)
        with self.assertRaises(DjangoValidationError) as caught:
            self.individual.clean()
        self.assertIn(field, caught.exception.message_dict)

    def test_the_shipped_settings_are_valid(self):
        self.individual.clean()

    def test_completing_on_contributions_needs_a_minimum(self):
        self.assertRefused("completes_on_contributions", min_contributions=None)

    def test_completing_on_contributions_needs_one_outcome(self):
        self.individual.kind = StepKinds.ASSESSMENT
        self.assertRefused("completes_on_contributions", outcome_set="feasibility")

    def test_the_kind_outcome_set_stands_in_until_saved(self):
        # The serializer validates a step before its kind's default outcome
        # set is filled in.
        self.individual.outcome_set = ""
        self.individual.clean()

    def test_only_an_assessment_holds(self):
        step = (
            models.CallWorkflowStep.objects.filter(call=self.call)
            .exclude(kind=StepKinds.ASSESSMENT)
            .first()
        )
        step.on_deadline = OnDeadline.HOLD
        with self.assertRaises(DjangoValidationError) as caught:
            step.clean()
        self.assertIn("on_deadline", caught.exception.message_dict)
