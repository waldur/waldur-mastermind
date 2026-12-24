"""Why an active step cannot move on, for the call manager reading it.

A step whose people are missing -- a completer role nobody holds, a partition
without a team, an evaluator role without holders, too few reviewers -- says
so on the proposal's workflow states, with the way forward.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.fixtures import CallRole, OfferingRole
from waldur_core.permissions.utils import get_users
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    contributions,
    models,
    permissions,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    COIStatuses,
    ContributorSources,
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
from waldur_mastermind.proposal.tests.test_call_steps import CallStepsTestMixin
from waldur_mastermind.proposal.tests.test_lead_only_contributions import (
    LeadOnlyStepMixin,
)
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    EvaluatorRoleTestMixin,
)
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)


def waiting_for(testcase, proposal, user):
    testcase.client.force_authenticate(user)
    response = testcase.client.get(
        factories.ProposalFactory.get_url(proposal, action="workflow_states")
    )
    testcase.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
    active = [step for step in response.data if step["status"] == "active"]
    testcase.assertEqual(len(active), 1, response.data)
    return active[0]["waiting_for"]


STAFFING_FIELDS = ("waiting_for", "awaiting_lead", "completion_warning")


def assert_applicant_reads_no_staffing(testcase, proposal):
    """The applicant team reads none of why a step waits: who is missing,
    who has a conflict of interest, how many reviewers are assigned."""
    testcase.client.force_authenticate(testcase.fixture.proposal_creator)
    response = testcase.client.get(
        factories.ProposalFactory.get_url(proposal, action="workflow_states")
    )
    testcase.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
    for step in response.data:
        for field in STAFFING_FIELDS:
            testcase.assertIsNone(step[field], (step["step"], field))


MANAGER_COMPLETES = "complete this step as a call manager"
ONCE_ANSWERED = (
    "A call manager can complete this step only once its required questions "
    "are answered."
)


def give_form(call_step, required):
    """Give ``call_step`` a form with a required question: one whose
    unanswered questions block completing the step when ``required``, an
    advisory one otherwise."""
    checklist = checklist_factories.ChecklistFactory()
    checklist_factories.QuestionFactory(checklist=checklist, required=True)
    call_step.checklist = checklist
    call_step.checklist_required = required
    call_step.full_clean()
    call_step.save()


def assert_manager_completion_offered_only_when_possible(testcase, instance, way):
    """A call manager is offered completing the step, next to ``way``, while
    nothing stops them; while its required questions are unanswered, which
    stop them too, only ``way`` is."""
    give_form(instance.call_step, required=False)
    reason = contributions.why_step_waits(instance)
    assert reason is not None
    testcase.assertIn("nobody but a call manager can complete this step", reason)
    testcase.assertTrue(reason.endswith(f": {way}, or {MANAGER_COMPLETES}."), reason)
    give_form(instance.call_step, required=True)
    reason = contributions.why_step_waits(instance)
    assert reason is not None
    testcase.assertNotIn("nobody but a call manager", reason)
    testcase.assertNotIn(MANAGER_COMPLETES, reason)
    testcase.assertTrue(reason.endswith(f": {way}. {ONCE_ANSWERED}"), reason)


class ManagerCompletionOfferTest(test.APITestCase):
    """Why a step whose completer nobody can be waits offers a call manager
    completing it only while nothing would refuse them."""

    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.proposal = factories.ProposalFactory(
            round=self.round, state=ProposalStates.SUBMITTED
        )

    def active_step(self, **values):
        values.setdefault("kind", StepKinds.ASSESSMENT)
        values.setdefault("outcome_set", OutcomeSets.DONE)
        call_step = factories.CallWorkflowStepFactory(
            call=self.call, key="opinion", order=60, **values
        )
        call_step.full_clean()
        return factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=call_step,
            step="opinion",
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )

    def test_a_call_role_nobody_holds(self):
        instance = self.active_step(completer=ResponsibleRoles.REVIEWER)
        assert_manager_completion_offered_only_when_possible(
            self, instance, "add a reviewer in the Team tab"
        )

    def test_no_panel_chair(self):
        instance = self.active_step(completer=ResponsibleRoles.PANEL_CHAIR)
        assert_manager_completion_offered_only_when_possible(
            self, instance, "set the panel chair in the call's Team tab"
        )

    def test_an_evaluator_role_nobody_holds(self):
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.ANY_USER,
        )
        instance = self.active_step(
            completer=ResponsibleRoles.PROPOSAL_ROLE, completer_proposal_role=role
        )
        assert_manager_completion_offered_only_when_possible(
            self, instance, "assign a holder"
        )

    def test_no_offering_with_a_team(self):
        instance = self.active_step(completer=ResponsibleRoles.OFFERING_MANAGER)
        give_form(instance.call_step, required=False)
        self.assertEqual(
            contributions.why_step_waits(instance),
            "No offering the proposal requests has a team, so nobody but a "
            "call manager can complete this step.",
        )
        give_form(instance.call_step, required=True)
        self.assertEqual(
            contributions.why_step_waits(instance),
            "No offering the proposal requests has a team, so only a call "
            "manager can complete this step, and only once its required "
            "questions are answered.",
        )

    def assert_completion_refused(self, instance, refused):
        with transaction.atomic():
            if refused:
                with self.assertRaises(ValueError):
                    workflow_service.enforce_completion_gates(
                        self.proposal, instance, WorkflowStepOutcomes.DONE
                    )
            else:
                workflow_service.enforce_completion_gates(
                    self.proposal, instance, WorkflowStepOutcomes.DONE
                )

    def test_completing_is_refused_alike(self):
        """The form the message reads is the one completing the step keeps."""
        instance = self.active_step(completer=ResponsibleRoles.REVIEWER)
        give_form(instance.call_step, required=True)
        self.assertTrue(contributions.blocking_required_questions(instance).exists())
        self.assert_completion_refused(instance, refused=True)
        give_form(instance.call_step, required=False)
        self.assertFalse(contributions.blocking_required_questions(instance).exists())
        self.assert_completion_refused(instance, refused=False)

    def assert_outcome_refused(self, instance, outcome, refused):
        with transaction.atomic():
            if refused:
                with self.assertRaises(ValueError):
                    workflow_service.enforce_completion_gates(
                        self.proposal, instance, outcome
                    )
            else:
                workflow_service.enforce_completion_gates(
                    self.proposal, instance, outcome
                )

    def test_a_minimum_of_reviews_is_named_from_the_settings(self):
        instance = self.active_step(
            completer=ResponsibleRoles.PANEL_CHAIR, min_contributions=2
        )
        message = (
            "The call has no panel chair or vice-chair able to act on this "
            "proposal, so nobody but a call manager can complete this step: "
            "set the panel chair in the call's Team tab, or complete this step "
            "as a call manager once 2 reviews are submitted."
        )
        self.assertEqual(contributions.why_step_waits(instance), message)
        self.assert_completion_refused(instance, refused=True)
        for _ in range(2):
            factories.ReviewFactory(
                proposal=self.proposal, state=models.Review.States.SUBMITTED
            )
        # Where the step stands changes nothing in it.
        self.assertEqual(contributions.why_step_waits(instance), message)
        self.assert_completion_refused(instance, refused=False)

    def test_a_score_threshold_on_a_step_that_cannot_be_declined(self):
        instance = self.active_step(
            completer=ResponsibleRoles.REVIEWER,
            min_score_threshold=3,
            min_contributions=2,
        )
        # As read from the database, as the refusal names it.
        instance.call_step.refresh_from_db()
        self.assertFalse(contributions.can_be_declined(instance.call_step))
        self.assertTrue(contributions.completion_may_be_gated(instance.call_step))
        reason = (
            "Nobody holds the reviewer role for the proposal's round, so nobody "
            "but a call manager can complete this step: add a reviewer in the "
            "Team tab, or complete this step as a call manager once 2 reviews "
            "are submitted"
        )
        self.assertEqual(
            contributions.why_step_waits(instance, reads_score=True),
            f"{reason} and its score reaches 3.00.",
        )
        # Whether the step has a threshold is the score readers' to know.
        self.assertEqual(contributions.why_step_waits(instance), f"{reason}.")
        self.assert_completion_refused(instance, refused=True)
        # The refusal names the threshold as the message does.
        for _ in range(2):
            factories.ReviewFactory(
                proposal=self.proposal,
                state=models.Review.States.SUBMITTED,
                summary_score=1,
            )
        with transaction.atomic():
            with self.assertRaisesMessage(ValueError, "required minimum of 3.00."):
                workflow_service.enforce_completion_gates(
                    self.proposal, instance, WorkflowStepOutcomes.DONE
                )

    def test_a_score_threshold_on_a_step_that_can_be_declined(self):
        instance = self.active_step(
            kind=StepKinds.DECISION,
            outcome_set=OutcomeSets.APPROVAL,
            completer=ResponsibleRoles.REVIEWER,
            min_score_threshold=3,
        )
        self.assertTrue(contributions.can_be_declined(instance.call_step))
        self.assertFalse(contributions.completion_may_be_gated(instance.call_step))
        self.assertEqual(
            contributions.why_step_waits(instance, reads_score=True),
            "Nobody holds the reviewer role for the proposal's round: add a "
            "reviewer in the Team tab. A call manager can also decline this step "
            "at any time, or complete it with another outcome once its score "
            "reaches 3.00.",
        )
        self.assertTrue(
            present(contributions.why_step_waits(instance)).endswith(
                f"in the Team tab, or {MANAGER_COMPLETES}."
            )
        )
        self.assert_outcome_refused(
            instance, WorkflowStepOutcomes.APPROVED, refused=True
        )
        self.assert_outcome_refused(
            instance, WorkflowStepOutcomes.DECLINED, refused=False
        )

    def test_without_a_way_forward_the_manager_completes_only_once_allowed(self):
        instance = self.active_step(
            completer=ResponsibleRoles.OFFERING_MANAGER, min_contributions=1
        )
        self.assertEqual(
            contributions.why_step_waits(instance),
            "No offering the proposal requests has a team, so nobody but a call "
            "manager can complete this step, and only once a review is "
            "submitted.",
        )

    def test_conditions_are_listed(self):
        self.assertEqual(contributions._listed(["a", "b", "c"]), "a, b and c")
        self.assertEqual(contributions._listed(["a"]), "a")

    def test_a_minimum_of_work_leaves_declining_where_a_step_allows_it(self):
        instance = self.active_step(
            kind=StepKinds.DECISION,
            outcome_set=OutcomeSets.APPROVAL,
            completer=ResponsibleRoles.PANEL_CHAIR,
            min_contributions=1,
        )
        # The task list agrees: nothing holds the manager back.
        self.assertFalse(contributions.completion_may_be_gated(instance.call_step))
        self.assertEqual(
            contributions.why_step_waits(instance),
            "The call has no panel chair or vice-chair able to act on this "
            "proposal: set the panel chair in the call's Team tab. A call "
            "manager can also decline this step at any time, or complete it "
            "with another outcome once a review is submitted.",
        )
        self.assert_outcome_refused(
            instance, WorkflowStepOutcomes.APPROVED, refused=True
        )
        self.assert_outcome_refused(
            instance, WorkflowStepOutcomes.DECLINED, refused=False
        )
        # A required form holds the manager whatever the outcome.
        give_form(instance.call_step, required=True)
        self.assertTrue(contributions.completion_may_be_gated(instance.call_step))

    def test_without_a_way_forward_the_manager_may_still_decline(self):
        instance = self.active_step(
            kind=StepKinds.DECISION,
            outcome_set=OutcomeSets.APPROVAL,
            completer=ResponsibleRoles.OFFERING_MANAGER,
            min_contributions=1,
        )
        self.assertEqual(
            contributions.why_step_waits(instance),
            "No offering the proposal requests has a team, so only a call "
            "manager can act on this step: decline it at any time, or complete "
            "it with another outcome once a review is submitted.",
        )


class OfferingsToAssessTest(PerOfferingAssessmentBase):
    """A per-offering step whose offerings have teams, but whose completer
    nobody can be: the offerings' assessments hold the call manager."""

    def test_the_manager_completes_once_the_offerings_are_assessed(self):
        self.call_step.completer = ResponsibleRoles.PANEL_CHAIR
        self.call_step.checklist_required = False
        self.call_step.full_clean()
        self.call_step.save()
        self.assertTrue(contributions.open_offering_slots(self.instance))
        self.assertTrue(
            present(contributions.why_step_waits(self.instance)).endswith(
                "in the call's Team tab, or complete this step as a call "
                "manager once the requested offerings are assessed."
            ),
            contributions.why_step_waits(self.instance),
        )

    def test_every_condition_is_listed(self):
        self.call_step.completer = ResponsibleRoles.PANEL_CHAIR
        self.call_step.checklist_required = False
        self.call_step.min_contributions = 1
        self.call_step.min_score_threshold = 3
        self.call_step.full_clean()
        self.call_step.save()
        self.instance.refresh_from_db()
        way = (
            "The call has no panel chair or vice-chair able to act on this "
            "proposal, so nobody but a call manager can complete this step: "
            "set the panel chair in the call's Team tab, or complete this step "
            "as a call manager once the requested offerings are assessed"
        )
        self.assertEqual(
            contributions.why_step_waits(self.instance, reads_score=True),
            f"{way}, a contribution is submitted and its score reaches 3.00.",
        )
        self.assertEqual(
            contributions.why_step_waits(self.instance),
            f"{way} and a contribution is submitted.",
        )


