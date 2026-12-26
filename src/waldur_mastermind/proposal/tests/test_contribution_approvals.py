"""A report approved, or returned, by the other evaluators before its step
completes; and a step completed without all it asks for, with a reason."""

from datetime import timedelta
from typing import TYPE_CHECKING, Any

from django.core import mail
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework import test

from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests.factories import NotificationFactory
from waldur_mastermind.proposal import (
    call_transfer,
    contribution_approvals,
    contributions,
    models,
    my_tasks,
    proposal_roles,
    tasks,
    utils,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    COIStatuses,
    ContributionApprovalStatuses,
    ContributorSources,
    NotificationRuleRecipients,
    NotificationRuleTriggers,
    OnDeadline,
    OutcomeSets,
    ProposalRoleEligibility,
    ResponsibleRoles,
    ReviewRejectionCauses,
    StepContributionStatuses,
    StepKinds,
    TransitionModes,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_steps import CallStepsTestMixin

Approvals = ContributionApprovalStatuses
States = models.Review.States
ACTIVE = WorkflowStepInstanceStatuses.ACTIVE
COMPLETED = WorkflowStepInstanceStatuses.COMPLETED

if TYPE_CHECKING:
    ApiTestCase = test.APITestCase
else:
    ApiTestCase = object


class ApprovalMixin(CallStepsTestMixin, ApiTestCase):
    """Two experts evaluate, and the first of them writes the report."""

    blind = True

    def setUp(self):
        super().setUp()
        self.manager = self.fixture.call_manager
        self.evaluation = self.add_step(
            "expert-evaluation",
            StepKinds.ASSESSMENT,
            "Expert evaluation",
            1,
            contributor_source=ContributorSources.ASSIGNED_REVIEWERS,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.REVIEWED,
            blind_review=self.blind,
            min_contributions=2,
            max_contributions=3,
        )
        self.role = models.CallProposalRole.objects.create(
            call=self.call,
            key="lead_expert",
            name="Lead expert",
            eligible_from=ProposalRoleEligibility.ANY_USER,
            max_holders=1,
        )
        self.form = checklist_factories.ChecklistFactory(
            name="Report", checklist_type="workflow_step"
        )
        self.question = checklist_factories.QuestionFactory(
            checklist=self.form, required=False, question_type="text_area"
        )
        self.consensus = self.add_step(
            "consensus-report",
            StepKinds.ASSESSMENT,
            "Consensus report",
            2,
            contributor_source=f"proposal_role:{self.role.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
            min_contributions=1,
            max_contributions=1,
            completes_on_contributions=True,
            on_deadline=OnDeadline.HOLD,
            duration_in_days=3,
            checklist=self.form,
        )
        self.consensus.input_steps.set([self.evaluation])
        self.consensus.approved_by_step = self.evaluation
        self.consensus.save()
        self.lead = structure_factories.UserFactory()
        self.expert = structure_factories.UserFactory()
        self.third = structure_factories.UserFactory()

    # -- driving ------------------------------------------------------------

    def review(self, user, state=States.SUBMITTED):
        return factories.ReviewFactory(
            proposal=self.proposal,
            reviewer=user,
            state=state,
            submitted_at=timezone.now() if state == States.SUBMITTED else None,
            summary_score=4,
        )

    def name_lead(self, user):
        return models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal,
            role=self.role,
            user=user,
            coi_confirmation_required=False,
        )

    def reach_consensus(self, *experts):
        self.submit()
        self.assertEqual(self.complete("eligible").status_code, 200)
        self.reviews = [self.review(e) for e in experts or (self.lead, self.expert)]
        self.assignment = self.name_lead(self.lead)
        response = self.complete("reviewed")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.proposal.workflow_step, "consensus-report")

    def instance(self, call_step=None):
        return self.proposal.workflow_step_instances.get(
            call_step=call_step or self.consensus
        )

    def post(self, action, user, **data):
        self.client.force_authenticate(user)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                factories.ProposalFactory.get_url(self.proposal, action),
                data,
                format="json",
            )

    def write(self, user=None):
        response = self.post(
            "submit_contribution",
            user or self.lead,
            step_uuid=self.consensus.uuid.hex,
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.report: Any = models.StepContribution.objects.get(
            uuid=response.data["contribution"]["uuid"]
        )
        return response

    def approve(self, user):
        return self.post(
            "approve_contribution", user, contribution_uuid=self.report.uuid.hex
        )

    def send_back(self, user, comment="Say more about data.", **extra):
        return self.post(
            "return_contribution",
            user,
            contribution_uuid=self.report.uuid.hex,
            comment=comment,
            **extra,
        )

    def answers(self, user):
        self.client.force_authenticate(user)
        return self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "step-checklist-responses")
            + f"?step_uuid={self.consensus.uuid.hex}"
        )

    def finish(self, user=None, step=None, outcome="done", **extra):
        return self.post(
            "complete_workflow_step",
            user or self.manager,
            step_uuid=self.instance(step).uuid.hex,
            outcome=outcome,
            **extra,
        )

    def shown(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "contributions")
        )
        rows = response.data if response.status_code == 200 else []
        return next(
            (row for row in rows if row["uuid"] == self.report.uuid.hex),
            None,
        )

    def consensus_row(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        )
        return next(r for r in response.data if r["step"] == "consensus-report")

    def statuses(self):
        return {
            row.approver_id: row.status
            for row in self.report.approvals.filter(version__isnull=True)
        }


