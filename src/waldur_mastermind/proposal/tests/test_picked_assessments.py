"""Members of an offering's team assess it beside its own assessment, and
whoever completes the step picks the one that stands."""

from datetime import timedelta
from unittest import mock

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status

from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import OfferingRole, ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    contribution_deadlines,
    contributions,
    handlers,
    models,
    my_tasks,
    proposal_pdf,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ContributionOutcomes,
    NotificationRuleTriggers,
    ProposalStates,
    ResponsibleRoles,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)

ACCEPTED = ContributionOutcomes.ACCEPTED
REJECTED = ContributionOutcomes.REJECTED


class PickedAssessmentBase(PerOfferingAssessmentBase):
    def setUp(self):
        super().setUp()
        self.call_step.allows_additional_assessments = True
        self.call_step.save()
        self.instance.call_step.refresh_from_db()
        self.colleague = structure_factories.UserFactory()
        self.offering_a.add_user(self.colleague, OfferingRole.MANAGER)

    def _slot(self, requested_offering):
        return self.instance.contributions.get(
            requested_offering=requested_offering, is_additional=False
        )

    def _post(self, user, action, contribution, **data):
        self.client.force_authenticate(user)
        return self.client.post(
            self._url(action),
            {"contribution_uuid": contribution.uuid.hex, **data},
            format="json",
        )

    def _add(self, user=None):
        return self._post(
            user or self.colleague, "add_assessment", self._slot(self.requested_a)
        )

    def _pick(self, user, contribution):
        return self._post(user, "pick_assessment", contribution)

    def _assess(self, user, contribution, outcome):
        self.assertEqual(self._answer(user, contribution).status_code, 200)
        response = self._submit(user, contribution, outcome)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        contribution.refresh_from_db()
        return contribution

    def _assess_additionally(self, outcome=REJECTED, user=None):
        user = user or self.colleague
        response = self._add(user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        extra = models.StepContribution.objects.get(uuid=response.data["uuid"])
        return self._assess(user, extra, outcome)

    def _disagree(self):
        """The offering's own assessment accepts it, a further one rejects."""
        extra = self._assess_additionally(REJECTED)
        own = self._assess(self.manager_a, self._slot(self.requested_a), ACCEPTED)
        return own, extra

    def _record_conflict(self, user):
        return factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=user),
            proposal=self.proposal,
            call=self.fixture.call,
        )

    def _reopen(self, contribution, **kwargs):
        with transaction.atomic():
            workflow_service.reopen_contribution(
                self.proposal,
                self.instance,
                contribution,
                self.call_manager,
                "Check it",
                **kwargs,
            )
        contribution.refresh_from_db()

    def _step_status(self):
        self.instance.refresh_from_db()
        return self.instance.status


