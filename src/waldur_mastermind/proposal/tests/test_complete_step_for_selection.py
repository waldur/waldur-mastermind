"""An assessment completed for a selection of a round's proposals, the
steps they go on to opened with a deadline of their own.

The call runs the Extreme Scale path in short: the administrative check,
the scientific review the call's managers complete, the applicant's response
to it and the allocation decision. The managers open the response for the
proposals whose reviews are in, leave the rest at the review, and open those
later with another deadline.
"""

import datetime
import uuid
from unittest import mock

from django.core import mail
from django.test import override_settings
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.core.models import Notification
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    bulk_decisions,
    models,
    notification_rules,
    proposal_roles,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    BulkStepDecisionResults,
    DeadlineRules,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    OnDeadline,
    OutcomeSets,
    ProposalRoleEligibility,
    ProposalStates,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories, fixtures

DECIDED = BulkStepDecisionResults.DECIDED
REFUSED = BulkStepDecisionResults.REFUSED
ACTIVE = WorkflowStepInstanceStatuses.ACTIVE
PENDING = WorkflowStepInstanceStatuses.PENDING
COMPLETED = WorkflowStepInstanceStatuses.COMPLETED
STEP_EVENT_TASK = "waldur_mastermind.proposal.tasks.notify_workflow_step_event.delay"