class ApproveTest(ApprovalMixin, test.APITestCase):
    def test_the_step_waits_for_every_other_expert(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.assertFalse(self.write().data["step_completed"])
        self.assertEqual(
            self.statuses(),
            {self.expert.pk: Approvals.PENDING, self.third.pk: Approvals.PENDING},
        )
        response = self.approve(self.expert)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["step_completed"])
        self.assertEqual(self.instance().status, ACTIVE)

        response = self.approve(self.third)
        self.assertTrue(response.data["step_completed"], response.data)
        self.assertEqual(self.instance().status, COMPLETED)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.workflow_step, "allocation_decision")

    def test_nobody_else_approves(self):
        self.reach_consensus()
        self.write()
        outsider = structure_factories.UserFactory()
        for user, code in (
            (self.lead, 400),
            (self.manager, 400),
            (self.fixture.staff, 400),
            (self.fixture.proposal_creator, 404),
            (outsider, 404),
        ):
            for call in (self.approve, self.send_back):
                response = call(user)
                self.assertEqual(response.status_code, code, (user, response.data))
        self.assertEqual(self.instance().status, ACTIVE)
        self.assertEqual(self.statuses(), {self.expert.pk: Approvals.PENDING})

    def test_the_managers_cannot_complete_without_a_reason(self):
        self.reach_consensus()
        self.write()
        response = self.finish()
        self.assertEqual(response.status_code, 400)
        self.assertIn("0 of 1 required approvals", str(response.data))

    def test_an_approval_is_given_once(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.approve(self.expert)
        for call in (self.approve, self.send_back):
            self.assertEqual(call(self.expert).status_code, 400)

    def test_a_skipped_input_step_asks_nobody(self):
        self.reach_consensus()
        instance = self.instance(self.evaluation)
        instance.status = WorkflowStepInstanceStatuses.SKIPPED
        instance.save()
        self.assertTrue(self.write().data["step_completed"])


class ReturnTest(ApprovalMixin, test.APITestCase):
    def test_returned_revised_and_approved_again(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.approve(self.third)
        response = self.send_back(
            self.expert,
            question_comments=[
                {"question_uuid": self.question.uuid.hex, "comment": "Too short."}
            ],
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(response.data["contribution"])
        self.report.refresh_from_db()
        self.assertEqual(self.report.status, StepContributionStatuses.PENDING)
        # The author reads what to change; the approvers read nothing of the
        # draft.
        shown = self.shown(self.lead)
        returned = next(r for r in shown["approvals"] if r["status"] == "returned")
        self.assertEqual(returned["comment"], "Say more about data.")
        self.assertEqual(returned["question_comments"][0]["comment"], "Too short.")
        self.assertFalse(returned["is_current"])
        self.assertIsNone(self.shown(self.expert))

        # The approval given before does not carry over.
        self.write()
        self.assertEqual(
            self.statuses(),
            {self.expert.pk: Approvals.PENDING, self.third.pk: Approvals.PENDING},
        )
        self.approve(self.expert)
        self.assertEqual(self.instance().status, ACTIVE)
        self.approve(self.third)
        self.assertEqual(self.instance().status, COMPLETED)

    def test_any_number_of_rounds(self):
        self.reach_consensus()
        for number in range(3):
            self.write()
            self.assertEqual(self.send_back(self.expert).status_code, 200, number)
        self.write()
        self.assertTrue(self.approve(self.expert).data["step_completed"])
        self.assertEqual(self.report.versions.count(), 3)
        self.assertEqual(self.report.approvals.count(), 4)

    def test_a_comment_is_required(self):
        self.reach_consensus()
        self.write()
        self.assertEqual(self.send_back(self.expert, comment=" ").status_code, 400)
        response = self.send_back(
            self.expert,
            question_comments=[{"question_uuid": "0" * 32, "comment": "What?"}],
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.statuses(), {self.expert.pk: Approvals.PENDING})

    def test_the_author_has_the_steps_duration_again(self):
        self.reach_consensus()
        models.ProposalWorkflowStepInstance.objects.filter(
            pk=self.instance().pk
        ).update(deadline=timezone.now() - timedelta(days=1))
        self.write()
        self.send_back(self.expert)
        self.report.refresh_from_db()
        self.assertGreater(self.report.due_at, timezone.now() + timedelta(days=2))


class WhoReadsTest(ApprovalMixin, test.APITestCase):
    def test_blind_experts_stay_unknown_to_one_another(self):
        self.reach_consensus()
        self.write()
        approver = self.shown(self.expert)
        self.assertTrue(approver["can_approve"])
        self.assertIsNone(approver["contributor_uuid"])
        self.assertNotIn(self.lead.full_name, str(approver))
        self.send_back(self.expert)
        lead = self.shown(self.lead)
        row = lead["approvals"][0]
        self.assertIsNone(row["approver_uuid"])
        self.assertRegex(row["approver_name"], r"^Reviewer \d$")
        self.assertNotIn(self.expert.full_name, str(lead))
        self.assertIsNone(lead["reopening"]["reopened_by_name"])
        # Nor through the list of change requests.
        self.client.force_authenticate(self.lead)
        requests = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "change_requests")
        ).data
        self.assertEqual([r["requested_by_name"] for r in requests], [None])

        manager = self.shown(self.manager)
        self.assertEqual(manager["approvals"][0]["approver_uuid"], self.expert.uuid.hex)
        self.assertEqual(
            manager["reopening"]["reopened_by_name"], self.expert.full_name
        )

    def test_who_completed_it_stays_unknown(self):
        self.reach_consensus()
        self.write()
        self.approve(self.expert)
        self.client.force_authenticate(self.lead)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        )
        row = next(r for r in response.data if r["step"] == "consensus-report")
        self.assertIsNone(row["completed_by"])

    def test_the_applicant_reads_none_of_it(self):
        self.call.reviews_visible_to_submitters = True
        self.call.save()
        self.consensus.release_to_applicant = True
        self.consensus.save()
        self.reach_consensus()
        self.write()
        self.send_back(self.expert)
        self.write()
        self.approve(self.expert)
        self.post(
            "release_step_report", self.manager, step_uuid=self.consensus.uuid.hex
        )
        applicant = self.fixture.proposal_creator
        shown = self.shown(applicant)
        if shown is not None:
            self.assertEqual(shown["approvals"], [])
            self.assertFalse(shown["can_approve"])
        self.client.force_authenticate(applicant)
        for action in ("contributions", "released_reports", "change_requests"):
            response = self.client.get(
                factories.ProposalFactory.get_url(self.proposal, action)
            )
            self.assertNotIn("Say more about data", str(response.data), action)
            self.assertNotIn(self.expert.uuid.hex, str(response.data), action)

    def test_an_approver_reads_the_report_only_as_submitted(self):
        self.reach_consensus()
        self.write()
        self.assertIsNotNone(self.shown(self.expert))
        self.send_back(self.expert)
        self.assertIsNone(self.shown(self.expert))

    def test_the_author_and_the_approvers_read_its_answers(self):
        """An approver judges the report by its answers; the author reads
        them to see what the comments are about."""
        self.reach_consensus()
        self.write()
        for user in (self.lead, self.expert, self.manager):
            response = self.answers(user)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(
                [row["uuid"] for row in response.data], [self.report.uuid.hex]
            )
        self.assertNotIn(self.lead.full_name, str(self.answers(self.expert).data))
        self.assertEqual(self.answers(self.fixture.proposal_creator).status_code, 403)
        self.assertIn(self.answers(self.third).status_code, (403, 404))

        self.send_back(self.expert)
        self.assertEqual(self.answers(self.lead).status_code, 200)
        self.assertEqual(self.answers(self.expert).status_code, 403)


