"""A step shown to the applicant at results publication: completed, it reads
as still under evaluation to the applicant team -- no outcome, conditions or
released report -- until the proposal's decision is released to them."""

from unittest import mock

from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import status

from waldur_core.permissions.fixtures import CallRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    contributions,
    models,
    notification_rules,
    step_inputs,
    tasks,
)
from waldur_mastermind.proposal.enums import (
    ApplicantVisibilityTimings,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    OutcomeSets,
    ProposalStates,
    ResponsibleRoles,
    ResultsPublication,
    StepContributionStatuses,
    StepKinds,
    WorkflowPhases,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_round_lifecycle import (
    DECISION_EMAIL,
    STEP_EVENT,
    LifecycleTestBase,
)

AT_PUBLICATION = ApplicantVisibilityTimings.AT_RESULTS_PUBLICATION
CONDITIONS = "Runs only on the GPU partition."
FEEDBACK = "Strong science; the scaling plan needs work."


@mock.patch(STEP_EVENT)
@mock.patch(DECISION_EMAIL)
class ResultsPublicationTestBase(LifecycleTestBase):
    timing = AT_PUBLICATION

    def setUp(self):
        super().setUp()
        self.call.reviews_visible_to_submitters = True
        self.call.save(update_fields=["reviews_visible_to_submitters"])
        self.proposal = self.make_decidable()
        self.applicant = self.proposal.created_by

        self.technical_step = models.CallWorkflowStep.objects.get(
            call=self.call, key="technical_assessment"
        )
        self.technical_step.applicant_visible = True
        self.technical_step.applicant_visibility_timing = self.timing
        self.technical_step.save()
        self.technical = self.proposal.workflow_step_instances.get(
            step="technical_assessment"
        )
        self.technical.status = WorkflowStepInstanceStatuses.COMPLETED
        self.technical.outcome = "feasible"
        self.technical.outcome_reason = "Feasible on the GPU partition."
        self.technical.save()
        self.slot = factories.StepContributionFactory(
            proposal_step=self.technical,
            status=StepContributionStatuses.SUBMITTED,
            outcome="feasible",
            conditions=CONDITIONS,
        )

        self.feedback_step = models.CallWorkflowStep.objects.create(
            call=self.call,
            key="final-feedback",
            kind=StepKinds.ASSESSMENT,
            name="Final feedback",
            order=models.CallWorkflowStep.objects.filter(call=self.call).count() + 10,
            outcome_set=OutcomeSets.DONE,
            completer=ResponsibleRoles.CALL_MANAGER,
            applicant_visible=True,
            release_to_applicant=True,
            applicant_visibility_timing=self.timing,
            is_enabled=False,
        )
        self.feedback = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=self.feedback_step,
            step=self.feedback_step.key,
            status=WorkflowStepInstanceStatuses.COMPLETED,
            outcome="done",
        )
        step_inputs.release(self.feedback, self.call_manager, FEEDBACK)

    def states(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return {row["step"]: row for row in response.data}

    def released(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "released_reports")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def assert_under_evaluation(self, user):
        states = self.states(user)
        technical = states["technical_assessment"]
        self.assertEqual(technical["status"], WorkflowStepInstanceStatuses.ACTIVE)
        self.assertIsNone(technical["outcome"])
        self.assertEqual(technical["outcome_reason"], "")
        self.assertIsNone(technical["completed_at"])
        self.assertEqual(technical["applicant_visibility_timing"], AT_PUBLICATION)
        feedback = states["final-feedback"]
        self.assertEqual(feedback["status"], WorkflowStepInstanceStatuses.ACTIVE)
        self.assertIsNone(feedback["outcome"])
        self.assertIsNone(feedback["released_at"])
        self.assertEqual(self.released(user), [])
        self.assertFalse(contributions.user_can_read(user, self.slot))
        self.assertEqual(tasks.applicant_report_texts(self.proposal), [])

    def assert_told(self, user):
        states = self.states(user)
        technical = states["technical_assessment"]
        self.assertEqual(technical["status"], WorkflowStepInstanceStatuses.COMPLETED)
        self.assertEqual(technical["outcome"], "feasible")
        feedback = states["final-feedback"]
        self.assertEqual(feedback["status"], WorkflowStepInstanceStatuses.COMPLETED)
        self.assertIsNotNone(feedback["released_at"])
        [report] = self.released(user)
        self.assertEqual(report["text"], FEEDBACK)
        self.assertTrue(contributions.user_can_read(user, self.slot))

    def assert_call_team_reads_it_all(self):
        states = self.states(self.call_manager)
        self.assertEqual(
            states["technical_assessment"]["status"],
            WorkflowStepInstanceStatuses.COMPLETED,
        )
        self.assertEqual(states["technical_assessment"]["outcome"], "feasible")
        [report] = self.released(self.call_manager)
        self.assertEqual(report["text"], FEEDBACK)


class WithRoundTest(ResultsPublicationTestBase):
    def test_the_applicant_learns_the_steps_at_the_rounds_publication(self, *_):
        self.assert_under_evaluation(self.applicant)
        self.assert_call_team_reads_it_all()

        self.decide(self.proposal)
        self.assertTrue(self.proposal.decision_held)
        self.assert_under_evaluation(self.applicant)
        self.assert_call_team_reads_it_all()

        response = self.publish()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)
        self.assert_told(self.applicant)

    def test_results_mail_carries_the_released_text(self, *_):
        self.decide(self.proposal)
        self.publish()
        self.proposal.refresh_from_db()
        [mail] = tasks.proposal_state_update_mails(
            self.proposal, ProposalStates.IN_REVIEW, ProposalStates.ACCEPTED
        )
        self.assertEqual(
            mail.context["released_reports"],
            [{"step_name": "Final feedback", "text": FEEDBACK}],
        )
        self.assertEqual(
            self.released(self.applicant)[0]["text"],
            mail.context["released_reports"][0]["text"],
        )

    def decision_row(self, user):
        [row] = [
            row for row in self.states(user).values() if row["is_allocation_decision"]
        ]
        return dict(row)

    def note_decision(self, text):
        """What complete_step does with the notes given with a decision."""
        instance = self.allocation_instance(self.proposal)
        instance.internal_notes = text
        instance.save(update_fields=["internal_notes"])

    def test_a_held_decision_changes_nothing_for_its_completer(self, *_):
        """A panel member's whole row stays as it was when the decision is
        made: they learn of it with everyone else."""
        models.CallWorkflowStep.objects.filter(
            call=self.call, is_allocation_decision=True
        ).update(completer=ResponsibleRoles.PANEL_MEMBER)
        member = structure_factories.UserFactory()
        self.call.add_user(member, CallRole.PANEL_MEMBER)
        self.note_decision("Ask the chair first.")

        undecided = self.decision_row(member)
        self.assertEqual(undecided["status"], WorkflowStepInstanceStatuses.ACTIVE)
        self.assertTrue(undecided["is_completer"])
        self.assertIsNone(undecided["internal_notes"])

        self.decide(self.proposal)
        self.note_decision("Approved over the panel's ranking.")
        self.assertTrue(self.proposal.decision_held)
        self.assertEqual(self.decision_row(member), undecided)
        self.assertEqual(
            self.decision_row(self.call_manager)["internal_notes"],
            "Approved over the panel's ranking.",
        )

        # Taken back, its notes would still tell what it was.
        self.reopen(self.proposal)
        self.assertIsNone(self.decision_row(member)["internal_notes"])

        self.decide(self.proposal)
        self.publish()
        published = self.decision_row(member)
        self.assertEqual(published["status"], WorkflowStepInstanceStatuses.COMPLETED)
        self.assertFalse(published["is_completer"])
        self.assertEqual(
            published["internal_notes"], "Approved over the panel's ranking."
        )

    def test_a_reopened_decision_hides_the_steps_again(self, *_):
        self.decide(self.proposal)
        self.reopen(self.proposal)
        self.assertFalse(self.proposal.decision_held)
        self.assert_under_evaluation(self.applicant)