class SelectionTestBase(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.round = self.fixture.round
        self.manager = self.fixture.call_manager
        models.CallWorkflowStep.objects.filter(
            call=self.call,
            key__in=["technical_assessment", "expert_review", "panel_review"],
        ).update(is_enabled=False)
        self.review = self.add_step(
            "scientific_review",
            StepKinds.ASSESSMENT,
            "Scientific review",
            1,
            outcome_set=OutcomeSets.REVIEWED,
            completer=ResponsibleRoles.CALL_MANAGER,
            duration_in_days=28,
        )
        self.response_step = self.add_step(
            "response_to_reviews",
            StepKinds.APPLICANT_ACTION,
            "Response to reviews",
            2,
            outcome_set=OutcomeSets.SUBMITTED,
            completer=ResponsibleRoles.APPLICANT,
            duration_in_days=7,
        )
        self.response_step.input_steps.set([self.review])
        self.allocation = self.call.workflow_steps.get(key="allocation_decision")
        self.proposals = [self.at_review(f"Proposal {i}") for i in range(4)]

    def add_step(self, key, kind, name, order, **values):
        models.CallWorkflowStep.make_room(self.call.pk, order)
        step = models.CallWorkflowStep(
            call=self.call, key=key, kind=kind, name=name, order=order, **values
        )
        step.full_clean()
        step.save()
        if not step.notification_rules.exists():
            notification_rules.seed_default_rules(step)
        return step

    def at_review(self, name, call_round=None):
        """A proposal of the round standing on the scientific review."""
        proposal = factories.ProposalFactory(
            name=name,
            round=call_round or self.round,
            state=ProposalStates.SUBMITTED,
            project=None,
        )
        proposal.add_user(proposal.created_by, ProposalRole.MANAGER)
        workflow_service.create_step_instances(proposal)
        workflow_service.activate_first_step(proposal)
        check = proposal.current_step
        workflow_service.complete_step(
            proposal=proposal,
            current_instance=check,
            outcome=WorkflowStepOutcomes.ELIGIBLE,
            outcome_reason="",
            completed_by=self.manager,
        )
        proposal.refresh_from_db()
        self.assertEqual(proposal.workflow_step, "scientific_review")
        return proposal

    def url(self, call_round=None):
        return factories.RoundFactory.get_url(
            self.call, call_round or self.round, "complete_workflow_step_for_selection"
        )

    def open_response(self, proposals, user=None, **extra):
        self.client.force_authenticate(user or self.manager)
        with (
            mock.patch(STEP_EVENT_TASK) as step_event,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                self.url(),
                {
                    "step": "scientific_review",
                    "proposal_uuids": [
                        p if isinstance(p, str) else p.uuid.hex for p in proposals
                    ],
                    **extra,
                },
                format="json",
            )
        self.step_event = step_event
        return response

    def instance(self, proposal, call_step):
        return proposal.workflow_step_instances.get(call_step=call_step)

    def by_uuid(self, response):
        return {r["proposal_uuid"]: r for r in response.data["results"]}

    def assert_at_review(self, *proposals):
        for proposal in proposals:
            self.assertEqual(self.instance(proposal, self.review).status, ACTIVE)
            response = self.instance(proposal, self.response_step)
            self.assertEqual(response.status, PENDING)
            self.assertIsNone(response.deadline)

    def assert_responding(self, proposal, due_at):
        proposal.refresh_from_db()
        self.assertEqual(self.instance(proposal, self.review).status, COMPLETED)
        response = self.instance(proposal, self.response_step)
        self.assertEqual(response.status, ACTIVE)
        self.assertEqual(response.deadline, due_at)
        # Set by hand: the round's schedule leaves it as it is.
        self.assertEqual(response.deadline_rule, DeadlineRules.MANUAL)
        self.assertEqual(proposal.current_step, response)


class OpenForSelectionTest(SelectionTestBase):
    def test_the_selection_responds_and_the_rest_stays_at_review(self):
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=10)
        selected, left = self.proposals[:2], self.proposals[2:]

        response = self.open_response(selected, due_at=due_at.isoformat())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["step_name"], "Scientific review")
        self.assertEqual(response.data["outcome"], WorkflowStepOutcomes.REVIEWED)
        self.assertEqual(response.data["decided_count"], 2)
        self.assertEqual(response.data["refused_count"], 0)
        self.assertEqual(
            [r["proposal_uuid"] for r in response.data["results"]],
            [p.uuid.hex for p in selected],
        )
        for entry in response.data["results"]:
            self.assertEqual(entry["status"], DECIDED)
            self.assertEqual(entry["detail"], "Completed. Response to reviews started.")
            self.assertEqual(entry["current_step_name"], "Response to reviews")
        for proposal in selected:
            self.assert_responding(proposal, due_at)
            review = self.instance(proposal, self.review)
            self.assertEqual(review.outcome, WorkflowStepOutcomes.REVIEWED)
            self.assertEqual(review.completed_by, self.manager)
        self.assert_at_review(*left)

    @freeze_time("2027-01-04 09:00:00")
    def test_the_deadline_is_seven_calendar_days_by_default(self):
        response = self.open_response(self.proposals[:1])

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        due_at = timezone.now() + datetime.timedelta(days=7)
        self.assert_responding(self.proposals[0], due_at)
        self.assertEqual(response.data["due_at"], due_at)

    def test_it_overrides_the_rounds_date_for_the_selection_alone(self):
        round_date = timezone.now().replace(microsecond=0) + datetime.timedelta(days=20)
        models.RoundStep.objects.create(
            round=self.round, call_step=self.response_step, due_at=round_date
        )
        chosen = timezone.now().replace(microsecond=0) + datetime.timedelta(days=5)

        self.open_response(self.proposals[:1], due_at=chosen.isoformat())
        # One by one, the step takes the round's date as before.
        one_by_one = self.proposals[1]
        workflow_service.complete_step(
            proposal=one_by_one,
            current_instance=self.instance(one_by_one, self.review),
            outcome=WorkflowStepOutcomes.REVIEWED,
            outcome_reason="",
            completed_by=self.manager,
        )

        self.assert_responding(self.proposals[0], chosen)
        own = self.instance(one_by_one, self.response_step)
        self.assertEqual(own.status, ACTIVE)
        self.assertEqual(own.deadline_rule, DeadlineRules.FIXED)
        self.assertNotEqual(own.deadline, chosen)

    def test_a_later_selection_takes_another_deadline(self):
        first = timezone.now().replace(microsecond=0) + datetime.timedelta(days=7)
        later = timezone.now().replace(microsecond=0) + datetime.timedelta(days=21)

        response = self.open_response(self.proposals[:2], due_at=first.isoformat())
        self.assertEqual(response.data["decided_count"], 2)
        self.assert_at_review(*self.proposals[2:])

        response = self.open_response(self.proposals[2:], due_at=later.isoformat())
        self.assertEqual(response.data["decided_count"], 2, response.data)

        for proposal in self.proposals[:2]:
            self.assert_responding(proposal, first)
        for proposal in self.proposals[2:]:
            self.assert_responding(proposal, later)

    def test_proposals_not_at_the_review_are_refused_and_left_alone(self):
        already = self.proposals[0]
        self.open_response([already])
        at_check = factories.ProposalFactory(
            round=self.round, state=ProposalStates.SUBMITTED, project=None
        )
        workflow_service.create_step_instances(at_check)
        workflow_service.activate_first_step(at_check)
        other_round = factories.RoundFactory(call=self.call)
        elsewhere = self.at_review("Other round", call_round=other_round)
        unknown = uuid.uuid4().hex
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=9)

        response = self.open_response(
            [already, at_check, elsewhere, unknown, self.proposals[1]],
            due_at=due_at.isoformat(),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["decided_count"], 1)
        self.assertEqual(response.data["refused_count"], 4)
        results = self.by_uuid(response)
        not_at_step = str(bulk_decisions.NOT_AT_STEP)
        not_found = str(bulk_decisions.NOT_FOUND)
        self.assertEqual(results[already.uuid.hex]["status"], REFUSED)
        self.assertEqual(results[already.uuid.hex]["detail"], not_at_step)
        # The call's manager oversees them: where they stand is told.
        self.assertEqual(
            results[already.uuid.hex]["current_step_name"], "Response to reviews"
        )
        self.assertEqual(results[at_check.uuid.hex]["detail"], not_at_step)
        self.assertEqual(
            results[at_check.uuid.hex]["current_step_name"], "Administrative check"
        )
        self.assertEqual(results[elsewhere.uuid.hex]["detail"], not_found)
        self.assertEqual(results[unknown]["detail"], not_found)
        self.assertEqual(results[self.proposals[1].uuid.hex]["status"], DECIDED)
        # Left as they were: the first keeps its first deadline.
        self.assertNotEqual(self.instance(already, self.response_step).deadline, due_at)
        at_check.refresh_from_db()
        self.assertEqual(at_check.workflow_step, "administrative_check")
        self.assertIsNone(self.instance(at_check, self.response_step).deadline)
        self.assert_at_review(elsewhere)

    def test_a_next_step_conditional_on_the_outcome_takes_the_deadline(self):
        # The response runs only after a review completed as reviewed: its
        # condition cannot hold before the review is completed.
        self.response_step.run_condition = {
            "step": "scientific_review",
            "outcomes": [WorkflowStepOutcomes.REVIEWED],
        }
        self.response_step.full_clean()
        self.response_step.save(update_fields=["run_condition"])
        proposal = self.at_review("Conditional")
        self.assertEqual(
            self.instance(proposal, self.response_step).run_condition,
            self.response_step.run_condition,
        )
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=6)

        response = self.open_response([proposal], due_at=due_at.isoformat())

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        entry = response.data["results"][0]
        self.assertEqual(entry["status"], DECIDED)
        self.assertEqual(entry["detail"], "Completed. Response to reviews started.")
        self.assert_responding(proposal, due_at)
        # The step after it has not started, and has no deadline.
        self.assertIsNone(self.instance(proposal, self.allocation).deadline)

    def test_a_gate_refuses_only_its_proposal(self):
        gated = self.proposals[1]
        real = workflow_service._enforce_step_gates

        def gate(proposal, *args, **kwargs):
            if proposal.pk == gated.pk:
                raise ValueError("Cannot complete: 3 reviews are required.")
            return real(proposal, *args, **kwargs)

        with mock.patch.object(workflow_service, "_enforce_step_gates", gate):
            response = self.open_response(self.proposals[:3])

        results = self.by_uuid(response)
        self.assertEqual(results[gated.uuid.hex]["status"], REFUSED)
        self.assertEqual(
            results[gated.uuid.hex]["detail"],
            "Cannot complete: 3 reviews are required.",
        )
        self.assert_at_review(gated)
        self.assertEqual(response.data["decided_count"], 2)

    def test_proposals_are_completed_in_the_order_of_their_ids(self):
        real = workflow_service.complete_step
        order = []

        def complete_step(proposal, **kwargs):
            order.append(proposal.pk)
            return real(proposal=proposal, **kwargs)

        named = list(reversed(self.proposals))
        with mock.patch.object(workflow_service, "complete_step", complete_step):
            response = self.open_response(named)

        self.assertEqual(response.data["decided_count"], 4, response.data)
        self.assertEqual(order, sorted(p.pk for p in self.proposals))
        # Reported in the order named.
        self.assertEqual(
            [r["proposal_uuid"] for r in response.data["results"]],
            [p.uuid.hex for p in named],
        )

    def test_a_step_the_completion_does_not_start_keeps_no_deadline(self):
        # A negative outcome rejects the proposal: nothing starts.
        self.review.outcome_set = OutcomeSets.ELIGIBILITY
        self.review.save(update_fields=["outcome_set"])

        response = self.open_response(self.proposals[:1], outcome="ineligible")

        self.assertEqual(response.data["results"][0]["status"], DECIDED)
        proposal = self.proposals[0]
        proposal.refresh_from_db()
        self.assertEqual(proposal.state, ProposalStates.REJECTED)
        response_instance = self.instance(proposal, self.response_step)
        self.assertEqual(response_instance.status, PENDING)
        self.assertIsNone(response_instance.deadline)