class AddAssessmentTest(PickedAssessmentBase):
    def test_a_team_member_adds_one_that_only_they_write(self):
        response = self._add()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertTrue(response.data["is_additional"])
        self.assertTrue(response.data["can_fill"])
        extra = models.StepContribution.objects.get(uuid=response.data["uuid"])
        self.assertEqual(extra.contributor, self.colleague)
        self.assertEqual(extra.due_at, self.instance.deadline)
        self.assertEqual(
            self._answer(self.manager_a, extra).status_code, status.HTTP_403_FORBIDDEN
        )
        # Still being written, it is not the team's to read either.
        self.assertFalse(contributions.user_can_read(self.manager_a, extra))

    def test_one_each(self):
        self._add()
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._add(self.manager_a).status_code, 201)

    def test_not_by_who_wrote_the_offerings_own(self):
        self._assess(self.manager_a, self._slot(self.requested_a), ACCEPTED)
        self.assertEqual(
            self._add(self.manager_a).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_off_by_default(self):
        self.assertFalse(models.CallWorkflowStep().allows_additional_assessments)
        models.CallWorkflowStep.objects.filter(pk=self.call_step.pk).update(
            allows_additional_assessments=False
        )
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)

    def test_not_from_outside_the_offerings_team(self):
        for user in (self.manager_b, structure_factories.UserFactory()):
            with self.subTest(user=user):
                self.assertEqual(self._add(user).status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(
            self._add(self.call_manager).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_not_by_an_applicant_on_the_offerings_team(self):
        self.proposal.add_user(self.colleague, ProposalRole.MEMBER)
        self.assertIn(self._add().status_code, (403, 404))
        self.assertFalse(self.instance.contributions.filter(is_additional=True))

    def test_not_once_the_step_is_over(self):
        models.ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            status=WorkflowStepInstanceStatuses.COMPLETED
        )
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)

    def test_not_of_an_offering_taken_out_of_the_work(self):
        self._post(
            self.call_manager, "decline_contribution", self._slot(self.requested_a)
        )
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)

    def test_not_written_any_more_with_a_conflict_of_interest(self):
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        self._record_conflict(self.colleague)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.WITHDRAWN)
        # Nor were it still open.
        models.StepContribution.objects.filter(pk=extra.pk).update(
            status=StepContributionStatuses.PENDING
        )
        self.assertIn(self._answer(self.colleague, extra).status_code, (403, 404))
        self.assertIn(
            self._submit(self.colleague, extra, ACCEPTED).status_code, (403, 404)
        )
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)

    def test_its_author_takes_it_back_and_writes_it_after_all(self):
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        response = self._post(self.colleague, "decline_contribution", extra)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.DECLINED)

        self.assertEqual(self._add().data["uuid"], extra.uuid.hex)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.PENDING)

    def test_one_closed_with_the_step_is_written_once_it_is_active_again(self):
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        for closed in (
            StepContributionStatuses.WITHDRAWN,
            StepContributionStatuses.EXPIRED,
        ):
            with self.subTest(status=closed):
                models.StepContribution.objects.filter(pk=extra.pk).update(
                    status=closed, lapsed_at=timezone.now(), sent_notifications=["x"]
                )
                self.assertEqual(self._add().status_code, status.HTTP_201_CREATED)
                extra.refresh_from_db()
                self.assertEqual(extra.status, StepContributionStatuses.PENDING)
                self.assertIsNone(extra.lapsed_at)
                self.assertEqual(extra.sent_notifications, [])

    def test_not_past_the_steps_deadline(self):
        models.ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            deadline=timezone.now() - timedelta(hours=1)
        )
        self.assertEqual(self._add().status_code, status.HTTP_403_FORBIDDEN)

    def test_the_list_offers_it_to_the_team_only(self):
        def offered(user):
            self.client.force_authenticate(user)
            return [
                row["uuid"]
                for row in self.client.get(self._url("contributions")).data
                if row["can_add_assessment"]
            ]

        own = self._slot(self.requested_a).uuid.hex
        self.assertEqual(offered(self.colleague), [own])
        self.assertEqual(offered(self.call_manager), [])
        self._add()
        self.assertEqual(offered(self.colleague), [])

    def test_the_setting_needs_a_step_split_per_offering(self):
        self.call_step.per_requested_offering = False
        with self.assertRaises(ValidationError) as raised:
            self.call_step.clean()
        self.assertIn("allows_additional_assessments", raised.exception.message_dict)