class ImmediatelyTest(ResultsPublicationTestBase):
    publish_results = ResultsPublication.IMMEDIATELY

    def test_the_applicant_learns_the_steps_with_the_decision(self, *_):
        self.assert_under_evaluation(self.applicant)

        self.decide(self.proposal)
        self.assertEqual(self.proposal.state, ProposalStates.ACCEPTED)
        self.assert_told(self.applicant)

    def test_a_rejected_proposal_is_decided(self, *_):
        self.proposal.state = ProposalStates.REJECTED
        self.proposal.save(update_fields=["state"])
        self.assert_told(self.applicant)


class DeclinedAwardTest(ResultsPublicationTestBase):
    """Both PRP templates cancel the proposal when the applicant declines the
    award (award_response on_negative: cancel): what they were told with the
    results stays theirs."""

    def make_decidable(self, award_response=False):
        return super().make_decidable(award_response=True)

    def test_declining_the_award_keeps_the_results_released(self, *_):
        self.decide(self.proposal)
        self.publish()
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.IN_REVIEW)
        self.assertEqual(self.proposal.workflow_step, "award_response")
        self.assert_told(self.applicant)

        award = self.proposal.workflow_step_instances.get(step="award_response")
        self.client.force_authenticate(self.applicant)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                factories.ProposalFactory.get_url(
                    self.proposal, "complete_workflow_step"
                ),
                {"step_uuid": award.uuid.hex, "outcome": "declined"},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.CANCELED)
        self.assertTrue(self.proposal.results_released())
        self.assert_told(self.applicant)
        self.assertEqual(
            tasks.applicant_report_texts(self.proposal),
            [{"step_name": "Final feedback", "text": FEEDBACK}],
        )

    def test_a_proposal_canceled_before_the_decision_was_never_told(self, *_):
        self.proposal.state = ProposalStates.CANCELED
        self.proposal.save(update_fields=["state"])
        self.assertFalse(self.proposal.results_released())
        self.assert_under_evaluation(self.applicant)