class LaterStepTest(ApprovalMixin, test.APITestCase):
    def test_a_later_step_reads_the_report_not_the_comments(self):
        role = models.CallProposalRole.objects.create(
            call=self.call,
            key="reader",
            name="Reader",
            eligible_from=ProposalRoleEligibility.ANY_USER,
            max_holders=1,
        )
        later = self.add_step(
            "summary",
            StepKinds.ASSESSMENT,
            "Summary",
            3,
            contributor_source=f"proposal_role:{role.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        later.input_steps.set([self.consensus])
        self.reach_consensus()
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal,
            role=role,
            user=self.third,
            coi_confirmation_required=False,
        )
        self.write()
        self.send_back(self.expert)
        self.write()
        self.assertTrue(self.approve(self.expert).data["step_completed"])
        self.client.force_authenticate(self.third)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "step_inputs"),
            {"step_uuid": later.uuid.hex},
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(self.report.uuid.hex, str(response.data))
        self.assertNotIn("Say more about data", str(response.data))


class ReviewReportTest(ApprovalMixin, test.APITestCase):
    """The report is itself a review, by an assigned reviewer."""

    def setUp(self):
        super().setUp()
        self.consensus.contributor_source = ContributorSources.ASSIGNED_REVIEWERS
        self.consensus.save()

    def test_a_blind_approver_stays_unknown_to_its_author(self):
        self.submit()
        self.complete("eligible")
        for expert in (self.lead, self.expert):
            self.review(expert)
        self.assertEqual(self.complete("reviewed").status_code, 200)
        with self.captureOnCommitCallbacks(execute=True):
            review = self.review(self.third)
        self.report = review.contribution
        self.assertEqual(self.report.proposal_step.call_step, self.consensus)
        response = self.send_back(self.expert)
        self.assertEqual(response.status_code, 200, response.data)

        self.client.force_authenticate(self.third)
        shown = self.client.get(factories.ReviewFactory.get_url(review))
        self.assertEqual(shown.status_code, 200)
        self.assertEqual(shown.data["reopening"]["message"], "Say more about data.")
        self.assertIsNone(shown.data["reopening"]["reopened_by_name"])
        self.assertNotIn(self.expert.uuid.hex, str(shown.data))
        feed = self.client.get(
            "/api/events/", {"scope": factories.ReviewFactory.get_url(review)}
        )
        self.assertNotIn(self.expert.uuid.hex, str(feed.data))
        self.assertFalse(
            Event.objects.filter(
                event_type=EventType.PROPOSAL_CONTRIBUTION_REOPENED,
                feed__object_id=review.pk,
                feed__content_type__model="review",
            ).exists()
        )