class ValidationTest(SelectionTestBase):
    def post(self, **data):
        self.client.force_authenticate(self.manager)
        return self.client.post(
            self.url(),
            {"proposal_uuids": [self.proposals[0].uuid.hex], **data},
            format="json",
        )

    def test_the_step_is_named_by_uuid_too(self):
        response = self.post(step_uuid=self.review.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["decided_count"], 1)

    def test_a_step_named_twice_must_be_the_same(self):
        # The uuid names the review, the key another step: neither is taken.
        response = self.post(step="allocation_decision", step_uuid=self.review.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["step"], ["step and step_uuid name different steps."]
        )
        self.assert_at_review(self.proposals[0])

        response = self.post(step="scientific_review", step_uuid=self.review.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["decided_count"], 1)

    def test_only_an_assessment_is_completed_for_a_selection(self):
        for key in ("administrative_check", "response_to_reviews"):
            response = self.post(step=key)
            self.assertEqual(
                response.status_code, status.HTTP_400_BAD_REQUEST, response.data
            )
            self.assertIn("step", response.data)

    def test_a_step_run_once_per_round_is_refused(self):
        self.review.round_scoped = True
        self.review.save(update_fields=["round_scoped"])
        response = self.post(step="scientific_review")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_at_review(self.proposals[0])

    def test_the_outcome_must_be_the_steps(self):
        response = self.post(step="scientific_review", outcome="approved")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("outcome", response.data)

    def test_the_outcome_is_named_when_the_step_has_several(self):
        self.review.outcome_set = OutcomeSets.ELIGIBILITY
        self.review.save(update_fields=["outcome_set"])
        response = self.post(step="scientific_review")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("outcome", response.data)

    def test_at_most_200_proposals_are_named(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.url(),
            {
                "step": "scientific_review",
                "proposal_uuids": [uuid.uuid4().hex for _ in range(201)],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("proposal_uuids", response.data)

        response = self.post(step="scientific_review")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_the_deadline_is_in_the_future(self):
        past = timezone.now() - datetime.timedelta(hours=1)
        response = self.post(step="scientific_review", due_at=past.isoformat())
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("due_at", response.data)
        self.assert_at_review(self.proposals[0])


class PermissionTest(SelectionTestBase):
    def post(self, user):
        self.client.force_authenticate(user)
        return self.client.post(
            self.url(),
            {
                "step": "scientific_review",
                "proposal_uuids": [self.proposals[0].uuid.hex],
            },
            format="json",
        )

    def test_the_calls_managers_and_staff_open_it(self):
        for user in (self.manager, self.fixture.staff):
            proposal = self.at_review("Another")
            self.client.force_authenticate(user)
            response = self.client.post(
                self.url(),
                {"step": "scientific_review", "proposal_uuids": [proposal.uuid.hex]},
                format="json",
            )
            self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
            self.assertEqual(response.data["decided_count"], 1, response.data)

    def test_a_call_organiser_opens_it(self):
        response = self.post(self.fixture.call_organizer_user)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["decided_count"], 1, response.data)

    def test_applicants_and_evaluators_may_not(self):
        applicant = self.proposals[0].created_by
        reviewer = self.fixture.reviewer_1
        bystander = structure_factories.UserFactory()
        for user in (applicant, reviewer, bystander):
            response = self.post(user)
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                (user, response.data),
            )
        self.assert_at_review(self.proposals[0])

    def test_a_manager_applying_with_a_proposal_is_refused_on_it(self):
        own = self.proposals[0]
        own.add_user(self.manager, ProposalRole.MEMBER)
        response = self.open_response([own, self.proposals[1]])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        results = self.by_uuid(response)
        self.assertEqual(results[own.uuid.hex]["status"], REFUSED)
        self.assertEqual(results[self.proposals[1].uuid.hex]["status"], DECIDED)
        self.assert_at_review(own)