class OnCompletionTest(ResultsPublicationTestBase):
    """Existing steps keep today's behaviour."""

    timing = ApplicantVisibilityTimings.ON_COMPLETION

    def test_the_applicant_reads_the_step_as_it_ends(self, *_):
        self.assertEqual(
            models.CallWorkflowStep(
                call=self.call, kind=StepKinds.ASSESSMENT
            ).applicant_visibility_timing,
            ApplicantVisibilityTimings.ON_COMPLETION,
        )
        self.assert_told(self.applicant)

    def test_a_hidden_step_stays_hidden(self, *_):
        self.technical_step.applicant_visible = False
        self.technical_step.save()
        technical = self.states(self.applicant)["technical_assessment"]
        self.assertEqual(technical["status"], WorkflowStepInstanceStatuses.COMPLETED)
        self.assertIsNone(technical["outcome"])


class StepMailTest(ResultsPublicationTestBase):
    def setUp(self):
        super().setUp()
        self.check_step = models.CallWorkflowStep.objects.get(
            call=self.call, key="administrative_check"
        )
        self.check_step.applicant_visible = True
        self.check_step.applicant_visibility_timing = AT_PUBLICATION
        self.check_step.save()
        self.check = self.proposal.workflow_step_instances.get(
            step="administrative_check"
        )
        self.check.outcome = "eligible"
        self.check.save()
        self.rule = models.CallWorkflowStepNotificationRule.objects.create(
            workflow_step=self.check_step,
            trigger=NotificationRuleTriggers.STEP_COMPLETED,
            recipient=NotificationRuleRecipients.APPLICANT,
        )
        self.assertFalse(notification_rules.is_internal_step(self.check_step))

    def mails(self):
        return tasks.step_event_mails(
            self.check, NotificationRuleTriggers.STEP_COMPLETED, [self.rule]
        )

    def test_the_applicant_is_not_told_before_the_results(self, *_):
        self.assertEqual(self.mails(), [])
        self.assertEqual(
            tasks._step_outcome_for(self.applicant, self.check), (None, "")
        )

        self.decide(self.proposal)
        self.publish()
        self.check.refresh_from_db()
        [mail] = self.mails()
        self.assertIn(self.applicant, mail.recipients)


class ConfigurationTest(ResultsPublicationTestBase):
    def step(self, **values):
        return models.CallWorkflowStep(
            call=self.call,
            key="probe",
            name="Probe",
            applicant_visibility_timing=AT_PUBLICATION,
            **values,
        )

    def test_refused_where_there_are_no_results_to_wait_for(self, *_):
        for values in (
            {
                "kind": StepKinds.APPLICANT_ACTION,
                "completer": ResponsibleRoles.APPLICANT,
            },
            {
                "kind": StepKinds.DECISION,
                "completer": ResponsibleRoles.CALL_MANAGER,
                "phase": WorkflowPhases.EXTENSION,
            },
        ):
            with self.assertRaises(DjangoValidationError) as error:
                self.step(**values).clean()
            self.assertIn("applicant_visibility_timing", error.exception.message_dict)

    def test_set_through_the_call_steps_api(self, *_):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        url = (
            f"/api/proposal-protected-calls/{self.call.uuid.hex}"
            f"/workflow_steps/{self.check_uuid()}/"
        )
        response = self.client.patch(
            url, {"applicant_visibility_timing": AT_PUBLICATION}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["applicant_visibility_timing"], AT_PUBLICATION)
        response = self.client.patch(
            url,
            {"applicant_visibility_timing": ApplicantVisibilityTimings.ON_COMPLETION},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def check_uuid(self):
        return models.CallWorkflowStep.objects.get(
            call=self.call, key="administrative_check"
        ).uuid.hex