class OpenApprovalMixin(ApprovalMixin):
    blind = False


class OpenReviewTest(OpenApprovalMixin, test.APITestCase):
    def test_names_are_shown_where_the_review_is_not_blind(self):
        self.reach_consensus()
        self.write()
        self.send_back(self.expert)
        row = self.shown(self.lead)["approvals"][0]
        self.assertEqual(row["approver_uuid"], self.expert.uuid.hex)


@override_settings(task_always_eager=True)
class WhoApprovesTest(ApprovalMixin, test.APITestCase):
    def test_a_third_expert_added_meanwhile_is_asked(self):
        self.reach_consensus()
        self.write()
        with self.captureOnCommitCallbacks(execute=True):
            review = self.review(self.third, States.IN_REVIEW)
        self.assertEqual(self.statuses()[self.third.pk], Approvals.PENDING)
        self.assertFalse(self.approve(self.expert).data["step_completed"])
        # Not before their own evaluation is in: nor are they asked, or
        # given a date, until then.
        self.assertIsNone(self.report.approvals.get(approver=self.third).due_at)
        # They evaluate without having read what the others agreed on.
        self.assertIsNone(self.shown(self.third))
        self.assertIn(self.answers(self.third).status_code, (403, 404))
        response = self.approve(self.third)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            [t for t in my_tasks.tasks_of(self.third) if t.needed == "approve"], []
        )
        with self.captureOnCommitCallbacks(execute=True):
            review.state = States.SUBMITTED
            review.save()
        self.assertIsNotNone(self.report.approvals.get(approver=self.third).due_at)
        self.assertIsNotNone(self.shown(self.third))
        self.assertTrue(self.approve(self.third).data["step_completed"])

    def test_a_reviewer_who_leaves_is_not_waited_for(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.approve(self.expert)
        review = self.reviews[2]
        with self.captureOnCommitCallbacks(execute=True):
            review.state = States.REJECTED
            review.save()
        self.assertEqual(self.instance().status, COMPLETED)

    def test_a_conflicted_expert_neither_approves_nor_reads(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.assertIsNotNone(self.shown(self.expert))
        factories.ConflictOfInterestFactory(
            proposal=self.proposal,
            reviewer=factories.ReviewerProfileFactory(user=self.expert),
            call=self.call,
            status=COIStatuses.RECUSED,
        )
        self.assertIsNone(self.shown(self.expert))
        self.assertIn(self.answers(self.expert).status_code, (403, 404))
        self.assertEqual(self.approve(self.expert).status_code, 404)
        self.assertTrue(self.approve(self.third).data["step_completed"])

    def test_a_new_lead_writes_a_report_of_their_own(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.approve(self.expert)
        earlier = self.report
        with self.captureOnCommitCallbacks(execute=True), transaction.atomic():
            proposal_roles.revoke(self.assignment, self.manager)
        self.name_lead(self.third)
        self.assertEqual(self.finish().status_code, 400)
        self.write(self.third)
        self.assertNotEqual(self.report.pk, earlier.pk)
        self.assertEqual(
            self.statuses(),
            {self.lead.pk: Approvals.PENDING, self.expert.pk: Approvals.PENDING},
        )
        # The approval of the earlier report does not carry over.
        self.approve(self.lead)
        self.assertEqual(self.instance().status, ACTIVE)
        self.assertTrue(self.approve(self.expert).data["step_completed"])
        # Nor does that report count once the step is completed.
        instance = self.instance()
        self.assertEqual(
            list(contributions.counted_contributions(instance)), [self.report]
        )
        earlier.refresh_from_db()
        self.assertEqual(earlier.status, StepContributionStatuses.WITHDRAWN)

    def test_a_late_expert_has_the_steps_duration(self):
        self.evaluation.duration_in_days = 5
        self.evaluation.save()
        self.reach_consensus()
        self.write()
        self.proposal.workflow_step_instances.filter(call_step=self.evaluation).update(
            deadline=timezone.now() - timedelta(days=1)
        )
        with self.captureOnCommitCallbacks(execute=True):
            review = self.review(self.third, States.IN_REVIEW)
        tasks.expired_reviews_should_be_cancelled()
        review = models.Review.objects.get(pk=review.pk)
        self.assertEqual(review.state, States.IN_REVIEW)
        self.assertGreater(review.review_end_date, timezone.now() + timedelta(days=4))
        self.assertEqual(self.statuses()[self.third.pk], Approvals.PENDING)

    def test_an_expert_revising_their_evaluation_does_not_read_the_report(self):
        self.reach_consensus()
        self.write()
        self.assertIsNotNone(self.shown(self.expert))
        response = self.post(
            "reopen_contribution",
            self.manager,
            contribution_uuid=self.reviews[1].contribution.uuid.hex,
            message="Check the scores.",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIsNone(self.shown(self.expert))

    def test_a_passed_deadline_does_not_replace_the_approval(self):
        self.consensus.on_deadline = OnDeadline.LAPSE
        self.consensus.save()
        self.reach_consensus()
        self.write()
        self.proposal.workflow_step_instances.filter(call_step=self.consensus).update(
            deadline=timezone.now() - timedelta(days=1)
        )
        tasks.mark_expired_workflow_steps()
        self.assertEqual(self.instance().status, ACTIVE)
        # Late, it is the managers' to resolve.
        self.assertIn("complete", [t.needed for t in my_tasks.tasks_of(self.manager)])

    def test_a_rejected_proposal_waits_for_nobody(self):
        self.reach_consensus()
        self.write()
        response = self.post(
            "reject_workflow_step",
            self.manager,
            step_uuid=self.instance().uuid.hex,
            reason="Withdrawn.",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.statuses(), {self.expert.pk: Approvals.SUPERSEDED})

    def test_nobody_left_is_told_to_the_managers(self):
        self.reach_consensus()
        self.write()
        models.Review.objects.filter(pk=self.reviews[1].pk).update(
            state=States.REJECTED
        )
        models.StepContribution.objects.filter(review=self.reviews[1]).update(
            status=StepContributionStatuses.WITHDRAWN
        )
        self.assertEqual(self.finish().status_code, 400)
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, "workflow_states")
        )
        row = next(r for r in response.data if r["step"] == "consensus-report")
        self.assertIn("Nobody is left", row["waiting_for"])
        self.assertIn("nobody left", row["override_needed"])


class SettledApprovalTest(ApprovalMixin, test.APITestCase):
    def test_with_the_last_approver_gone_the_author_completed_the_step(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.approve(self.expert)
        self.assertEqual(self.instance().status, "active")
        models.StepContribution.objects.filter(
            proposal_step=self.instance(self.evaluation), contributor=self.third
        ).update(status=StepContributionStatuses.WITHDRAWN)
        _, completed, _ = workflow_service.settle_approvals(self.proposal.pk)
        self.assertTrue(completed)
        self.assertEqual(self.instance().completed_by, self.lead)


@override_settings(task_always_eager=True)
class ApprovalTasksAndMailTest(ApprovalMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        NotificationFactory(key="proposal.workflow_step_event")

    def mails_to(self, user):
        return [m for m in mail.outbox if user.email in m.to]

    def test_the_approver_has_a_task_until_they_answer(self):
        self.reach_consensus()
        self.write()
        tasks_now = my_tasks.tasks_of(self.expert)
        self.assertEqual([t.needed for t in tasks_now], ["approve"])
        self.assertIsNotNone(tasks_now[0].due_at)
        # The managers wait for the experts, not the other way round.
        self.assertNotIn(
            "complete", [t.needed for t in my_tasks.tasks_of(self.manager)]
        )
        self.send_back(self.expert)
        self.assertEqual(my_tasks.tasks_of(self.expert), [])
        self.assertEqual(
            [t.needed for t in my_tasks.tasks_of(self.lead)], ["contribute"]
        )

    def test_mail_asks_returns_and_confirms(self):
        self.reach_consensus()
        mail.outbox = []
        self.write()
        asked = self.mails_to(self.expert)
        self.assertEqual(len(asked), 1)
        self.assertIn("awaits your approval", asked[0].subject)
        self.assertNotIn(self.lead.full_name, asked[0].body)
        mail.outbox = []
        self.send_back(self.expert)
        returned = self.mails_to(self.lead)
        self.assertEqual(len(returned), 1)
        self.assertIn("Say more about data.", returned[0].body)
        self.assertNotIn(self.expert.full_name, returned[0].body)
        self.write()
        mail.outbox = []
        self.approve(self.expert)
        self.assertTrue(
            any("was approved" in m.subject for m in self.mails_to(self.lead))
        )

    def test_one_added_meanwhile_is_asked_once_their_evaluation_is_in(self):
        self.reach_consensus()
        self.write()
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            review = self.review(self.third, States.IN_REVIEW)
        asked = "awaits your approval"
        self.assertFalse([m for m in mail.outbox if asked in m.subject])
        with self.captureOnCommitCallbacks(execute=True):
            review.state = States.SUBMITTED
            review.save()
        self.assertEqual(
            [m.to for m in mail.outbox if asked in m.subject], [[self.third.email]]
        )
        # Nor again, once given more time.
        approval = self.report.approvals.get(approver=self.third)
        self.post(
            "extend_contribution_approval",
            self.manager,
            approval_uuid=approval.uuid.hex,
            due_at=timezone.now() + timedelta(days=20),
        )
        mail.outbox = []
        self.approve(self.expert)
        self.assertFalse([m for m in mail.outbox if asked in m.subject])

    def test_reminded_of_their_own_date_once(self):
        models.CallWorkflowStepNotificationRule.objects.update_or_create(
            workflow_step=self.consensus,
            trigger=NotificationRuleTriggers.DEADLINE_APPROACHING,
            recipient=NotificationRuleRecipients.CALL_MANAGERS,
            days_before=1,
            defaults={"is_enabled": True},
        )
        self.reach_consensus()
        self.write()
        approval = self.report.approvals.get()
        approval.due_at = timezone.now() + timedelta(days=1)
        approval.save()
        mail.outbox = []
        tasks.send_workflow_step_deadline_reminders()
        tasks.send_workflow_step_deadline_reminders()
        self.assertEqual(len(self.mails_to(self.expert)), 1)
        self.assertIn("due in 1 day", self.mails_to(self.expert)[0].subject)

    def test_the_managers_give_an_approver_more_time(self):
        self.reach_consensus()
        self.write()
        approval = self.report.approvals.get()
        due_at = timezone.now() + timedelta(days=20)
        data = {"approval_uuid": approval.uuid.hex, "due_at": due_at}
        for user in (self.expert, self.lead):
            response = self.post("extend_contribution_approval", user, **data)
            self.assertEqual(response.status_code, 403)
        response = self.post("extend_contribution_approval", self.manager, **data)
        self.assertEqual(response.status_code, 200, response.data)
        approval.refresh_from_db()
        self.assertEqual(approval.due_at, due_at)
        response = self.post(
            "extend_contribution_approval",
            self.manager,
            approval_uuid=approval.uuid.hex,
            due_at=timezone.now() - timedelta(days=1),
        )
        self.assertEqual(response.status_code, 400)


@override_settings(task_always_eager=True)
class OverrideTest(ApprovalMixin, test.APITestCase):
    def test_the_managers_complete_without_the_approvals(self):
        self.reach_consensus()
        self.write()
        response = self.finish(gate_override_reason="The expert is ill.")
        self.assertEqual(response.status_code, 200, response.data)
        instance = self.instance()
        self.assertEqual(instance.status, COMPLETED)
        self.assertEqual(instance.gate_override_reason, "The expert is ill.")
        self.assertEqual(
            instance.gate_override_detail, "0 of 1 required approvals given"
        )
        self.assertEqual(self.statuses(), {self.expert.pk: Approvals.SUPERSEDED})
        event = Event.objects.get(event_type=EventType.PROPOSAL_STEP_GATE_OVERRIDDEN)
        self.assertIn("The expert is ill.", event.message)

    def test_reopening_the_step_forgets_the_reason(self):
        self.consensus.transition_mode = TransitionModes.MANUAL
        self.consensus.save()
        self.reach_consensus()
        self.write()
        self.finish(gate_override_reason="The expert is ill.")
        response = self.post(
            "reopen_contribution",
            self.manager,
            contribution_uuid=self.report.uuid.hex,
            message="The expert is back.",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.write()
        self.assertTrue(self.approve(self.expert).data["step_completed"])
        instance = self.instance()
        self.assertEqual(instance.gate_override_reason, "")
        self.assertEqual(instance.gate_override_detail, "")

    def test_only_the_managers_may(self):
        self.consensus.completer = ResponsibleRoles.PROPOSAL_ROLE
        self.consensus.completer_proposal_role = self.role
        self.consensus.save()
        self.reach_consensus()
        self.write()
        response = self.finish(self.lead, gate_override_reason="I agree with myself.")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.instance().status, ACTIVE)

    def test_an_unwritten_report_is_not_passed_over(self):
        self.reach_consensus()
        response = self.finish(gate_override_reason="Never mind.")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.instance().status, ACTIVE)

    def test_too_few_reviews(self):
        NotificationFactory(key="proposal.workflow_step_event")
        self.submit()
        self.complete("eligible")
        self.review(self.lead)
        late = self.review(self.expert, States.IN_REVIEW)
        response = self.finish(step=self.evaluation, outcome="reviewed")
        self.assertEqual(response.status_code, 400)
        mail.outbox = []
        response = self.finish(
            step=self.evaluation,
            outcome="reviewed",
            gate_override_reason="No third expert was found.",
        )
        self.assertEqual(response.status_code, 200, response.data)
        late.refresh_from_db()
        self.assertEqual(late.state, States.REJECTED)
        self.assertEqual(late.rejection_cause, ReviewRejectionCauses.STEP_COMPLETED)
        instance = self.instance(self.evaluation)
        self.assertIn("1 of 2 required", instance.gate_override_detail)
        self.assertEqual(
            [m.to for m in mail.outbox if "without your review" in m.subject],
            [[self.expert.email]],
        )

    def test_a_score_below_the_threshold_still_holds(self):
        self.evaluation.min_score_threshold = 5
        self.evaluation.save()
        self.submit()
        self.complete("eligible")
        self.review(self.lead)
        response = self.finish(
            step=self.evaluation, outcome="reviewed", gate_override_reason="Go on."
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(self.instance(self.evaluation).status, ACTIVE)

    def test_the_reason_is_ignored_when_nothing_is_missing(self):
        self.submit()
        self.complete("eligible")
        self.review(self.lead)
        self.review(self.expert)
        response = self.finish(
            step=self.evaluation, outcome="reviewed", gate_override_reason="Just so."
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.instance(self.evaluation).gate_override_reason, "")

    def test_who_reads_it(self):
        self.reach_consensus()
        self.write()

        self.assertIn("0 of 1", self.consensus_row(self.manager)["override_needed"])
        for user in (self.lead, self.expert, self.fixture.proposal_creator):
            self.assertIsNone(self.consensus_row(user)["override_needed"])
        self.finish(gate_override_reason="The expert is ill.")
        self.assertEqual(
            self.consensus_row(self.manager)["gate_override_reason"],
            "The expert is ill.",
        )
        for user in (self.lead, self.expert, self.fixture.proposal_creator):
            self.assertNotIn("The expert is ill.", str(self.consensus_row(user)))

    def test_who_is_told_that_nothing_is_submitted(self):
        self.reach_consensus()

        self.assertTrue(self.consensus_row(self.manager)["nothing_submitted"])
        self.assertIsNone(self.consensus_row(self.manager)["override_needed"])
        for user in (self.lead, self.expert, self.fixture.proposal_creator):
            with self.subTest(user=user.username):
                self.assertFalse(self.consensus_row(user)["nothing_submitted"])
        response = self.finish(gate_override_reason="Go on.")
        self.assertEqual(response.status_code, 400)

        self.write()
        self.assertFalse(self.consensus_row(self.manager)["nothing_submitted"])
        self.assertIn("0 of 1", self.consensus_row(self.manager)["override_needed"])

    def test_whoever_completes_the_step_is_told_that_nothing_is_submitted(self):
        self.consensus.completer = ResponsibleRoles.PROPOSAL_ROLE
        self.consensus.completer_proposal_role = self.role
        self.consensus.save()
        self.reach_consensus()
        self.assertTrue(self.consensus_row(self.lead)["nothing_submitted"])
        self.assertIsNone(self.consensus_row(self.lead)["override_needed"])
        self.assertFalse(self.consensus_row(self.expert)["nothing_submitted"])

    def test_for_selected_proposals(self):
        self.submit()
        self.complete("eligible")
        self.review(self.lead)
        self.client.force_authenticate(self.manager)
        url = factories.RoundFactory.get_url(
            self.call, self.proposal.round, "complete_workflow_step_for_selection"
        )
        data = {
            "step": "expert-evaluation",
            "outcome": "reviewed",
            "proposal_uuids": [self.proposal.uuid.hex],
        }
        response = self.client.post(url, data, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["refused_count"], 1, response.data)
        response = self.client.post(
            url, {**data, "gate_override_reason": "Deadline."}, format="json"
        )
        self.assertEqual(response.data["decided_count"], 1, response.data)
        self.assertEqual(
            self.instance(self.evaluation).gate_override_reason, "Deadline."
        )


class ConfigurationTest(ApprovalMixin, test.APITestCase):
    def patch(self, **data):
        self.client.force_authenticate(self.fixture.staff)
        return self.client.patch(
            factories.CallWorkflowStepFactory.get_url(self.call, self.consensus),
            data,
            format="json",
        )

    def test_only_an_input_step_approves(self):
        response = self.patch(input_steps=[])
        self.assertEqual(response.status_code, 400)
        self.assertIn("approved_by_step", response.data)
        response = self.patch(input_steps=[], approved_by_step=None)
        self.assertEqual(response.status_code, 200, response.data)
        response = self.patch(approved_by_step=self.evaluation.uuid.hex)
        self.assertEqual(response.status_code, 400)
        response = self.patch(
            approved_by_step=self.evaluation.uuid.hex,
            input_steps=[self.evaluation.uuid.hex],
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["approved_by_step_name"], "Expert evaluation")

    def test_one_contribution_only(self):
        response = self.patch(max_contributions=2)
        self.assertEqual(response.status_code, 400)
        self.assertIn("approved_by_step", response.data)

    def test_fixed_while_a_proposal_stands_on_it(self):
        self.reach_consensus()
        self.assertEqual(self.patch(approved_by_step=None).status_code, 400)

    def assert_own_step(self, call):
        consensus = call.workflow_steps.get(key="consensus-report")
        self.assertEqual(consensus.approved_by_step.key, "expert-evaluation")
        self.assertEqual(consensus.approved_by_step.call, call)

    def test_a_copied_call_names_its_own_step(self):
        self.assert_own_step(
            utils.duplicate_call(self.call, "Copy", self.fixture.staff)
        )

    def test_an_imported_call_names_its_own_step(self):
        document, _ = call_transfer.export_call(self.call)
        call, _, _ = call_transfer.import_call(
            document, self.call.manager, self.fixture.staff
        )
        self.assert_own_step(call)

    def test_the_input_step_can_be_deleted(self):
        self.evaluation.delete()
        self.consensus.refresh_from_db()
        self.assertIsNone(self.consensus.approved_by_step)


@override_settings(task_always_eager=True)
class ApprovalNamesTest(ApprovalMixin, test.APITestCase):
    def test_a_member_of_the_applicant_team_never_approves(self):
        self.reach_consensus(self.lead, self.expert, self.third)
        self.write()
        self.proposal.add_user(self.expert, ProposalRole.MEMBER)
        self.assertIn(self.approve(self.expert).status_code, (400, 404))
        self.assertNotIn(
            self.expert.pk,
            contribution_approvals.approver_slots(
                contribution_approvals.approving_instance(self.instance()),
                self.report,
            ),
        )