class PickAssessmentTest(PickedAssessmentBase):
    def test_a_sole_one_stands_on_its_own(self):
        self._assess(self.manager_a, self._slot(self.requested_a), ACCEPTED)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)

    def test_the_step_waits_for_the_pick_and_completes_on_it(self):
        for picks_extra, outcome in (
            (False, WorkflowStepOutcomes.FEASIBLE),
            (True, WorkflowStepOutcomes.INFEASIBLE),
        ):
            with self.subTest(outcome=outcome), transaction.atomic():
                own, extra = self._disagree()
                self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
                self.assertEqual(
                    self._step_status(), WorkflowStepInstanceStatuses.ACTIVE
                )
                chosen = extra if picks_extra else own
                response = self._pick(self.manager_a, chosen)
                self.assertEqual(response.status_code, 200, response.data)
                self.assertTrue(response.data["step_completed"])
                self.assertTrue(response.data["contribution"]["is_picked"])
                self.instance.refresh_from_db()
                self.assertEqual(self.instance.outcome, outcome)
                chosen.refresh_from_db()
                self.assertEqual(chosen.picked_by, self.manager_a)
                self.assertIsNotNone(chosen.picked_at)
                transaction.set_rollback(True)
            self.instance.refresh_from_db()

    def test_the_completer_cannot_skip_the_pick_but_can_decline(self):
        self._disagree()
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        with self.assertRaisesMessage(ValueError, "pick the one that stands"):
            workflow_service.enforce_completion_gates(
                self.proposal, self.instance, WorkflowStepOutcomes.FEASIBLE
            )
        workflow_service._enforce_step_gates(
            self.proposal,
            self.instance,
            WorkflowStepOutcomes.DECLINED,
            self.instance.call_step,
        )

    def test_the_proposal_is_rejected_at_the_step_without_a_pick(self):
        self._disagree()
        self.client.force_authenticate(self.call_manager)
        response = self.client.post(
            self._url("reject_workflow_step"),
            {"step_uuid": self.instance.uuid.hex, "reason": "Not now"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.state, ProposalStates.REJECTED)

    def test_one_of_a_person_found_conflicted_neither_stands_nor_is_picked(self):
        own, extra = self._disagree()
        self._pick(self.manager_a, extra)
        self._record_conflict(self.colleague)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.WITHDRAWN)
        self.assertFalse(extra.is_picked)
        self.assertEqual(
            list(contributions.counted_contributions(self.instance)), [own]
        )

    def test_a_completer_on_a_rival_offerings_team_reads_and_picks_none(self):
        _, extra = self._disagree()
        self.instance.call_step.completer = ResponsibleRoles.PANEL_MEMBER
        with mock.patch.object(
            contributions.proposal_permissions, "user_completes_step", return_value=True
        ):
            for user, picks in (
                (self.manager_a, True),
                (self.manager_b, False),
                (structure_factories.UserFactory(), True),
            ):
                access = contributions.Access(user)
                extra.proposal_step = self.instance
                with self.subTest(picks=picks):
                    self.assertEqual(access.picks_for(extra), picks)
                    self.assertEqual(access.can_read(extra), picks)

    def test_who_picks(self):
        own, extra = self._disagree()
        # Another offering's manager neither reads nor picks it.
        self.assertEqual(self._pick(self.manager_b, extra).status_code, 404)
        self.assertEqual(self._pick(self.proposal.created_by, extra).status_code, 404)
        self.assertEqual(self._pick(self.call_manager, extra).status_code, 200)
        # Changed, there is still one.
        self.assertEqual(self._pick(self.manager_a, own).status_code, 200)
        self.assertEqual(self.instance.contributions.get(is_picked=True), own)

    def test_the_team_does_not_pick_where_others_complete_the_step(self):
        self.call_step.completer = ResponsibleRoles.CALL_MANAGER
        self.call_step.save()
        own, extra = self._disagree()
        self.assertEqual(self._pick(self.manager_a, own).status_code, 403)
        self.assertEqual(self._pick(self.manager_a, extra).status_code, 404)
        self.assertEqual(self._pick(self.call_manager, extra).status_code, 200)

    def test_only_a_submitted_one_among_several_is_picked(self):
        own = self._assess(self.manager_a, self._slot(self.requested_a), ACCEPTED)
        self.assertEqual(self._pick(self.manager_a, own).status_code, 400)
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        self.assertEqual(self._pick(self.call_manager, extra).status_code, 400)

    def test_one_pick_per_offering(self):
        own, extra = self._disagree()
        models.StepContribution.objects.filter(pk=own.pk).update(is_picked=True)
        with self.assertRaises(IntegrityError), transaction.atomic():
            models.StepContribution.objects.filter(pk=extra.pk).update(is_picked=True)

    def test_another_assessment_clears_the_pick(self):
        own, _ = self._disagree()
        self._pick(self.manager_a, own)
        third = structure_factories.UserFactory()
        self.offering_a.add_user(third, OfferingRole.MANAGER)
        self._assess_additionally(ACCEPTED, third)
        self.assertFalse(self.instance.contributions.filter(is_picked=True).exists())
        self.assertEqual(
            contributions.offerings_awaiting_pick(self.instance), {self.requested_a.pk}
        )

    def test_reopening_the_picked_one_clears_the_pick_and_holds_the_step(self):
        _, extra = self._disagree()
        self._pick(self.manager_a, extra)
        extra.refresh_from_db()
        with transaction.atomic():
            workflow_service.reopen_contribution(
                self.proposal, self.instance, extra, self.call_manager, "Check it"
            )
        extra.refresh_from_db()
        self.assertFalse(extra.is_picked)
        self.assertIsNone(extra.picked_by)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.ACTIVE)
        # Nor does the completer pass over it with the one it was picked over.
        self.assertEqual(contributions.open_offering_slots(self.instance), 1)
        self.assertFalse(
            workflow_service.is_ready_to_complete(self.call_manager, self.instance)
        )
        with self.assertRaisesMessage(ValueError, "still to be assessed"):
            workflow_service.enforce_completion_gates(
                self.proposal, self.instance, WorkflowStepOutcomes.FEASIBLE
            )

    def test_the_picked_one_revised_after_its_step_is_not_taken_out(self):
        _, extra = self._disagree()
        models.StepContribution.objects.filter(pk=extra.pk).update(
            is_picked=True, status=StepContributionStatuses.PENDING
        )
        for user in (self.colleague, self.call_manager):
            with self.subTest(user=user):
                response = self._post(user, "decline_contribution", extra)
                self.assertEqual(response.status_code, 400, response.data)

    def test_nor_is_a_sole_one_the_step_was_decided_on(self):
        extra = self._assess_additionally(REJECTED)
        self._post(
            self.call_manager, "decline_contribution", self._slot(self.requested_a)
        )
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)
        with mock.patch.object(
            workflow_service, "may_reopen_step_work", return_value=False
        ):
            self._reopen(extra)
        for user in (self.colleague, self.call_manager):
            with self.subTest(user=user):
                response = self._post(user, "decline_contribution", extra)
                self.assertEqual(response.status_code, 400, response.data)

    def test_time_given_to_a_reopened_one_holds_the_step(self):
        now = timezone.now()
        _, extra = self._disagree()
        self._pick(self.manager_a, extra)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.instance.refresh_from_db()
        models.ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            status=WorkflowStepInstanceStatuses.ACTIVE,
            deadline=now + timedelta(days=1),
        )
        self.instance.refresh_from_db()
        due_at = now + timedelta(days=7)
        extra.refresh_from_db()
        self._reopen(extra, due_at=due_at)
        self.assertEqual(
            contribution_deadlines.effective_deadline(self.instance), due_at
        )
        self.assertTrue(contribution_deadlines.extends_step(extra))
        self.assertIsNone(
            contribution_deadlines.extension_refusal(
                self.proposal, extra, now + timedelta(days=9)
            )
        )
        # Nobody is asked to complete the step meanwhile.
        self.assertEqual(self._details(self.manager_b), [])
        # In again, there is time left to pick.
        self._assess(self.colleague, extra, REJECTED)
        self.assertEqual(
            contribution_deadlines.effective_deadline(self.instance), due_at
        )

    def _stand_in(self, outcome=REJECTED):
        """The offering's own slot withdrawn, a further assessment in for it."""
        extra = self._assess_additionally(outcome)
        self._post(
            self.call_manager, "decline_contribution", self._slot(self.requested_a)
        )
        self.assertTrue(contributions.stands(extra))
        return extra

    def test_an_offering_is_not_left_unassessed_by_a_conflict(self):
        extra = self._stand_in()
        self._record_conflict(self.colleague)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.WITHDRAWN)
        own = self._slot(self.requested_a)
        self.assertEqual(own.status, StepContributionStatuses.PENDING)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.ACTIVE)
        self._assess(self.manager_a, own, ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)

    def test_nor_by_its_author_taking_back_a_reopened_one(self):
        extra = self._stand_in()
        self._reopen(extra)
        response = self._post(self.colleague, "decline_contribution", extra)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._slot(self.requested_a).status, StepContributionStatuses.PENDING
        )

    def test_the_call_managers_may_take_the_offering_out(self):
        extra = self._stand_in()
        self._reopen(extra)
        response = self._post(self.call_manager, "decline_contribution", extra)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._slot(self.requested_a).status, StepContributionStatuses.WITHDRAWN
        )

    def test_one_never_submitted_does_not_bring_the_offering_back(self):
        self._add()
        extra = self.instance.contributions.get(is_additional=True)
        self._post(
            self.call_manager, "decline_contribution", self._slot(self.requested_a)
        )
        self._post(self.colleague, "decline_contribution", extra)
        self.assertEqual(
            self._slot(self.requested_a).status, StepContributionStatuses.WITHDRAWN
        )

    def test_a_conflict_found_after_the_step_counts_once_it_is_active_again(self):
        own, extra = self._disagree()
        self._pick(self.manager_a, extra)
        with mock.patch.object(
            workflow_service, "may_reopen_step_work", return_value=True
        ):
            b = self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
            self.assertEqual(
                self._step_status(), WorkflowStepInstanceStatuses.COMPLETED
            )
            self._record_conflict(self.colleague)
            extra.refresh_from_db()
            # What the step was decided on stays while it is over.
            self.assertTrue(extra.is_picked)
            self._reopen(b)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.ACTIVE)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.WITHDRAWN)
        self.assertFalse(extra.is_picked)
        self.assertTrue(contributions.stands(own))

    def _picked_then_conflicted(self):
        own, extra = self._disagree()
        self._pick(self.manager_a, extra)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)
        self._record_conflict(self.colleague)
        extra.refresh_from_db()
        return own, extra

    def test_the_call_managers_take_a_conflicted_verdict_off_a_completed_step(self):
        own, extra = self._picked_then_conflicted()
        with mock.patch.object(
            workflow_service, "may_reopen_step_work", return_value=True
        ):
            self._reopen(extra)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.ACTIVE)
        self.assertFalse(extra.is_picked)
        # Nobody asks its author for it, nor may they write it.
        ((users, *_),) = tasks._change_request_audiences(
            extra.change_requests.get(),
            NotificationRuleTriggers.CONTRIBUTION_REOPENED,
        )
        self.assertFalse(users.exists())
        with mock.patch.object(contributions.Access, "oversees", return_value=True):
            self.assertFalse(contributions.Access(self.colleague).can_fill(extra))
        response = self._post(self.call_manager, "decline_contribution", extra)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(contributions.stands(own))
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)

    def test_a_conflicted_author_is_not_asked_to_revise_after_the_step(self):
        _, extra = self._picked_then_conflicted()
        with (
            mock.patch.object(
                workflow_service, "may_reopen_step_work", return_value=False
            ),
            self.assertRaisesMessage(
                workflow_service.ChangeRequestError, "conflict of interest"
            ),
        ):
            self._reopen(extra)

    def test_the_offering_is_assessed_anew_once_its_author_left(self):
        extra = self._stand_in()
        self._reopen(extra)
        self.offering_a.remove_user(self.colleague, OfferingRole.MANAGER)
        response = self._post(self.call_manager, "decline_contribution", extra)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(
            self._slot(self.requested_a).status, StepContributionStatuses.PENDING
        )

    def test_an_own_slot_asked_for_past_the_deadline_gets_time(self):
        self._stand_in()
        now = timezone.now()
        models.ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            started_at=now - timedelta(days=8), deadline=now - timedelta(days=1)
        )
        # The step waits past its deadline for the other offering.
        self.instance.contributions.filter(requested_offering=self.requested_b).update(
            due_at=now + timedelta(days=2), extended_at=now
        )
        self._record_conflict(self.colleague)
        own = self._slot(self.requested_a)
        self.assertEqual(own.status, StepContributionStatuses.PENDING)
        self.assertGreater(own.due_at, now)
        self.instance.refresh_from_db()
        self.assertTrue(
            contribution_deadlines.step_waits_past_deadline(
                self.instance, own.due_at - timedelta(minutes=1)
            )
        )
        self.assertFalse(
            self.instance.contributions.filter(
                contribution_deadlines._open_past_due(timezone.now())
            ).exists()
        )

    def test_the_applicant_does_not_add_who_assesses_their_proposal(self):
        self._disagree()
        for user, refused in (
            (self.colleague, True),
            (self.manager_b, True),
            (structure_factories.UserFactory(), False),
        ):
            with self.subTest(refused=refused):
                self.assertEqual(
                    handlers._evaluates_proposal(user, self.proposal), refused
                )

    def test_nor_who_is_to_assess_it_once_the_step_starts(self):
        self.instance.contributions.all().delete()
        self.assertTrue(handlers._evaluates_proposal(self.manager_b, self.proposal))
        self.call_step.per_requested_offering = False
        models.CallWorkflowStep.objects.filter(pk=self.call_step.pk).update(
            per_requested_offering=False
        )
        self.assertFalse(handlers._evaluates_proposal(self.manager_b, self.proposal))

    def test_joining_the_applicant_team_settles_the_step(self):
        own, extra = self._disagree()
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.ACTIVE)
        self.proposal.add_user(self.colleague, ProposalRole.MEMBER)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.WITHDRAWN)
        # The one left stands by itself: nothing is waited for. Decided by the
        # assessments, not by whoever changed the team.
        self.assertEqual(self._step_status(), WorkflowStepInstanceStatuses.COMPLETED)
        self.assertEqual(self.instance.completed_by, self.manager_b)

    def test_neither_of_two_revised_at_once_is_taken_out(self):
        own, extra = self._disagree()
        self._pick(self.manager_a, own)
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        # As imported: the step completed without a pick.
        models.StepContribution.objects.filter(pk=own.pk).update(is_picked=False)
        self._step_status()
        with mock.patch.object(
            workflow_service, "may_reopen_step_work", return_value=False
        ):
            own.refresh_from_db()
            self._reopen(own)
            self._reopen(extra)
        response = self._post(self.call_manager, "decline_contribution", own)
        self.assertEqual(response.status_code, 400, response.data)

    def test_the_call_managers_do_not_write_it_for_its_author(self):
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        self.assertEqual(
            self._answer(self.call_manager, extra).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertFalse(contributions.Access(self.call_manager).can_fill(extra))

    def test_written_again_it_starts_without_its_old_verdict(self):
        _, extra = self._disagree()
        conflict = self._record_conflict(self.colleague)
        conflict.delete()
        response = self._add()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.PENDING)
        self.assertEqual(extra.outcome, "")
        self.assertIsNone(extra.submitted_at)

    def test_one_taken_out_gives_no_verdict_in_the_exports(self):
        table = proposal_pdf._assessments(
            [
                {
                    "offering_name": "GPU",
                    "status": StepContributionStatuses.WITHDRAWN,
                    "outcome": REJECTED,
                }
            ]
        )
        self.assertNotIn(proposal_pdf._label("outcome", REJECTED), str(table))
        self.assertIn(
            proposal_pdf._label("contribution", StepContributionStatuses.WITHDRAWN),
            str(table),
        )

    def test_a_rival_offerings_team_is_not_asked_to_pick(self):
        self._disagree()
        for user, asked in ((self.manager_a, True), (self.manager_b, False)):
            with self.subTest(asked=asked):
                standing = mock.Mock(
                    managed_offering_ids=set(
                        contributions.offering_ids_managed_by(user)
                    )
                )
                work = mock.Mock(
                    standing=standing,
                    slots=list(self.instance.contributions.all()),
                )
                work.manages_proposal_workflow.return_value = False
                work.call_step.completer = ResponsibleRoles.PANEL_MEMBER
                picks = my_tasks.StepWork._picks_for(work, self.offering_a.pk)
                self.assertEqual(picks, asked)

    def test_each_reader_is_told_whether_what_they_read_stands(self):
        own, extra = self._disagree()
        self.call_step.completer = ResponsibleRoles.CALL_MANAGER
        self.call_step.save()

        def stands(user, action="contributions"):
            self.client.force_authenticate(user)
            rows = self.client.get(self._url(action)).data
            return {
                (row.get("uuid") or row.get("contribution_uuid")): row["stands"]
                for row in rows
                if row["requested_offering_uuid"] == self.requested_a.uuid.hex
            }

        self.assertEqual(
            stands(self.call_manager), {own.uuid.hex: True, extra.uuid.hex: False}
        )
        self._pick(self.call_manager, extra)
        for action in ("contributions", "offering_assessments"):
            with self.subTest(action=action):
                self.assertEqual(
                    stands(self.call_manager, action),
                    {own.uuid.hex: False, extra.uuid.hex: True},
                )
                # The team does not read the other, only that theirs does not.
                self.assertEqual(stands(self.manager_a, action), {own.uuid.hex: False})

    def test_what_the_pick_decides(self):
        self.call_step.collects_recommended_amounts = True
        self.call_step.save()
        own, extra = self._disagree()
        self.instance.contributions.update(recommended_limits={"cpu": 5})
        self._pick(self.manager_a, extra)
        self.assertEqual(
            list(contributions.counted_contributions(self.instance)), [extra]
        )
        found = contributions.recommendations(
            contributions.Access(self.call_manager), [self.proposal.pk]
        )
        self.assertEqual(found[self.proposal.pk][self.requested_a.pk], extra)

    def test_an_additional_one_stands_once_the_own_slot_is_withdrawn(self):
        extra = self._assess_additionally(REJECTED)
        own = self._slot(self.requested_a)
        self.assertEqual(contributions.counted_contributions(self.instance).count(), 0)
        self._post(self.call_manager, "decline_contribution", own)
        self.assertEqual(
            list(contributions.counted_contributions(self.instance)), [extra]
        )
        # Two offerings are asked, the other's still open.
        counts = contributions.step_counts(self.instance)
        self.assertEqual((counts["submitted"], counts["accepted"]), (1, 1))
        self.assertEqual(counts["expected"], 2)

    def test_a_step_completed_before_asks_for_none(self):
        own, _ = self._disagree()
        self.instance.status = WorkflowStepInstanceStatuses.COMPLETED
        self.instance.save()
        self.assertEqual(contributions.offerings_awaiting_pick(self.instance), set())
        self.assertEqual(self._pick(self.call_manager, own).status_code, 400)
        self.assertEqual(
            list(contributions.counted_contributions(self.instance)), [own]
        )

    def test_the_pick_is_logged_with_who_made_it(self):
        _, extra = self._disagree()
        self._pick(self.manager_a, extra)
        event = Event.objects.get(event_type=EventType.PROPOSAL_ASSESSMENT_PICKED)
        self.assertIn(self.offering_a.name, event.message)
        self.assertEqual(event.context["contribution_uuid"], extra.uuid.hex)
        self.assertEqual(event.context["user_uuid"], self.manager_a.uuid.hex)

    def test_the_list_says_who_picks_and_who_picked(self):
        own, extra = self._disagree()

        def row(user, contribution):
            self.client.force_authenticate(user)
            rows = self.client.get(self._url("contributions")).data
            return {r["uuid"]: r for r in rows}[contribution.uuid.hex]

        for user in (self.manager_a, self.call_manager):
            with self.subTest(user=user):
                self.assertTrue(row(user, own)["can_pick"])
                self.assertTrue(row(user, extra)["can_pick"])
        self._pick(self.manager_a, extra)
        shown = row(self.call_manager, extra)
        self.assertTrue(shown["is_picked"])
        self.assertFalse(shown["can_pick"])
        self.assertEqual(shown["picked_by_full_name"], self.manager_a.full_name)

    def _details(self, user):
        key = f"step:{self.instance.uuid.hex}"
        return [task.detail for task in my_tasks.tasks_of(user) if task.key == key]

    def test_the_steps_of_a_proposal_are_asked_for_at_once(self):
        own, extra = self._disagree()
        other = self.proposal.workflow_step_instances.exclude(
            pk=self.instance.pk
        ).first()
        elsewhere = models.StepContribution.objects.create(
            proposal_step=other, requested_offering=self.requested_a
        )
        access = contributions.Access(self.call_manager)
        with self.assertNumQueries(1):
            here = access.assessments(self.instance)
            there = access.assessments(other)
        self.assertLessEqual({own.pk, extra.pk}, {row["id"] for row in here})
        self.assertNotIn(elsewhere.pk, {row["id"] for row in here})
        self.assertEqual([row["id"] for row in there], [elsewhere.pk])

    def test_the_task_asks_whoever_picks(self):
        self._disagree()
        wanted = f"Pick the assessment that stands: {self.offering_a.name}"
        self.assertEqual(self._details(self.manager_a), [wanted])
        self.assertEqual(self._details(self.manager_b), [])
        self._assess(self.manager_b, self._slot(self.requested_b), ACCEPTED)
        # Theirs is in: the step waits for the other team.
        self.assertEqual(self._details(self.manager_b), [])
        self.assertIn(
            self.offering_a.name,
            contributions.why_step_waits(self.instance, reads_as_manager=True) or "",
        )

    def test_the_pdf_names_the_one_that_stands(self):
        item = {"offering_name": "GPU", "is_additional": True, "is_picked": True}
        self.assertEqual(
            proposal_pdf._assessed_offering(item),
            "GPU (additional assessment), picked as the one that stands",
        )

    def test_a_late_one_is_due_with_its_step(self):
        self.instance.deadline = timezone.now() + timedelta(days=3)
        self.instance.save()
        extra = models.StepContribution.objects.get(uuid=self._add().data["uuid"])
        self.assertEqual(extra.due_at, self.instance.deadline)