class NotificationsAndAdvanceTest(SelectionTestBase):
    def complete_one_by_one(self, proposal):
        self.client.force_authenticate(self.manager)
        with (
            mock.patch(STEP_EVENT_TASK) as step_event,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                factories.ProposalFactory.get_url(
                    proposal, action="complete_workflow_step"
                ),
                {
                    "step_uuid": self.instance(proposal, self.review).uuid.hex,
                    "outcome": WorkflowStepOutcomes.REVIEWED,
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return step_event

    def started_events(self, step_event):
        return sorted(
            (call.args[1], call.args[0]) for call in step_event.call_args_list
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_the_applicant_is_told_as_when_the_step_starts_one_by_one(self):
        self.assertTrue(
            self.response_step.notification_rules.filter(
                trigger=NotificationRuleTriggers.STEP_STARTED,
                recipient=NotificationRuleRecipients.APPLICANT,
                is_enabled=True,
            ).exists()
        )
        alone, selected = self.proposals[0], self.proposals[1]
        one_by_one = self.complete_one_by_one(alone)
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=12)
        response = self.open_response([selected], due_at=due_at.isoformat())
        self.assertEqual(response.data["decided_count"], 1, response.data)

        alone_response = self.instance(alone, self.response_step)
        selected_response = self.instance(selected, self.response_step)
        # The same events, on each proposal's own steps.
        self.assertEqual(
            [trigger for trigger, _ in self.started_events(one_by_one)],
            [trigger for trigger, _ in self.started_events(self.step_event)],
        )
        self.assertIn(
            (NotificationRuleTriggers.STEP_STARTED, selected_response.uuid.hex),
            self.started_events(self.step_event),
        )
        self.assertIn(
            (NotificationRuleTriggers.STEP_STARTED, alone_response.uuid.hex),
            self.started_events(one_by_one),
        )
        self.assertEqual(
            alone_response.sent_notifications, selected_response.sent_notifications
        )

        # The mail tells the applicant of the deadline chosen for the selection.
        Notification.objects.update_or_create(
            key="proposal.workflow_step_event", defaults={"enabled": True}
        )
        mail.outbox = []
        tasks.notify_workflow_step_event(
            selected_response.uuid.hex, NotificationRuleTriggers.STEP_STARTED
        )
        tasks.notify_workflow_step_event(
            alone_response.uuid.hex, NotificationRuleTriggers.STEP_STARTED
        )
        self.assertEqual(len(mail.outbox), 2)
        selected_mail, alone_mail = mail.outbox
        self.assertEqual(selected_mail.to, [selected.created_by.email])
        self.assertEqual(alone_mail.to, [alone.created_by.email])
        self.assertIn("Response to reviews has started", selected_mail.subject)
        self.assertIn("It is due on", selected_mail.body)
        self.assertIn(str(due_at.year), selected_mail.body)

    def test_a_response_moves_the_proposal_on_as_before(self):
        proposal = self.proposals[0]
        self.open_response([proposal])
        response_instance = self.instance(proposal, self.response_step)

        self.client.force_authenticate(proposal.created_by)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                proposal, action="complete_workflow_step"
            ),
            {
                "step_uuid": response_instance.uuid.hex,
                "outcome": WorkflowStepOutcomes.SUBMITTED,
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        proposal.refresh_from_db()
        self.assertEqual(proposal.workflow_step, "allocation_decision")

    def test_a_lapse_moves_the_proposal_on_as_before(self):
        proposal = self.proposals[0]
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=3)
        self.open_response([proposal], due_at=due_at.isoformat())

        with freeze_time(due_at + datetime.timedelta(minutes=1)):
            tasks.mark_expired_workflow_steps()

        response_instance = self.instance(proposal, self.response_step)
        self.assertEqual(response_instance.status, COMPLETED)
        self.assertEqual(response_instance.outcome, WorkflowStepOutcomes.NO_RESPONSE)
        proposal.refresh_from_db()
        self.assertEqual(proposal.workflow_step, "allocation_decision")
        # The others, at the review, have not lapsed.
        self.assert_at_review(*self.proposals[1:])

    def test_the_reminder_runs_against_the_chosen_deadline(self):
        proposal = self.proposals[0]
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=3)
        self.open_response([proposal], due_at=due_at.isoformat())
        response_instance = self.instance(proposal, self.response_step)
        days = sorted(
            rule.days_before
            for rule in response_instance.call_step.notification_rules.filter(
                trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
                is_enabled=True,
            )
        )
        self.assertTrue(days)
        reminded_on = due_at - datetime.timedelta(days=days[0])

        with freeze_time(reminded_on), mock.patch.object(tasks, "_send_step_event"):
            tasks.send_workflow_step_deadline_reminders()

        response_instance.refresh_from_db()
        self.assertIn(
            notification_rules.ledger_key(
                NotificationRuleTriggers.DEADLINE_APPROACHING, days[0]
            ),
            response_instance.sent_notifications,
        )