class CompleterNobodyHoldsTest(CallStepsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.committee = self.add_step(
            "committee",
            StepKinds.DECISION,
            "Committee meeting",
            1,
            outcome_set=OutcomeSets.APPROVAL,
            completer=ResponsibleRoles.PANEL_MEMBER,
        )

    def reach_committee(self):
        self.submit()
        response = self.complete("eligible")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.proposal.workflow_step, "committee")

    def test_a_panel_step_without_a_panel_says_so(self):
        self.assertFalse(
            get_users(self.call, role_name=CallRole.PANEL_MEMBER.name).exists()
        )
        self.reach_committee()
        message = waiting_for(self, self.proposal, self.fixture.call_manager)
        self.assertIn("panel member", message)
        self.assertIn("Team tab", message)

    def test_a_panel_step_with_a_panel_does_not(self):
        self.call.add_user(self.fixture.panel_member, CallRole.PANEL_MEMBER)
        self.reach_committee()
        self.assertIsNone(waiting_for(self, self.proposal, self.fixture.call_manager))

    def test_a_call_manager_step_never_waits_on_anyone(self):
        self.submit()
        self.assertIsNone(waiting_for(self, self.proposal, self.fixture.call_manager))


class TeamlessPartitionTest(PerOfferingAssessmentBase):
    def test_an_offering_without_a_team_is_named(self):
        self.offering_b.remove_user(self.manager_b, OfferingRole.MANAGER)
        message = waiting_for(self, self.proposal, self.call_manager)
        self.assertIn(self.offering_b.name, message)
        self.assertNotIn(self.offering_a.name, message)
        self.assertIn("call manager can submit", message)

    def test_offerings_with_teams_wait_for_them(self):
        self.assertIsNone(waiting_for(self, self.proposal, self.call_manager))


