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
        assert step is not None
        step.on_deadline = OnDeadline.HOLD
        with self.assertRaises(DjangoValidationError) as caught:
            step.clean()
        self.assertIn("on_deadline", caught.exception.message_dict)


class ExtendedStepMixin(HeldStepMixin):
    """The individual report step due in two days; the call's manager gives
    one report more time than that (#1711)."""

    def setUp(self):
        super().setUp()
        self.reach_individual_step()
        self.deadline = timezone.now() + timedelta(days=2)
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance(self.individual).pk
        ).update(deadline=self.deadline)

    def slot(self, user):
        return self.instance(self.individual).contributions.get(contributor=user)

    def extend(self, user, due_at):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="extend_contribution"
            ),
            {"contribution_uuid": self.slot(user).uuid.hex, "due_at": due_at},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def due_in(self, user, left):
        models.StepContribution.objects.filter(pk=self.slot(user).pk).update(
            due_at=timezone.now() + left
        )


class ExtendedHeldStepTest(ExtendedStepMixin, test.APITestCase):
    """On a step that holds the proposal when overdue, the step is overdue
    only once the later date has passed too, and none of its reports lapses
    meanwhile."""

    def test_the_step_is_not_overdue_while_a_report_has_more_time(self):
        self.extend(self.second, self.deadline + timedelta(days=5))

        self.assertEqual(self.pass_deadline(), 0)

        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.ACTIVE)
        self.assertFalse(workflow_service.is_overdue(individual))
        self.assertNotIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )
        # Held, not lapsed: the lead's report, due with the step, stays open.
        self.assertEqual(
            self.slots(self.individual),
            {self.lead: Statuses.PENDING, self.second: Statuses.PENDING},
        )

    def test_once_its_date_passes_the_step_is_held_overdue(self):
        self.extend(self.second, self.deadline + timedelta(days=5))
        self.pass_deadline()
        self.due_in(self.second, -timedelta(minutes=1))

        self.assertEqual(tasks.mark_expired_workflow_steps(), 1)

        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.ACTIVE)
        self.assertTrue(workflow_service.is_overdue(individual))
        self.assertIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )
        self.assertEqual(
            self.slots(self.individual),
            {self.lead: Statuses.PENDING, self.second: Statuses.PENDING},
        )

    def test_more_time_on_a_step_held_overdue_lifts_it_till_then(self):
        self.pass_deadline()
        self.assertTrue(workflow_service.is_overdue(self.instance(self.individual)))

        self.extend(self.second, timezone.now() + timedelta(days=3))

        individual = self.instance(self.individual)
        self.assertFalse(workflow_service.is_overdue(individual))
        self.assertNotIn(
            workflow_service.OVERDUE_LEDGER_KEY, individual.sent_notifications
        )
        self.assertEqual(tasks.mark_expired_workflow_steps(), 0)
        # Overdue, and told of it, again once that date passes.
        self.due_in(self.second, -timedelta(minutes=1))
        self.assertEqual(tasks.mark_expired_workflow_steps(), 1)
        self.assertTrue(workflow_service.is_overdue(self.instance(self.individual)))

    def test_both_reports_in_complete_the_step_as_ever(self):
        self.extend(self.second, self.deadline + timedelta(days=5))
        self.report(self.lead)
        self.pass_deadline()

        response = self.report(self.second)

        self.assertTrue(response.data["step_completed"])
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.COMPLETED
        )


class ExtendedLapsingStepTest(ExtendedStepMixin, test.APITestCase):
    """On a step that lapses at its deadline and completes on its reports,
    the reports due with the step lapse while it waits for the one given
    more time; their lapse may leave the work all in."""

    hold = False

    def test_the_reports_due_with_the_step_lapse_while_it_waits(self):
        self.extend(self.second, self.deadline + timedelta(days=5))

        # Nothing expires: the step waits.
        self.assertEqual(self.pass_deadline(), 0)

        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.ACTIVE
        )
        self.assertEqual(
            self.slots(self.individual),
            {self.lead: Statuses.EXPIRED, self.second: Statuses.PENDING},
        )

    def test_once_its_date_passes_the_step_lapses(self):
        self.extend(self.second, self.deadline + timedelta(days=5))
        self.pass_deadline()
        self.due_in(self.second, -timedelta(minutes=1))

        self.assertEqual(tasks.mark_expired_workflow_steps(), 1)

        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.EXPIRED
        )

    def test_short_of_its_minimum_it_waits_out_the_later_date(self):
        # Two reports are needed: the lead's lapses, the second's is in.
        self.extend(self.second, self.deadline + timedelta(days=5))
        self.report(self.second)

        self.pass_deadline()

        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.ACTIVE
        )
        self.assertEqual(
            self.slots(self.individual),
            {self.lead: Statuses.EXPIRED, self.second: Statuses.SUBMITTED},
        )
        self.due_in(self.second, -timedelta(minutes=1))
        self.assertEqual(tasks.mark_expired_workflow_steps(), 1)
        self.assertEqual(
            self.status_of(self.individual), WorkflowStepInstanceStatuses.EXPIRED
        )

    def test_the_lapse_leaving_the_work_in_completes_the_step(self):
        self.individual.min_contributions = 1
        self.individual.save()
        self.extend(self.second, self.deadline + timedelta(days=5))
        self.report(self.second)

        # The lead's report lapses at the step's deadline: the second's is
        # in, and enough.
        self.pass_deadline()

        individual = self.instance(self.individual)
        self.assertEqual(individual.status, WorkflowStepInstanceStatuses.COMPLETED)
        self.assertEqual(individual.outcome, WorkflowStepOutcomes.DONE)
        self.assertEqual(individual.completed_by, self.second)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "consolidated-report")