class ContributionsTest(SelectionTestBase):
    def test_the_contributions_of_the_step_started_are_due_with_it(self):
        # An assessment after the review written by the proposal's
        # rapporteurs: their contributions open with the step.
        models.CallWorkflowStep.objects.filter(pk=self.response_step.pk).update(
            is_enabled=False
        )
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.ANY_USER,
            max_holders=2,
        )
        report = self.add_step(
            "individual_reports",
            StepKinds.ASSESSMENT,
            "Individual reports",
            3,
            outcome_set=OutcomeSets.DONE,
            completer=ResponsibleRoles.CALL_MANAGER,
            contributor_source=f"proposal_role:{role.pk}",
            duration_in_days=14,
        )
        proposal = self.at_review("Fresh")
        rapporteur = structure_factories.UserFactory()
        proposal_roles.assign(proposal, role, rapporteur, assigned_by=self.manager)
        due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=4)

        response = self.open_response([proposal], due_at=due_at.isoformat())

        self.assertEqual(response.data["decided_count"], 1, response.data)
        instance = self.instance(proposal, report)
        self.assertEqual(instance.status, ACTIVE)
        self.assertEqual(instance.deadline, due_at)
        contribution = instance.contributions.get()
        self.assertEqual(contribution.contributor, rapporteur)
        self.assertEqual(contribution.due_at, due_at)


