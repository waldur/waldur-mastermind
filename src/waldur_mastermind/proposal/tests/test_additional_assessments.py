"""Several assessments of one requested offering on a per-offering step.

The offering's own slot decides, as when it is the only one, until another is
picked; a further assessment (``StepContribution.is_additional``) is its
author's, and is kept and shown beside it.
"""

from datetime import timedelta
from unittest import mock

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import status

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.fixtures import OfferingRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    contribution_deadlines,
    contributions,
    models,
    my_tasks,
    proposal_pdf,
    provider_calls,
    runs,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    ContributionOutcomes,
    NotificationRuleTriggers,
    ResponsibleRoles,
    StepContributionStatuses,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests.test_step_contributions import (
    PerOfferingAssessmentBase,
)


class AdditionalAssessmentTest(PerOfferingAssessmentBase):
    def setUp(self):
        super().setUp()
        self.colleague = structure_factories.UserFactory()
        self.offering_a.add_user(self.colleague, OfferingRole.MANAGER)

    def _slot(self, requested_offering):
        return self.instance.contributions.get(
            requested_offering=requested_offering, is_additional=False
        )

    def _add(self, outcome=ContributionOutcomes.REJECTED, **kwargs):
        values = {
            "proposal_step": self.instance,
            "requested_offering": self.requested_a,
            "contributor": self.colleague,
            "is_additional": True,
            "status": StepContributionStatuses.SUBMITTED,
            "outcome": outcome,
            "submitted_at": timezone.now(),
            **kwargs,
        }
        return models.StepContribution.objects.create(**values)

    def _accept(self, manager, requested_offering):
        slot = self._slot(requested_offering)
        self._answer(manager, slot)
        response = self._submit(manager, slot, ContributionOutcomes.ACCEPTED)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return slot

    def test_one_per_person_beside_the_offerings_own_slot(self):
        self._add()
        self._add(contributor=structure_factories.UserFactory())
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._add()
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._add(is_additional=False)

    def test_an_additional_rejection_does_not_change_the_outcome(self):
        self._add(ContributionOutcomes.REJECTED)
        self._accept(self.manager_a, self.requested_a)
        self._accept(self.manager_b, self.requested_b)
        self.instance.refresh_from_db()
        self.assertEqual(
            contributions.derive_step_outcome(self.instance),
            WorkflowStepOutcomes.FEASIBLE,
        )

    def test_it_does_not_stand_in_for_the_offerings_own_slot(self):
        self._add(ContributionOutcomes.ACCEPTED)
        self.assertIsNone(contributions.derive_step_outcome(self.instance))
        self.assertEqual(contributions.open_offering_slots(self.instance), 2)
        self.assertEqual(contributions.step_counts(self.instance)["invited"], 2)
        self.assertEqual(contributions.step_counts(self.instance)["submitted"], 0)

    def test_creating_the_slots_again_keeps_both(self):
        extra = self._add()
        contributions.create_contributions(self.instance)
        self.assertEqual(self.instance.contributions.count(), 3)
        self.assertTrue(models.StepContribution.objects.filter(pk=extra.pk).exists())

    def test_its_recommended_amounts_are_not_the_offerings(self):
        self.call_step.collects_recommended_amounts = True
        self.call_step.save()
        slot = self._slot(self.requested_a)
        models.StepContribution.objects.filter(pk=slot.pk).update(
            status=StepContributionStatuses.SUBMITTED, recommended_limits={"cpu": 10}
        )
        self._add(recommended_limits={"cpu": 99})
        found = contributions.recommendations(
            contributions.Access(self.call_manager), [self.proposal.pk]
        )
        self.assertEqual(found[self.proposal.pk][self.requested_a.pk], slot)

    def test_it_does_not_block_an_accepted_extension(self):
        run = models.ProposalRun.objects.create(
            proposal=self.proposal, phase="extension"
        )
        models.ProposalWorkflowStepInstance.objects.filter(pk=self.instance.pk).update(
            run=run
        )
        self._accept_directly(self._slot(self.requested_a), self.manager_a)
        self._add(ContributionOutcomes.REJECTED)
        self.assertEqual(runs.assessed_offering_ids(run), {self.offering_a.pk})

    def _accept_directly(self, slot, user):
        models.StepContribution.objects.filter(pk=slot.pk).update(
            status=StepContributionStatuses.SUBMITTED,
            outcome=ContributionOutcomes.ACCEPTED,
            contributor=user,
        )

    def test_an_open_one_does_not_hold_the_step(self):
        self._add(status=StepContributionStatuses.PENDING, outcome="")
        self.assertEqual(contributions.open_offering_slots(self.instance), 2)
        self._accept(self.manager_a, self.requested_a)
        self._accept(self.manager_b, self.requested_b)
        self.instance.refresh_from_db()
        self.assertEqual(self.instance.status, WorkflowStepInstanceStatuses.COMPLETED)
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.FEASIBLE)

    def test_more_time_for_it_does_not_move_the_step(self):
        now = timezone.now()
        self.instance.deadline = now - timedelta(days=1)
        self.instance.save()
        extra = self._add(
            status=StepContributionStatuses.PENDING,
            outcome="",
            due_at=now + timedelta(days=5),
            extended_at=now,
        )
        self.assertFalse(contribution_deadlines.extends_step(extra))
        self.assertIsNone(contributions.latest_extended_due(self.instance))
        self.assertFalse(contribution_deadlines.step_waits_past_deadline(self.instance))

    def test_it_does_not_reopen_a_completed_step(self):
        extra = self._add()
        self.instance.status = WorkflowStepInstanceStatuses.COMPLETED
        self.instance.outcome = WorkflowStepOutcomes.FEASIBLE
        self.instance.save()
        with (
            mock.patch.object(
                workflow_service, "may_reopen_step_work", return_value=True
            ),
            self.assertRaises(workflow_service.ChangeRequestError),
        ):
            workflow_service.reopen_contribution(
                self.proposal, self.instance, extra, self.call_manager, "Please check"
            )
        self.instance.refresh_from_db()
        extra.refresh_from_db()
        self.assertEqual(self.instance.outcome, WorkflowStepOutcomes.FEASIBLE)
        self.assertEqual(extra.status, StepContributionStatuses.SUBMITTED)

    def test_it_comes_back_with_a_dropped_step_for_an_author_who_may_write_it(self):
        extra = self._add(status=StepContributionStatuses.PENDING, outcome="")
        own = self._slot(self.requested_a)
        for on_the_team, expected in (
            (True, StepContributionStatuses.PENDING),
            (False, StepContributionStatuses.EXPIRED),
        ):
            if not on_the_team:
                self.offering_a.remove_user(self.colleague)
            contributions.lapse_dropped(self.instance)
            contributions.reopen_dropped(self.instance)
            extra.refresh_from_db()
            own.refresh_from_db()
            self.assertEqual(extra.status, expected)
            self.assertEqual(own.status, StepContributionStatuses.PENDING)

    def test_the_pdf_tells_it_from_the_offerings_own(self):
        own = {"offering_name": "HPC", "step_name": "TA", "outcome": "accepted"}
        extra = {**own, "is_additional": True, "contributor_full_name": "Bo Further"}
        self.assertEqual(
            [
                proposal_pdf._contribution_entry(item)["title"]
                for item in (own, extra, {**extra, "contributor_full_name": None})
            ],
            [
                "TA — HPC",
                "TA — HPC (additional assessment by Bo Further)",
                "TA — HPC (additional assessment)",
            ],
        )

    def test_the_pdf_table_marks_it_under_the_offering(self):
        own = {"offering_name": "HPC", "step_name": "TA", "outcome": "accepted"}
        extra = {**own, "is_additional": True, "contributor_full_name": "Bo Further"}
        self.assertEqual(
            [proposal_pdf._assessed_offering_lines(item) for item in (own, extra)],
            [["HPC"], ["HPC", "Additional assessment", "Bo Further"]],
        )

    def test_its_authors_task_is_told_from_the_teams(self):
        self._add(status=StepContributionStatuses.PENDING, outcome="")
        name = self.offering_a.name

        def details(user):
            return sorted(
                task.detail
                for task in my_tasks.tasks_of(user)
                if task.key.startswith("contribution:")
            )

        self.assertEqual(
            details(self.colleague), [name, f"{name} (additional assessment)"]
        )
        self.assertEqual(details(self.manager_a), [name])

    def test_reopening_it_is_mailed_to_its_author_only(self):
        extra = self._add()
        with transaction.atomic():
            workflow_service.reopen_contribution(
                self.proposal, self.instance, extra, self.call_manager, "Please check"
            )
        change_request = models.ProposalChangeRequest.objects.get(contribution=extra)
        ((users, *_),) = tasks._change_request_audiences(
            change_request, NotificationRuleTriggers.CONTRIBUTION_REOPENED
        )
        self.assertEqual(set(users), {self.colleague})

    def test_reopened_it_is_its_authors_alone(self):
        extra = self._add()
        with transaction.atomic():
            workflow_service.reopen_contribution(
                self.proposal, self.instance, extra, self.call_manager, "Please check"
            )
        extra.refresh_from_db()
        self.assertEqual(extra.status, StepContributionStatuses.PENDING)

        self.assertTrue(contributions.user_can_fill(self.colleague, extra))
        self.assertFalse(contributions.user_can_fill(self.manager_a, extra))
        self.assertTrue(contributions.user_can_read(self.call_manager, extra))
        self.assertFalse(contributions.may_delegate(self.call_manager, extra))
        self.assertEqual(contribution_deadlines.holder_ids(extra), {self.colleague.pk})
        self.assertEqual(
            [slot["uuid"] for slot in provider_calls.open_team_slots(self.requested_a)],
            [self._slot(self.requested_a).uuid],
        )
        # The colleague's work leaves the manager's own slot unambiguous.
        self.assertEqual(
            contributions.resolve_contribution(self.manager_a, self.instance),
            self._slot(self.requested_a),
        )

    def test_its_author_off_the_team_no_longer_fills_it(self):
        extra = self._add(status=StepContributionStatuses.PENDING)
        self.offering_a.remove_user(self.colleague, OfferingRole.MANAGER)
        self.assertFalse(contributions.user_can_fill(self.colleague, extra))

    def test_the_contributions_list_marks_it(self):
        extra = self._add()
        self.client.force_authenticate(self.call_manager)
        response = self.client.get(self._url("contributions"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        rows = {row["uuid"]: row for row in response.data}
        self.assertTrue(rows[extra.uuid.hex]["is_additional"])
        self.assertEqual(
            rows[extra.uuid.hex]["contributor_full_name"], self.colleague.full_name
        )
        self.assertFalse(rows[self._slot(self.requested_a).uuid.hex]["is_additional"])

    def _assessments_of_a(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(self._url("offering_assessments"))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [
            row
            for row in response.data
            if row["requested_offering_uuid"] == self.requested_a.uuid.hex
        ]

    def test_the_decision_shows_every_assessment_with_its_author(self):
        self._accept(self.manager_a, self.requested_a)
        # An imported one keeps its date, before the offering's own was made.
        extra = self._add(ContributionOutcomes.REJECTED)
        models.StepContribution.objects.filter(pk=extra.pk).update(
            created=timezone.now() - timedelta(days=30)
        )
        self.assertEqual(
            [
                (row["is_additional"], row["contributor_full_name"], row["outcome"])
                for row in self._assessments_of_a(self.call_manager)
            ],
            [
                (False, self.manager_a.full_name, ContributionOutcomes.ACCEPTED),
                (True, self.colleague.full_name, ContributionOutcomes.REJECTED),
            ],
        )

    def test_the_applicant_is_not_told_who_assessed(self):
        self.call.reviews_visible_to_submitters = True
        self.call.reviewer_identity_visible_to_submitters = False
        self.call.save()
        self.call_step.applicant_visible = True
        self.call_step.save()
        self._add()
        rows = self._assessments_of_a(self.proposal.created_by)
        self.assertTrue(rows)
        self.assertEqual({row["contributor_full_name"] for row in rows}, {None})

    def _reads_the_step_as_input(self):
        """Every evaluator holds the work of a later step reading this one."""
        return mock.patch.object(
            contributions.Access,
            "input_side",
            return_value=contributions.EVALUATOR_SIDE,
        )

    def test_a_later_step_does_not_open_a_colleagues_to_the_team(self):
        # Completed by the call's managers, the pick is not the team's.
        self.call_step.completer = ResponsibleRoles.CALL_MANAGER
        self.call_step.save()
        own = self._slot(self.requested_a)
        self._accept_directly(own, self.manager_a)
        extra = self._add()
        with self._reads_the_step_as_input():
            for user, readable in (
                (self.manager_a, {own.uuid.hex}),
                (self.colleague, {own.uuid.hex, extra.uuid.hex}),
                (self.manager_b, set()),
            ):
                with self.subTest(user=user):
                    self.assertEqual(
                        {
                            row["contribution_uuid"]
                            for row in self._assessments_of_a(user)
                        },
                        readable,
                    )
                    own.refresh_from_db()
                    access = contributions.Access(user)
                    self.assertEqual(
                        {
                            c.uuid.hex
                            for c in (own, extra)
                            if contributions.is_input_output(
                                c, contributions.EVALUATOR_SIDE, access
                            )
                        },
                        readable,
                    )

    def test_an_author_on_a_concealed_applicant_team_is_not_named(self):
        models.CallApplicantVisibilityConfig.objects.update_or_create(
            call=self.call,
            defaults={
                "expose_full_name": False,
                "expose_username": False,
                "expose_email": False,
            },
        )
        self._add(contributor=self.proposal.created_by)
        with mock.patch.object(contributions.Access, "can_read", return_value=True):
            names = {
                row["contributor_full_name"]
                for row in self._assessments_of_a(self.manager_a)
                if row["is_additional"]
            }
        self.assertEqual(names, {None})

    def test_the_offerings_own_comes_first_on_a_blind_step_too(self):
        own = self._slot(self.requested_a)
        self._accept_directly(own, self.manager_a)
        extra = self._add()
        models.StepContribution.objects.filter(pk=extra.pk).update(
            uuid="0" * 32, created=timezone.now() - timedelta(days=30)
        )
        for blind in (False, True):
            with self.subTest(blind=blind):
                self.call_step.blind_review = blind
                self.call_step.save()
                self.client.force_authenticate(self.call_manager)
                response = self.client.get(self._url("contributions"))
                self.assertEqual(
                    [row["is_additional"] for row in response.data],
                    [False, False, True],
                )
                self.assertEqual(
                    [
                        c.is_additional
                        for c in self.instance.contributions.order_by(
                            *contributions.listing_order(self.call_step)
                        )
                    ],
                    [False, False, True],
                )

    def test_the_results_mail_marks_it(self):
        own = self._slot(self.requested_a)
        self._accept_directly(own, self.manager_a)
        models.StepContribution.objects.filter(pk=own.pk).update(conditions="All of it")
        self._add(conditions="Half of it")
        self.assertEqual(
            tasks._report_as_written(self.instance),
            "Conditions: All of it\n\n"
            f"Additional assessment of {self.offering_a.name}:\n"
            "Conditions: Half of it",
        )

    def test_it_is_not_given_time_past_the_step(self):
        now = timezone.now()
        self.instance.deadline = now + timedelta(days=1)
        self.instance.save()
        extra = self._add(status=StepContributionStatuses.PENDING, outcome="")
        due_at = now + timedelta(days=5)
        self.assertIn(
            "does not hold its step",
            present(
                contribution_deadlines.extension_refusal(self.proposal, extra, due_at)
            ),
        )
        self.assertIsNone(
            contribution_deadlines.extension_refusal(
                self.proposal, self._slot(self.requested_a), due_at
            )
        )