class EvaluatorRoleWithoutHoldersTest(EvaluatorRoleTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.questions = self.add_step(
            "questions",
            StepKinds.ASSESSMENT,
            "Questions",
            2,
            outcome_set=OutcomeSets.DONE,
            contributor_source=f"{ContributorSources.PROPOSAL_ROLE}:{self.role.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
        )

    def test_the_assignment_step_names_the_holders_missing(self):
        self.reach_assignment_step()
        message = waiting_for(self, self.proposal, self.manager)
        self.assertIn("0 of 2 required holders", message)
        assert_applicant_reads_no_staffing(self, self.proposal)

    def test_holders_yet_to_confirm_are_named(self):
        self.role.min_holders = 0
        self.role.allows_lead = False
        self.role.save()
        self.reach_assignment_step()
        self.assign(self.panel_1)
        models.ProposalRoleAssignment.objects.filter(proposal=self.proposal).update(
            coi_confirmation_required=True, coi_confirmed_at=None
        )
        response = self.complete("done")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        message = waiting_for(self, self.proposal, self.manager)
        self.assertIn("conflict of interest", message)

    def test_a_role_without_holders_is_named(self):
        self.role.min_holders = 0
        self.role.allows_lead = False
        self.role.save()
        self.reach_assignment_step()
        response = self.complete("done")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        message = waiting_for(self, self.proposal, self.manager)
        self.assertIn("Nobody holds the role 'Rapporteur'", message)


class TooFewReviewersTest(CallStepsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        review = self.call.workflow_steps.get(key="expert_review")
        review.is_enabled = True
        review.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        review.min_contributions = 2
        review.full_clean()
        review.save()
        models.CallWorkflowStep.objects.filter(
            call=self.call, key="administrative_check"
        ).update(is_enabled=False)
        self.submit()
        self.assertEqual(self.proposal.workflow_step, "expert_review")
        self.instance = self.proposal.current_step

    def submit_review(self, reviewer):
        review = factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=reviewer,
            state=models.Review.States.SUBMITTED,
        )
        # The review's contribution on the step, made with it.
        contribution = models.StepContribution.objects.get(
            proposal_step=self.instance, review=review
        )
        contribution.status = StepContributionStatuses.SUBMITTED
        contribution.save()

    def test_a_review_step_without_reviewers_asks_for_more(self):
        message = waiting_for(self, self.proposal, self.fixture.call_manager)
        self.assertEqual(
            message,
            "0 of 2 required reviews are in and no reviewer is working on the "
            "proposal: assign more reviewers to it with Create review.",
        )
        self.submit_review(self.fixture.reviewer_1)
        message = waiting_for(self, self.proposal, self.fixture.call_manager)
        self.assertIn("1 of 2 required reviews are in", message)

    def test_a_reviewer_on_the_step_learns_nothing_of_their_peers(self):
        """How many reviews are in is the call managers' alone."""
        before = contributions.why_step_waits(self.instance)
        self.submit_review(self.fixture.reviewer_1)
        self.assertTrue(
            contributions.takes_part_in_step(self.fixture.reviewer_1, self.instance)
        )
        message = waiting_for(self, self.proposal, self.fixture.reviewer_1)
        self.assertEqual(message, before)
        self.assertNotIn("reviews are in", message or "")
        self.assertIn(
            "1 of 2 required reviews are in",
            waiting_for(self, self.proposal, self.fixture.call_manager),
        )


class LeadConflictWordingTest(LeadOnlyStepMixin, test.APITestCase):
    """A lead who has not confirmed is asked to; a lead with a conflict on
    record is to be replaced."""

    def setUp(self):
        super().setUp()
        self.reach_consolidated_step()

    def test_a_lead_yet_to_confirm(self):
        models.ProposalRoleAssignment.objects.filter(
            proposal=self.proposal, user=self.lead
        ).update(coi_confirmation_required=True, coi_confirmed_at=None)
        message = waiting_for(self, self.proposal, self.manager)
        self.assertIn("has not yet confirmed having no conflict of interest", message)
        self.assertNotIn("recorded", message)

    def test_a_lead_with_a_recorded_conflict(self):
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.lead),
            proposal=self.proposal,
            status=COIStatuses.PENDING,
        )
        message = waiting_for(self, self.proposal, self.manager)
        self.assertIn("has a recorded conflict of interest", message)
        self.assertIn("replace them", message)
        self.assertIn("conflict of interest", self.awaiting_lead())
        assert_applicant_reads_no_staffing(self, self.proposal)