class HeldStepTest(SelectionTestBase):
    """The step a selection opens holds when overdue and completes on its
    contributions (#1710): it holds past the selection's deadline, and the
    step it completes into counts its own deadline."""

    def setUp(self):
        super().setUp()
        models.CallWorkflowStep.objects.filter(pk=self.response_step.pk).update(
            is_enabled=False
        )
        self.role = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.ANY_USER,
            max_holders=2,
        )
        self.report = self.add_step(
            "individual_reports",
            StepKinds.ASSESSMENT,
            "Individual reports",
            3,
            outcome_set=OutcomeSets.DONE,
            completer=ResponsibleRoles.CALL_MANAGER,
            contributor_source=f"proposal_role:{self.role.pk}",
            duration_in_days=14,
            min_contributions=1,
            completes_on_contributions=True,
            on_deadline=OnDeadline.HOLD,
        )
        self.allocation.duration_in_days = 10
        self.allocation.save(update_fields=["duration_in_days"])
        self.proposal = self.at_review("Held")
        self.rapporteur = structure_factories.UserFactory()
        proposal_roles.assign(
            self.proposal, self.role, self.rapporteur, assigned_by=self.manager
        )
        self.due_at = timezone.now().replace(microsecond=0) + datetime.timedelta(days=4)
        response = self.open_response([self.proposal], due_at=self.due_at.isoformat())
        self.assertEqual(response.data["decided_count"], 1, response.data)

    def test_it_holds_past_the_selections_deadline(self):
        with freeze_time(self.due_at + datetime.timedelta(hours=1)):
            tasks.mark_expired_workflow_steps()
            instance = self.instance(self.proposal, self.report)
            self.assertEqual(instance.status, ACTIVE)
            self.assertEqual(instance.deadline, self.due_at)
            self.assertTrue(workflow_service.is_overdue(instance))
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "individual_reports")

    def test_completing_on_contributions_starts_the_next_step_on_its_own_clock(
        self,
    ):
        instance = self.instance(self.proposal, self.report)
        contribution = instance.contributions.get()
        contribution.status = StepContributionStatuses.SUBMITTED
        contribution.submitted_at = timezone.now()
        contribution.save(update_fields=["status", "submitted_at"])

        completed, next_instance = workflow_service.complete_from_contributions(
            self.proposal, instance, self.rapporteur
        )

        self.assertTrue(completed)
        self.assertEqual(next_instance.call_step, self.allocation)
        self.assertNotEqual(next_instance.deadline, self.due_at)
        self.assertEqual(next_instance.deadline_rule, DeadlineRules.DURATION)