class ReviewersShortAheadTest(CallStepsTestMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.add_step(
            "reviewer-assignment", StepKinds.ASSIGNMENT, "Reviewer assignment", 1
        )
        review = self.call.workflow_steps.get(key="expert_review")
        review.is_enabled = True
        review.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        review.min_contributions = 2
        review.save()
        self.review_name = review.name
        self.submit()
        response = self.complete("eligible")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def warning(self):
        self.client.force_authenticate(self.fixture.call_manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="workflow_states")
        )
        active = next(s for s in response.data if s["status"] == "active")
        self.assertEqual(active["step"], "reviewer-assignment")
        return active["completion_warning"]

    def test_the_assignment_says_how_many_reviewers_are_missing(self):
        self.assertEqual(
            self.warning(),
            f"{self.review_name} needs 2 reviews; 0 reviewers are assigned.",
        )

    def test_the_applicant_reads_no_warning(self):
        self.assertIsNotNone(self.warning())
        assert_applicant_reads_no_staffing(self, self.proposal)

    def test_enough_reviewers_need_no_warning(self):
        for reviewer in (self.fixture.reviewer_1, self.fixture.reviewer_2):
            factories.ReviewFactory(proposal=self.proposal, reviewer=reviewer)
        self.assertIsNone(self.warning())

    def test_completing_anyway_is_not_refused(self):
        self.assertEqual(self.complete("done").status_code, status.HTTP_200_OK)


class ReadsAsCallManagerTest(test.APITestCase):
    """Who reads a step as one of its call's managers
    (``permissions.user_reads_as_call_manager``): how its work stands is
    theirs alone."""

    def setUp(self):
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.proposal = self.fixture.proposal

    def reads(self, user, staff=None):
        return permissions.user_reads_as_call_manager(user, self.proposal, staff=staff)

    def test_the_calls_managers_do(self):
        support = structure_factories.UserFactory(is_support=True)
        for user, staff in (
            (self.fixture.call_manager, None),
            (self.fixture.call_organizer_user, None),
            (support, None),
            (self.fixture.staff, True),
        ):
            self.assertTrue(self.reads(user, staff), user)

    def test_nobody_else_does(self):
        on_team = self.fixture.proposal_creator
        self.call.add_user(on_team, CallRole.MANAGER)

        chair = structure_factories.UserFactory()
        self.call.add_user(chair, CallRole.PANEL_MEMBER)
        self.call.panel_chair = chair
        self.call.save(update_fields=["panel_chair"])

        evaluator = structure_factories.UserFactory()
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.ANY_USER,
        )
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal, role=role, user=evaluator
        )

        offering_manager = structure_factories.UserFactory()
        self.fixture.offering.add_user(offering_manager, OfferingRole.MANAGER)

        for user in (
            on_team,
            self.fixture.reviewer_1,
            chair,
            evaluator,
            offering_manager,
        ):
            self.assertFalse(self.reads(user), user)

    def test_staff_without_the_staff_scope_only_as_call_manager(self):
        staff = self.fixture.staff
        self.assertFalse(self.reads(staff, staff=False))
        self.call.add_user(staff, CallRole.MANAGER)
        self.assertTrue(self.reads(staff, staff=False))
