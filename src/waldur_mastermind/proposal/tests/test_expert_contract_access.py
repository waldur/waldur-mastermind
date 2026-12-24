"""On a call that requires expert contracts, a role opens the call's
proposals only while a signed contract covers their round
(waldur/waldur-mastermind#1736).

The contract used to be checked only when a role was granted: a rapporteur
or a panel member granted before the call required contracts, or whose
contract was unsigned since, kept reading every proposal of the round. The
role now stays, but gives nothing until the contract is signed again.
"""

import datetime
from typing import Any, cast
from unittest import mock

from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.checklist.tests import factories as checklist_factories
from waldur_core.configuration.testing import override_config
from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import (
    CallRole,
    CustomerRole,
    GlobalRole,
    RoundRole,
)
from waldur_core.permissions.utils import grant_global_role
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_team,
    contributions,
    managers,
    models,
    my_tasks,
    notification_rules,
    permissions,
    proposal_roles,
    rankings,
    step_discussions,
    step_inputs,
    tasks,
    workflow_service,
)
from waldur_mastermind.proposal.enums import (
    COIStatuses,
    COITypes,
    ContributionOutcomes,
    ContributorSources,
    EvaluationStart,
    OutcomeSets,
    PanelReads,
    ProposalStates,
    ResponsibleRoles,
    StepContributionStatuses,
    StepKinds,
    TeamScopes,
    WorkflowStepInstanceStatuses,
    WorkflowStepOutcomes,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_panel_exports import (
    PanelExportTestMixin,
    read_csv,
)
from waldur_mastermind.proposal.tests.test_panel_reads import PanelReadsBase
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    ASSIGNMENTS_URL,
    EvaluatorRoleTestMixin,
)
from waldur_mastermind.proposal.tests.test_step_discussions import MATRIX
from waldur_mastermind.proposal.tests.test_step_waiting_for import (
    assert_manager_completion_offered_only_when_possible,
)

SIGNED = datetime.date(2026, 12, 1)


def contract(user, call, call_round=None, signed_on=SIGNED):
    return models.ExpertContract.objects.create(
        user=user, call=call, round=call_round, signed_on=signed_on
    )


def unsign(expert_contract):
    expert_contract.signed_on = None
    expert_contract.save()


def requires_contract(call, required=True):
    call.requires_expert_contract = required
    call.save()


# -- evaluator roles --------------------------------------------------------------


class EvaluatorRoleAccessBase(EvaluatorRoleTestMixin):
    """A rapporteur assigned before the call required contracts."""

    def setUp(self):
        super().setUp()
        self.external = self.any_user_role()
        self.step.assigns_roles.set([self.external])
        self.step.requires_coi_confirmation = True
        self.step.save()
        self.reach_assignment_step()
        self.holder = structure_factories.UserFactory()
        response = self.assign(self.holder, role=self.external)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assignment_uuid = response.data["uuid"]
        self.assignment = models.ProposalRoleAssignment.objects.get(
            uuid=self.assignment_uuid
        )
        self.round = self.proposal.round
        requires_contract(self.call)

    def confirm(self):
        self.client.force_authenticate(self.holder)
        return self.client.post(
            f"{ASSIGNMENTS_URL}{self.assignment_uuid}/confirm_no_conflict/"
        )

    def confirm_directly(self):
        # Confirmed before the call asked for contracts.
        self.assignment.coi_confirmed_at = self.assignment.created
        self.assignment.save()

    def listed(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ProposalFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["uuid"] for row in response.data}

    def own_rows(self, user=None):
        self.client.force_authenticate(user or self.holder)
        response = self.client.get(ASSIGNMENTS_URL, {"user_uuid": self.holder.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data

    def reads(self):
        """Whether the holder reads the proposal: in the list, on its own
        page, and its applicant team and checklist answers."""
        opened = self.can_read(self.holder)
        self.assertEqual(self.proposal.uuid.hex in self.listed(self.holder), opened)
        self.assertEqual(proposal_roles.holds_role(self.holder, self.proposal), opened)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="list_users")
        )
        self.assertEqual(response.status_code == status.HTTP_200_OK, opened)
        # The call asks no compliance questions: past the permission check,
        # the answers' endpoint says so; before it, the proposal is not found.
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="checklist")
        )
        self.assertEqual(
            response.status_code,
            status.HTTP_400_BAD_REQUEST if opened else status.HTTP_404_NOT_FOUND,
            response.data,
        )
        return opened

    def active_step(self, key, order, **values):
        """An active step of the proposal, outside its configured path: an
        assessment, as only one takes contributors."""
        values.setdefault("kind", StepKinds.ASSESSMENT)
        values.setdefault("outcome_set", OutcomeSets.DONE)
        call_step = factories.CallWorkflowStepFactory(
            call=self.call, key=key, order=order, **values
        )
        # As the product allows it: a mistake here fails loudly.
        call_step.full_clean()
        return factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=call_step,
            step=key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )

    def completer_form(self, status_=StepContributionStatuses.PENDING):
        """The holder's form on a step the rapporteur role completes, with
        no contributors."""
        instance = self.active_step(
            "rapporteur-opinion",
            60,
            contributor_source="none",
            completer=ResponsibleRoles.PROPOSAL_ROLE,
            completer_proposal_role=self.external,
        )
        return factories.StepContributionFactory(
            proposal_step=instance, contributor=self.holder, status=status_
        )

    def status_of(self, slot):
        slot.refresh_from_db()
        return slot.status


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class EvaluatorRoleAccessTest(EvaluatorRoleAccessBase, test.APITestCase):
    def test_no_access_without_a_signed_contract(self):
        self.confirm_directly()
        self.assertFalse(self.reads())
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_not_a_completer_contributor_or_recipient_meanwhile(self):
        self.confirm_directly()
        holders = proposal_roles.proposal_role_holders(self.proposal, self.external)
        self.assertNotIn(self.holder, holders)
        self.assertNotIn(
            self.proposal.pk, set(proposal_roles.proposals_held_by(self.holder))
        )
        self.assertEqual(proposal_roles.roles_held_by(self.holder), set())
        contract(self.holder, self.call, self.round)
        self.assertIn(
            self.holder,
            proposal_roles.proposal_role_holders(self.proposal, self.external),
        )

    def test_the_holder_still_sees_the_role_waiting_for_the_contract(self):
        [row] = self.own_rows()
        self.assertTrue(row["awaits_expert_contract"])
        self.assertTrue(row["awaits_coi_confirmation"])
        self.assertIsNone(row["conflict_check"])
        self.assertIn(self.assignment, list(proposal_roles.held_by(self.holder)))

    def test_the_call_managers_see_it_waiting_too(self):
        [row] = self.own_rows(self.manager)
        self.assertTrue(row["awaits_expert_contract"])
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(self.proposal, action="role_assignments")
        )
        [row] = [r for r in response.data if r["uuid"] == self.assignment_uuid]
        self.assertTrue(row["awaits_expert_contract"])

    def test_confirming_waits_for_the_contract(self):
        response = self.confirm()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("expert contract", str(response.data))
        self.assignment.refresh_from_db()
        self.assertIsNone(self.assignment.coi_confirmed_at)

        contract(self.holder, self.call, self.round)
        [row] = self.own_rows()
        self.assertFalse(row["awaits_expert_contract"])
        self.assertIsNotNone(row["conflict_check"])
        response = self.confirm()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.reads())

    def test_no_confirmation_task_while_the_contract_is_missing(self):
        def needs():
            return {task.needed for task in my_tasks.tasks_of(self.holder)}

        self.assertNotIn(my_tasks.Needs.CONFIRM_NO_COI, needs())
        contract(self.holder, self.call, self.round)
        self.assertIn(my_tasks.Needs.CONFIRM_NO_COI, needs())

    def test_a_conflict_can_still_be_reported(self):
        self.client.force_authenticate(self.holder)
        response = self.client.post(
            f"{ASSIGNMENTS_URL}{self.assignment_uuid}/report_conflict/",
            {
                "coi_type": COITypes.REL_SUPERVISOR,
                "description": "The PI is my former PhD student.",
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_a_contract_for_the_round_restores_access(self):
        self.confirm_directly()
        expert_contract = contract(self.holder, self.call, self.round)
        self.assertTrue(self.reads())
        unsign(expert_contract)
        self.assertFalse(self.reads())
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertTrue(self.reads())
        expert_contract.delete()
        self.assertFalse(self.reads())

    def test_a_contract_for_the_whole_call_restores_access(self):
        self.confirm_directly()
        contract(self.holder, self.call)
        self.assertTrue(self.reads())

    def test_a_contract_for_another_round_does_not(self):
        self.confirm_directly()
        contract(self.holder, self.call, factories.RoundFactory(call=self.call))
        self.assertFalse(self.reads())
        [row] = self.own_rows()
        self.assertTrue(row["awaits_expert_contract"])

    def test_a_contract_not_yet_signed_does_not(self):
        self.confirm_directly()
        contract(self.holder, self.call, self.round, signed_on=None)
        self.assertFalse(self.reads())

    def test_without_the_setting_nothing_changes(self):
        self.confirm_directly()
        requires_contract(self.call, False)
        self.assertTrue(self.reads())
        [row] = self.own_rows()
        self.assertFalse(row["awaits_expert_contract"])

    def test_the_call_manager_reads_as_before(self):
        self.assertTrue(self.can_read(self.manager))


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class EvaluatorSlotContractTest(EvaluatorRoleAccessBase, test.APITestCase):
    """The slots an evaluator role gives follow the contract."""

    def setUp(self):
        super().setUp()
        self.confirm_directly()

    def contributed(self):
        return set(managers.get_contributed_proposals(self.holder, per_offering=False))

    def test_the_completers_form_opens_nothing_without_a_contract(self):
        expert_contract = contract(self.holder, self.call, self.round)
        self.completer_form()
        self.assertTrue(self.reads())
        unsign(expert_contract)
        self.assertEqual(self.contributed(), set())
        self.assertFalse(self.reads())

    def test_nor_once_submitted(self):
        expert_contract = contract(self.holder, self.call, self.round)
        self.completer_form(StepContributionStatuses.SUBMITTED)
        expert_contract.delete()
        self.assertEqual(self.contributed(), set())
        self.assertFalse(self.reads())

    def test_nor_once_the_role_is_revoked(self):
        contract(self.holder, self.call, self.round)
        self.completer_form(StepContributionStatuses.SUBMITTED)
        self.assignment.revoked_at = timezone.now()
        self.assignment.save()
        self.assertEqual(self.contributed(), set())
        self.assertFalse(self.can_read(self.holder))

    def test_the_completers_form_lapses_and_reopens_with_the_contract(self):
        expert_contract = contract(self.holder, self.call, self.round)
        form = self.completer_form()
        unsign(expert_contract)
        self.assertEqual(self.status_of(form), StepContributionStatuses.EXPIRED)
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)

    def test_the_completers_form_is_no_discussion_seat_without_a_contract(self):
        expert_contract = contract(self.holder, self.call, self.round)
        form = self.completer_form(StepContributionStatuses.SUBMITTED)
        instance = form.proposal_step
        self.assertIn(self.holder.pk, step_discussions._contributor_ids(instance))
        unsign(expert_contract)
        self.assertNotIn(self.holder.pk, step_discussions._contributor_ids(instance))

    def test_a_slot_of_the_roles_step_lapses_and_reopens(self):
        instance = self.active_step(
            "rapporteur-review",
            61,
            contributor_source=f"proposal_role:{self.external.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
        )
        slot = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.holder,
            status=StepContributionStatuses.PENDING,
        )
        expert_contract = contract(self.holder, self.call, self.round)
        self.assertEqual(self.status_of(slot), StepContributionStatuses.PENDING)
        unsign(expert_contract)
        self.assertEqual(self.status_of(slot), StepContributionStatuses.EXPIRED)
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertEqual(self.status_of(slot), StepContributionStatuses.PENDING)

    def test_the_leads_slot_follows_the_contract(self):
        self.external.allows_lead = True
        self.external.save()
        self.assignment.is_lead = True
        self.assignment.save()
        instance = self.active_step(
            "lead-report",
            62,
            contributor_source=f"proposal_role:{self.external.pk}",
            contributors_lead_only=True,
            completer=ResponsibleRoles.CALL_MANAGER,
        )
        expert_contract = contract(self.holder, self.call, self.round)
        slot = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.holder,
            status=StepContributionStatuses.PENDING,
        )
        unsign(expert_contract)
        self.assertEqual(self.status_of(slot), StepContributionStatuses.EXPIRED)
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertEqual(self.status_of(slot), StepContributionStatuses.PENDING)

    def test_switching_the_requirement_settles_the_slots(self):
        requires_contract(self.call, False)
        form = self.completer_form()
        with mock.patch(
            "waldur_mastermind.proposal.handlers.step_discussions.resync_call"
        ) as resync_call:
            with self.captureOnCommitCallbacks(execute=True):
                requires_contract(self.call)
            resync_call.assert_called_once_with(self.call.pk)
            self.assertEqual(self.status_of(form), StepContributionStatuses.EXPIRED)
            self.assertFalse(self.can_read(self.holder))

            with self.captureOnCommitCallbacks(execute=True):
                requires_contract(self.call, False)
            self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)
            self.assertTrue(self.can_read(self.holder))

            # Saving the call otherwise settles nothing.
            resync_call.reset_mock()
            with self.captureOnCommitCallbacks(execute=True):
                self.call.save()
            resync_call.assert_not_called()

    def managers_form(self):
        """The completer's form the call's manager fills in, in the
        rapporteurs' place."""
        form = self.completer_form()
        form.contributor = self.manager
        form.save()
        self.assertTrue(contributions.oversees_step(self.manager, self.proposal))
        return form

    def test_a_managers_own_form_survives_switching_the_requirement(self):
        requires_contract(self.call, False)
        form = self.managers_form()
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call)
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)

    def test_a_managers_own_form_survives_the_holders_contract(self):
        form = self.managers_form()
        expert_contract = contract(self.holder, self.call, self.round)
        unsign(expert_contract)
        expert_contract.delete()
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)
        # Nor does any settling of the holder's slots touch it.
        workflow_service.settle_evaluator_slots(self.proposal, self.manager)
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)

    def test_a_managers_own_form_stays_even_when_they_hold_the_role(self):
        form = self.managers_form()
        models.ProposalRoleAssignment.objects.create(
            proposal=self.proposal, role=self.external, user=self.manager
        )
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
            requires_contract(self.call)
        workflow_service.settle_evaluator_slots(self.proposal, self.manager)
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)

    def test_a_managers_own_form_is_submitted_as_they_complete_the_step(self):
        form = self.managers_form()
        instance = form.proposal_step
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
            requires_contract(self.call)
        self.assertIn(self.manager.pk, step_discussions._contributor_ids(instance))
        with transaction.atomic():
            workflow_service.complete_step(
                self.proposal, instance, "done", "", completed_by=self.manager
            )
        self.assertEqual(self.status_of(form), StepContributionStatuses.SUBMITTED)

    def test_managers_are_told_the_role_waits_for_a_contract(self):
        instance = self.completer_form().proposal_step
        self.assertIn(
            "expert contract", present(contributions._completer_missing(instance))
        )

        self.external.allows_lead = True
        self.external.save()
        self.assignment.is_lead = True
        self.assignment.save()
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="lead-report",
            kind=StepKinds.ASSESSMENT,
            order=62,
            contributor_source=f"proposal_role:{self.external.pk}",
            contributors_lead_only=True,
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        call_step.full_clean()
        reason = proposal_roles.missing_lead(self.proposal, call_step)
        assert reason is not None
        self.assertIn("no signed expert contract", reason)
        contract(self.holder, self.call, self.round)
        self.assertIsNone(proposal_roles.missing_lead(self.proposal, call_step))
        self.assertIsNone(contributions._completer_missing(instance))

    def test_a_manager_is_offered_completing_only_when_they_can(self):
        instance = self.completer_form().proposal_step
        assert_manager_completion_offered_only_when_possible(
            self, instance, "record their contract's signature"
        )


class ExpertContractHandlerTest(EvaluatorRoleAccessBase, test.APITestCase):
    """What a change to a contract settles, and when."""

    def setUp(self):
        super().setUp()
        patcher = mock.patch(
            "waldur_mastermind.proposal.handlers.tasks.settle_expert_slots_of_contract"
        )
        self.settle = patcher.start().delay
        self.addCleanup(patcher.stop)
        resync = mock.patch(
            "waldur_mastermind.proposal.handlers.step_discussions."
            "resync_expert_contract"
        )
        self.resync = resync.start()
        self.addCleanup(resync.stop)

    def assert_settled(self, times):
        self.assertEqual(self.settle.call_count, times)
        self.assertEqual(self.resync.call_count, times)

    def test_creating_signing_unsigning_and_deleting_settle(self):
        expert_contract = contract(self.holder, self.call, self.round, signed_on=None)
        self.assert_settled(1)
        # Once committed, in a task of its own.
        self.settle.assert_called_with(
            self.call.uuid.hex, self.holder.uuid.hex, self.round.uuid.hex
        )
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assert_settled(2)
        unsign(expert_contract)
        self.assert_settled(3)
        expert_contract.delete()
        self.assert_settled(4)

    def test_a_save_leaving_the_signature_settles_nothing(self):
        expert_contract = contract(self.holder, self.call, self.round)
        expert_contract.notes = "Countersigned by the office."
        expert_contract.save()
        self.assert_settled(1)

    def test_nothing_on_a_call_not_requiring_contracts(self):
        requires_contract(self.call, False)
        contract(self.holder, self.call, self.round)
        self.assert_settled(0)

    def test_a_contract_deleted_with_its_round_settles_nothing(self):
        call_round = factories.RoundFactory(call=self.call)
        expert_contract = contract(self.holder, self.call, call_round)
        self.assert_settled(1)
        call_round.delete()
        self.assertFalse(
            models.ExpertContract.objects.filter(pk=expert_contract.pk).exists()
        )
        self.assert_settled(1)

    def test_a_contract_for_the_whole_call_settles_every_round(self):
        contract(self.holder, self.call)
        self.settle.assert_called_once_with(
            self.call.uuid.hex, self.holder.uuid.hex, None
        )

    def test_a_loaded_fixture_settles_nothing(self):
        expert_contract = models.ExpertContract(
            user=self.holder, call=self.call, round=self.round, signed_on=SIGNED
        )
        expert_contract.save_base(raw=True)
        self.assert_settled(0)

    def test_a_contract_deleted_with_its_expert_settles_nothing(self):
        expert = structure_factories.UserFactory()
        contract(expert, self.call, self.round)
        self.assert_settled(1)
        expert.delete()
        self.assert_settled(1)


# -- panel members ----------------------------------------------------------------


class PanelContractAccessTest(PanelReadsBase):
    """A call's panel, named per round and kept to its own proposals, all
    granted before the call required contracts."""

    def setUp(self):
        super().setUp()
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        requires_contract(self.call)
        self.members = (self.earth_chair, self.physicist, self.super_chair)

    def reads(self, user, proposal):
        """Whether ``user`` reads ``proposal`` through the panel: listed, as
        the panel's, acting on it, and shown its applicant team."""
        listed = proposal.uuid.hex in self.list_uuids(user)
        self.assertEqual(call_team.reads_as_panel(user, proposal), listed)
        self.assertEqual(
            permissions.holds_call_role_on_proposal(
                user, proposal, RoleEnum.CALL_PANEL_MEMBER
            ),
            listed,
        )
        response = self.client.get(
            factories.ProposalFactory.get_url(proposal, action="list_users")
        )
        self.assertEqual(response.status_code == status.HTTP_200_OK, listed)
        return listed

    def test_no_proposal_without_a_signed_contract(self):
        for user in self.members:
            self.assertEqual(self.list_uuids(user), set(), user)
        self.assertFalse(self.reads(self.earth_chair, self.of_earth))
        self.assertFalse(self.reads(self.super_chair, self.unrouted))
        self.client.force_authenticate(self.super_chair)
        response = self.client.get(factories.ProposalFactory.get_url(self.of_earth))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_nor_through_the_role_filters(self):
        for role in (ResponsibleRoles.PANEL_MEMBER, ResponsibleRoles.PANEL_CHAIR):
            self.assertEqual(self.list_uuids(self.super_chair, as_role=role), set())
        contract(self.super_chair, self.call, self.round)
        everything = self.uuids(self.of_earth, self.of_physics, self.unrouted)
        for role in (ResponsibleRoles.PANEL_MEMBER, ResponsibleRoles.PANEL_CHAIR):
            self.assertEqual(
                self.list_uuids(self.super_chair, as_role=role), everything
            )

    def test_the_chair_seat_acts_only_under_a_contract(self):
        self.assertEqual(permissions.panel_chair_ids(self.call, self.of_earth), set())
        self.assertFalse(permissions.chairs_panel_for(self.super_chair, self.of_earth))
        contract(self.super_chair, self.call, self.round)
        self.assertEqual(
            permissions.panel_chair_ids(self.call, self.of_earth),
            {self.super_chair.pk},
        )

    def test_the_rounds_ranking_needs_a_contract(self):
        self.assertNotIn(self.round, rankings.readable_rounds(self.super_chair))
        contract(self.super_chair, self.call, self.round)
        self.assertIn(self.round, rankings.readable_rounds(self.super_chair))

    def test_no_step_mail_as_the_panel_without_a_contract(self):
        step = factories.CallWorkflowStepFactory(
            call=self.call, key="panel_review", completer=ResponsibleRoles.PANEL_MEMBER
        )
        step.full_clean()
        self.assertEqual(
            set(notification_rules._responsible_role_users(step, self.of_earth)),
            set(),
        )
        contract(self.earth_chair, self.call, self.round)
        self.assertEqual(
            set(notification_rules._responsible_role_users(step, self.of_earth)),
            {self.earth_chair},
        )

    def test_a_panel_step_of_the_round_needs_a_contract(self):
        step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="panel_ranking",
            completer=ResponsibleRoles.PANEL_MEMBER,
            round_scoped=True,
        )
        self.call.evaluation_start = EvaluationStart.AT_CUTOFF
        self.call.save()
        step.full_clean()
        self.assertFalse(
            permissions.completes_call_step(self.physicist, self.call, step, self.round)
        )
        contract(self.physicist, self.call, self.round)
        self.assertTrue(
            permissions.completes_call_step(self.physicist, self.call, step, self.round)
        )

    def test_on_the_whole_call_only_a_round_they_hold_the_role_for_counts(self):
        step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="panel_ranking",
            completer=ResponsibleRoles.PANEL_MEMBER,
            round_scoped=True,
        )
        self.call.evaluation_start = EvaluationStart.AT_CUTOFF
        self.call.save()
        step.full_clean()
        # A contract for a round they hold no role for opens nothing.
        contract(self.physicist, self.call, factories.RoundFactory(call=self.call))
        self.assertFalse(
            permissions.completes_call_step(self.physicist, self.call, step)
        )
        contract(self.physicist, self.call, self.round)
        self.assertTrue(
            permissions.completes_call_step(self.physicist, self.call, step)
        )

    def test_a_round_is_staffed_by_its_team_only_under_a_contract(self):
        def staffed(role_name):
            return set(call_team.staffed_round_ids([self.call.pk], role_name))

        self.assertEqual(staffed(RoleEnum.CALL_PANEL_MEMBER), set())
        contract(self.physicist, self.call, self.round)
        self.assertEqual(staffed(RoleEnum.CALL_PANEL_MEMBER), {self.round.pk})
        requires_contract(self.call, False)
        self.assertEqual(staffed(RoleEnum.CALL_PANEL_MEMBER), {self.round.pk})
        # Nor does a reviewer staff it before their contract (#1620).
        requires_contract(self.call)
        reviewer = structure_factories.UserFactory()
        self.round.add_user(reviewer, RoundRole.REVIEWER)
        self.assertEqual(staffed(RoleEnum.CALL_REVIEWER), set())
        contract(reviewer, self.call, self.round)
        self.assertEqual(staffed(RoleEnum.CALL_REVIEWER), {self.round.pk})

    def test_the_panel_members_tasks_wait_for_the_contract(self):
        standing = my_tasks.Standing(self.earth_chair)
        self.assertFalse(
            standing.holds_call_role_on(
                self.of_earth, self.call, RoleEnum.CALL_PANEL_MEMBER
            )
        )
        contract(self.earth_chair, self.call, self.round)
        standing = my_tasks.Standing(self.earth_chair)
        self.assertTrue(
            standing.holds_call_role_on(
                self.of_earth, self.call, RoleEnum.CALL_PANEL_MEMBER
            )
        )

    def test_a_panel_member_reviewing_reads_as_a_reviewer_without_a_contract(self):
        factories.ReviewFactory(
            proposal=self.of_earth,
            reviewer=self.earth_chair,
            state=models.Review.States.IN_REVIEW,
        )
        # Through the review, which is not contract-gated.
        self.assertIn(self.of_earth.uuid.hex, self.list_uuids(self.earth_chair))
        self.assertTrue(
            permissions.reads_as_reviewer_only(self.earth_chair, self.of_earth)
        )
        contract(self.earth_chair, self.call, self.round)
        self.assertFalse(
            permissions.reads_as_reviewer_only(self.earth_chair, self.of_earth)
        )

    def test_managers_are_told_the_panel_waits_for_a_contract(self):
        for key, completer in (
            ("panel_review", ResponsibleRoles.PANEL_MEMBER),
            ("chair_review", ResponsibleRoles.PANEL_CHAIR),
        ):
            step = factories.CallWorkflowStepFactory(
                call=self.call, key=key, completer=completer
            )
            step.full_clean()
            instance = models.ProposalWorkflowStepInstance(
                proposal=self.of_earth, call_step=step
            )
            self.assertIn(
                "expert contract",
                present(contributions._completer_missing(instance)),
                key,
            )
        contract(self.super_chair, self.call, self.round)
        for key in ("panel_review", "chair_review"):
            instance = models.ProposalWorkflowStepInstance(
                proposal=self.of_earth,
                call_step=models.CallWorkflowStep.objects.get(call=self.call, key=key),
            )
            self.assertIsNone(contributions._completer_missing(instance), key)

    def test_a_manager_is_offered_completing_only_when_they_can(self):
        for key, completer in (
            ("panel_review", ResponsibleRoles.PANEL_MEMBER),
            ("chair_review", ResponsibleRoles.PANEL_CHAIR),
        ):
            call_step = factories.CallWorkflowStepFactory(
                call=self.call,
                key=key,
                kind=StepKinds.ASSESSMENT,
                outcome_set=OutcomeSets.DONE,
                completer=completer,
            )
            call_step.full_clean()
            instance = factories.ProposalWorkflowStepInstanceFactory(
                proposal=self.of_earth,
                call_step=call_step,
                step=key,
                status=WorkflowStepInstanceStatuses.ACTIVE,
                started_at=timezone.now(),
            )
            with self.subTest(key):
                assert_manager_completion_offered_only_when_possible(
                    self, instance, "record their contract's signature"
                )

    def test_the_panels_discussions_wait_for_the_contract(self):
        self.assertEqual(
            step_discussions._panel_member_ids(self.call, self.round, self.earth),
            set(),
        )
        self.assertEqual(
            step_discussions._call_role_holder_ids(
                self.round, RoleEnum.CALL_PANEL_MEMBER
            ),
            set(),
        )
        contract(self.earth_chair, self.call, self.round)
        self.assertEqual(
            step_discussions._panel_member_ids(self.call, self.round, self.earth),
            {self.earth_chair.pk},
        )
        self.assertEqual(
            step_discussions._call_role_holder_ids(
                self.round, RoleEnum.CALL_PANEL_MEMBER
            ),
            {self.earth_chair.pk},
        )

    def test_a_contract_for_the_round_restores_access(self):
        expert_contract = contract(self.earth_chair, self.call, self.round)
        self.assertTrue(self.reads(self.earth_chair, self.of_earth))
        self.assertEqual(self.list_uuids(self.earth_chair), self.uuids(self.of_earth))
        # Still only their own panel's.
        self.assertFalse(self.reads(self.earth_chair, self.of_physics))

        unsign(expert_contract)
        self.assertFalse(self.reads(self.earth_chair, self.of_earth))
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertTrue(self.reads(self.earth_chair, self.of_earth))
        expert_contract.delete()
        self.assertFalse(self.reads(self.earth_chair, self.of_earth))

    def test_a_contract_for_the_whole_call_restores_access(self):
        contract(self.earth_chair, self.call)
        self.assertTrue(self.reads(self.earth_chair, self.of_earth))

    def test_a_contract_for_another_round_does_not(self):
        other = factories.RoundFactory(call=self.call)
        contract(self.earth_chair, self.call, other)
        self.assertFalse(self.reads(self.earth_chair, self.of_earth))

    def test_the_grant_stays_and_is_listed_for_the_managers(self):
        for user in self.members:
            self.assertTrue(
                call_team.holds(user, self.round, RoleEnum.CALL_PANEL_MEMBER)
            )
        self.assertIn(
            self.earth_chair,
            call_team.holders(self.round, RoleEnum.CALL_PANEL_MEMBER),
        )
        self.assertIn(
            self.earth_chair.pk,
            {grant.user_id for grant in call_team.uncontracted(self.call)},
        )

    def test_without_the_setting_nothing_changes(self):
        requires_contract(self.call, False)
        self.assertEqual(self.list_uuids(self.earth_chair), self.uuids(self.of_earth))
        self.assertIn(self.round, rankings.readable_rounds(self.super_chair))
        self.assertEqual(
            permissions.panel_chair_ids(self.call, self.of_earth),
            {self.super_chair.pk},
        )

    def test_the_call_manager_reads_as_before(self):
        self.assertEqual(
            self.list_uuids(self.manager),
            self.uuids(self.of_earth, self.of_physics, self.unrouted),
        )


class PanelOnTheCallContractAccessTest(PanelReadsBase):
    """A call naming one panel for every round."""

    team_scope = TeamScopes.CALL

    def setUp(self):
        super().setUp()
        requires_contract(self.call)

    def test_a_contract_for_the_round_or_the_call_opens_it(self):
        self.assertEqual(self.list_uuids(self.physicist), set())
        contract(self.physicist, self.call, self.round)
        self.assertEqual(self.list_uuids(self.physicist), self.uuids(self.of_physics))

    def test_a_call_seat_needs_a_contract_covering_the_round(self):
        self.assertEqual(permissions.panel_chair_ids(self.call, self.unrouted), set())
        contract(self.super_chair, self.call)
        self.assertEqual(
            permissions.panel_chair_ids(self.call, self.unrouted),
            {self.super_chair.pk},
        )

    def round_listings(self, user):
        """The proposals ``user`` is shown in the call's rounds: in the list,
        and on the round's own page."""
        self.client.force_authenticate(user)
        response = self.client.get(factories.RoundFactory.get_list_url(self.call))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        listed = {p["uuid"] for r in response.data for p in r["proposals"]}
        response = self.client.get(
            factories.RoundFactory.get_url(self.call, self.round)
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        detailed = {p["uuid"] for p in response.data["proposals"]}
        return listed, detailed

    def every(self):
        return self.uuids(self.of_earth, self.of_physics, self.unrouted)

    def test_the_rounds_name_no_proposal_without_a_contract(self):
        self.assertEqual(self.round_listings(self.physicist), (set(), set()))

    def test_signed_they_list_every_proposal_as_without_the_setting(self):
        contract(self.physicist, self.call, self.round)
        every = self.every()
        self.assertEqual(self.round_listings(self.physicist), (every, every))

    def test_only_a_signed_contract_lists_them(self):
        for call_round in (self.round, None):
            expert_contract = contract(
                self.physicist, self.call, call_round, signed_on=None
            )
            self.assertEqual(
                self.round_listings(self.physicist), (set(), set()), call_round
            )
            expert_contract.signed_on = SIGNED
            expert_contract.save()
            every = self.every()
            self.assertEqual(
                self.round_listings(self.physicist), (every, every), call_round
            )
            unsign(expert_contract)
            self.assertEqual(
                self.round_listings(self.physicist), (set(), set()), call_round
            )

    def test_a_contract_for_one_round_lists_that_rounds_alone(self):
        other_round = factories.RoundFactory(call=self.call)
        of_other = factories.ProposalFactory(
            round=other_round, state=ProposalStates.SUBMITTED
        )
        contract(self.physicist, self.call, self.round)
        self.client.force_authenticate(self.physicist)
        response = self.client.get(factories.RoundFactory.get_list_url(self.call))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        by_round = {
            r["uuid"]: {p["uuid"] for p in r["proposals"]} for r in response.data
        }
        self.assertEqual(by_round[self.round.uuid.hex], self.every())
        self.assertEqual(by_round[other_round.uuid.hex], set())
        # A contract for the whole call lists both.
        contract(self.physicist, self.call)
        listed, _ = self.round_listings(self.physicist)
        self.assertEqual(listed, self.every() | self.uuids(of_other))

    def test_the_call_manager_staff_and_support_see_every_proposal_in_them(self):
        manager = structure_factories.UserFactory()
        self.call.add_user(manager, CallRole.MANAGER)
        every = self.every()
        for user in (
            manager,
            structure_factories.UserFactory(is_staff=True),
            structure_factories.UserFactory(is_support=True),
        ):
            self.assertEqual(self.round_listings(user), (every, every), user)

    def test_a_site_wide_call_list_grant_sees_every_proposal_in_them(self):
        user = structure_factories.UserFactory()
        role = GlobalRole.get("GLOBAL.CALL_READER")
        role.add_permission(PermissionEnum.LIST_CALLS)
        grant_global_role(user, role)
        every = self.every()
        self.assertEqual(self.round_listings(user), (every, every))

    def customer_owner(self, user=None):
        """An owner of the call's customer, holding there what production's
        CUSTOMER.OWNER does: they run the call from its Manage page."""
        for permission in (
            PermissionEnum.LIST_CALLS,
            PermissionEnum.APPROVE_AND_REJECT_PROPOSALS,
            PermissionEnum.CLOSE_ROUNDS,
        ):
            CustomerRole.OWNER.add_permission(permission)
        user = user or structure_factories.UserFactory()
        self.call.manager.customer.add_user(user, CustomerRole.OWNER)
        return user

    def test_an_owner_of_the_calls_customer_sees_every_proposal_in_them(self):
        owner = self.customer_owner()
        every = self.uuids(self.of_earth, self.of_physics, self.unrouted)
        self.assertEqual(self.round_listings(owner), (every, every))

    def test_an_owner_on_the_panel_too_is_not_narrowed_as_its_member(self):
        # Owning the customer is no expert role: it needs no contract.
        self.customer_owner(self.physicist)
        every = self.uuids(self.of_earth, self.of_physics, self.unrouted)
        self.assertEqual(self.round_listings(self.physicist), (every, every))

    def test_an_unsigned_pool_reviewer_keeps_the_proposals_they_review(self):
        reviewer = structure_factories.UserFactory()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        factories.ReviewFactory(
            proposal=self.of_earth,
            reviewer=reviewer,
            state=models.Review.States.IN_REVIEW,
        )
        mine = self.uuids(self.of_earth)
        self.assertEqual(self.round_listings(reviewer), (mine, mine))
        # Signed, as their pool invitation requires, they list every one.
        contract(reviewer, self.call)
        every = self.every()
        self.assertEqual(self.round_listings(reviewer), (every, every))

    def test_without_the_setting_the_rounds_list_as_before(self):
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        # Every proposal of the round, as on develop.
        every = self.every()
        self.assertEqual(self.round_listings(self.physicist), (every, every))

    def test_the_call_grants_the_round_listing_mirrors_are_pinned(self):
        """``permissions.sees_call_beyond_its_team`` mirrors these grants of
        ``filter_queryset_for_user`` on calls: change them, change it too."""
        grants = models.Call.Permissions
        self.assertEqual(grants.customer_path, "manager__customer")
        self.assertEqual(grants.list_permission, PermissionEnum.LIST_CALLS)
        self.assertIs(grants.build_query, models.filter_calls)
        self.assertFalse(hasattr(grants, "project_path"))
        self.assertFalse(hasattr(grants, "read_only_resource_path"))


class PanelReadsEveryProposalContractTest(PanelReadsBase):
    def setUp(self):
        super().setUp()
        self.call.panel_reads = PanelReads.ALL
        requires_contract(self.call)

    def test_reading_every_proposal_waits_for_the_contract_too(self):
        self.assertEqual(self.list_uuids(self.unseated), set())
        contract(self.unseated, self.call, self.round)
        self.assertEqual(
            self.list_uuids(self.unseated),
            self.uuids(self.of_earth, self.of_physics, self.unrouted),
        )


# -- contributions given by the panel role ----------------------------------------


class PanelSlotsBase(PanelReadsBase):
    """A slot of a step the panel's members, or its chair, contribute to."""

    def setUp(self):
        super().setUp()
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.call.panel_reads = PanelReads.ALL
        self.call.save()
        self.slots = {}
        for order, (key, source, user) in enumerate(
            (
                ("panel-discussion", "call_role:panel_member", self.physicist),
                ("chair-summary", "call_role:panel_chair", self.super_chair),
            ),
            start=40,
        ):
            call_step = factories.CallWorkflowStepFactory(
                call=self.call,
                key=key,
                name=key,
                kind=StepKinds.ASSESSMENT,
                order=order,
                contributor_source=source,
                completer=ResponsibleRoles.CALL_MANAGER,
                outcome_set=OutcomeSets.DONE,
            )
            # As the product allows it: a mistake here fails loudly.
            call_step.full_clean()
            instance = factories.ProposalWorkflowStepInstanceFactory(
                proposal=self.of_earth,
                call_step=call_step,
                step=key,
                status=WorkflowStepInstanceStatuses.ACTIVE,
                started_at=timezone.now(),
            )
            self.slots[user] = factories.StepContributionFactory(
                proposal_step=instance,
                contributor=user,
                status=StepContributionStatuses.PENDING,
            )
        requires_contract(self.call)

    def status_of(self, slot):
        slot.refresh_from_db()
        return slot.status

    def submit(self, user, slot, proposal=None):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ProposalFactory.get_url(
                proposal or self.of_earth, action="submit_contribution"
            ),
            {"contribution_uuid": slot.uuid.hex},
            format="json",
        )

    def ready(self, instance):
        instance.refresh_from_db()
        return workflow_service.is_ready_to_complete(self.manager, instance)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class PanelContributionContractTest(PanelSlotsBase):
    def contributed(self, user):
        return set(managers.get_contributed_proposals(user, per_offering=False))

    def test_a_slot_of_the_panel_role_opens_nothing_without_a_contract(self):
        for user in (self.physicist, self.super_chair):
            self.assertEqual(self.contributed(user), set(), user)
            self.assertNotIn(self.of_earth.uuid.hex, self.list_uuids(user))
            contract(user, self.call, self.round)
            self.assertEqual(self.contributed(user), {self.of_earth.pk}, user)

    def test_unsigning_lapses_the_open_slot_and_signing_reopens_it(self):
        slot = self.slots[self.physicist]
        expert_contract = contract(self.physicist, self.call, self.round)
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)

        unsign(expert_contract)
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.EXPIRED)

        expert_contract.signed_on = SIGNED
        expert_contract.save()
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)

        expert_contract.delete()
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.EXPIRED)

    def test_switching_the_requirement_settles_the_panels_slots(self):
        member, chair = self.slots[self.physicist], self.slots[self.super_chair]
        for slot in (member, chair):
            self.assertEqual(self.status_of(slot), StepContributionStatuses.EXPIRED)
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        for slot in (member, chair):
            self.assertEqual(self.status_of(slot), StepContributionStatuses.PENDING)

        contract(self.physicist, self.call, self.round)
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call)
        self.assertEqual(self.status_of(member), StepContributionStatuses.PENDING)
        self.assertEqual(self.status_of(chair), StepContributionStatuses.EXPIRED)

    def test_a_reviewers_slot_is_no_contracts_business(self):
        reviewer = structure_factories.UserFactory()
        self.round.add_user(reviewer, RoundRole.REVIEWER)
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="reviewer-notes",
            kind=StepKinds.ASSESSMENT,
            order=45,
            contributor_source="call_role:reviewer",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        call_step.full_clean()
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.of_earth,
            call_step=call_step,
            step=call_step.key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
        )
        # Lapsed for a reason of its own: no contract reopens it.
        slot = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=reviewer,
            status=StepContributionStatuses.EXPIRED,
        )
        self.assertFalse(
            models.StepContribution.objects.filter(
                contributions.contract_slot_q(), pk=slot.pk
            ).exists()
        )
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
            requires_contract(self.call)
        contract(reviewer, self.call, self.round)
        self.assertEqual(self.status_of(slot), StepContributionStatuses.EXPIRED)

    def two_members_at_the_step(self):
        """The physicist and the Earth chair, both under contract, with a
        slot each on the panel's step, which the call's managers complete."""
        member = self.slots[self.physicist]
        instance = member.proposal_step
        contract(self.earth_chair, self.call, self.round)
        peer = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.earth_chair,
            status=StepContributionStatuses.PENDING,
        )
        self.of_earth.current_step = instance
        self.of_earth.save()
        expert_contract = contract(self.physicist, self.call, self.round)
        return instance, member, peer, expert_contract

    def test_a_contract_change_leaves_the_step_active(self):
        """A regression pin: the step's completer is the call's managers,
        so it derives no outcome, and only a manager's action moves it."""
        instance, member, peer, expert_contract = self.two_members_at_the_step()
        response = self.submit(self.earth_chair, peer)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        # The physicist's slot, the last open one, lapses: the step stays.
        unsign(expert_contract)
        self.assertEqual(self.status_of(member), StepContributionStatuses.EXPIRED)
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.ACTIVE)
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        self.assertEqual(self.status_of(member), StepContributionStatuses.PENDING)
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.ACTIVE)

    def test_the_call_manager_completes_it_when_they_choose(self):
        instance, member, peer, expert_contract = self.two_members_at_the_step()
        self.submit(self.earth_chair, peer)
        unsign(expert_contract)
        with transaction.atomic():
            workflow_service.complete_step(
                self.of_earth,
                instance,
                WorkflowStepOutcomes.DONE,
                "",
                completed_by=self.manager,
            )
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.COMPLETED)

    def completer_only_step(self, key, completer):
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key=key,
            name=key,
            kind=StepKinds.ASSESSMENT,
            order=48,
            contributor_source=ContributorSources.NONE,
            completer=completer,
            outcome_set=OutcomeSets.DONE,
        )
        checklist = checklist_factories.ChecklistFactory()
        self.question = checklist_factories.QuestionFactory(checklist=checklist)
        call_step.checklist = checklist
        call_step.full_clean()
        call_step.save()
        return factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.of_earth,
            call_step=call_step,
            step=call_step.key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )

    def in_the_room(self, user, instance):
        return user.pk in step_discussions._proposal_step_people(instance)[0]

    def test_a_chair_without_a_contract_leaves_the_room_of_their_form(self):
        instance = self.completer_only_step(
            "chair-verdict", ResponsibleRoles.PANEL_CHAIR
        )
        expert_contract = contract(self.super_chair, self.call, self.round)
        factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.super_chair,
            status=StepContributionStatuses.SUBMITTED,
        )
        factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.manager,
            status=StepContributionStatuses.PENDING,
        )
        self.assertTrue(self.in_the_room(self.super_chair, instance))
        self.assertTrue(self.in_the_room(self.manager, instance))
        unsign(expert_contract)
        self.assertFalse(self.in_the_room(self.super_chair, instance))
        self.assertTrue(self.in_the_room(self.manager, instance))

    def test_a_panel_member_without_one_leaves_the_room_of_theirs(self):
        instance = self.completer_only_step(
            "panel-verdict", ResponsibleRoles.PANEL_MEMBER
        )
        expert_contract = contract(self.physicist, self.call, self.round)
        factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.physicist,
            status=StepContributionStatuses.PENDING,
        )
        self.assertTrue(self.in_the_room(self.physicist, instance))
        unsign(expert_contract)
        self.assertFalse(self.in_the_room(self.physicist, instance))

    def answer(self, user, instance):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ProposalFactory.get_url(
                self.of_earth, action="submit-step-checklist-answers"
            )
            + f"?step_uuid={instance.call_step.uuid.hex}",
            [{"question_uuid": self.question.uuid.hex, "answer_data": "x"}],
            format="json",
        )

    def assert_form_gated(self, user, completer, key):
        instance = self.completer_only_step(key, completer)
        expert_contract = contract(user, self.call, self.round)
        form = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=user,
            status=StepContributionStatuses.PENDING,
        )
        managers_form = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.manager,
            status=StepContributionStatuses.PENDING,
        )
        unsign(expert_contract)
        # Left as it is, but not theirs to answer or submit.
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)
        self.assertFalse(contributions.user_can_fill(user, form))
        # Refused, whether the proposal is hidden from them or not.
        for response in (self.answer(user, instance), self.submit(user, form)):
            self.assertIn(
                response.status_code,
                (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
                response.data,
            )
        self.assertEqual(self.status_of(form), StepContributionStatuses.PENDING)
        # The manager's own form is unaffected.
        self.assertTrue(contributions.user_can_fill(self.manager, managers_form))
        # Signed again, it is theirs again.
        expert_contract.signed_on = SIGNED
        expert_contract.save()
        response = self.answer(user, instance)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.submit(user, form)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.status_of(form), StepContributionStatuses.SUBMITTED)

    def test_a_chair_without_a_contract_cannot_fill_their_form(self):
        self.assert_form_gated(
            self.super_chair, ResponsibleRoles.PANEL_CHAIR, "chair-verdict"
        )

    def test_nor_a_panel_member(self):
        self.assert_form_gated(
            self.physicist, ResponsibleRoles.PANEL_MEMBER, "panel-verdict"
        )

    def test_without_the_setting_the_form_is_not_gated(self):
        instance = self.completer_only_step(
            "chair-verdict", ResponsibleRoles.PANEL_CHAIR
        )
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        form = factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.super_chair,
            status=StepContributionStatuses.PENDING,
        )
        self.assertTrue(contributions.user_can_fill(self.super_chair, form))

    @override_config(**MATRIX)
    def test_the_room_takes_them_in_again_once_signed(self):
        member = self.slots[self.physicist]
        instance = member.proposal_step
        expert_contract = contract(self.physicist, self.call, self.round)
        with (
            mock.patch("waldur_mastermind.matrix_chat.tasks.create_room.delay"),
            mock.patch("waldur_mastermind.matrix_chat.tasks.sync_room_members.delay"),
        ):
            discussion = models.StepDiscussion.objects.create(proposal_step=instance)
        unsign(expert_contract)
        self.assertEqual(self.status_of(member), StepContributionStatuses.EXPIRED)

        seen = []
        with mock.patch(
            "waldur_mastermind.matrix_chat.tasks.resync_scope_rooms",
            side_effect=lambda scope: seen.append(
                (scope.pk, self.physicist.pk in step_discussions.participant_ids(scope))
            ),
        ):
            expert_contract.signed_on = SIGNED
            expert_contract.save()
        # Synced once the settle reopened the slot, not only before it.
        self.assertEqual(seen[-1], (discussion.pk, True))

    def test_switching_the_setting_on_leaves_it_active_too(self):
        """A regression pin: the step's completer is the call's managers,
        so it derives no outcome, and only a manager's action moves it."""
        member = self.slots[self.physicist]
        instance = member.proposal_step
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        factories.StepContributionFactory(
            proposal_step=instance,
            contributor=self.earth_chair,
            status=StepContributionStatuses.SUBMITTED,
        )
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call)
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.ACTIVE)
        self.assertEqual(self.status_of(member), StepContributionStatuses.EXPIRED)

    def test_a_round_role_of_a_reviewer_is_not_contract_gated(self):
        reviewer = structure_factories.UserFactory()
        requires_contract(self.call, False)
        self.round.add_user(reviewer, RoundRole.REVIEWER)
        requires_contract(self.call)
        self.assertTrue(call_team.holds(reviewer, self.round, RoleEnum.CALL_REVIEWER))
        review = factories.ReviewFactory(proposal=self.of_earth, reviewer=reviewer)
        self.assertIn(self.of_earth.pk, set(managers.get_reviewed_proposals(reviewer)))
        self.assertIn(review, managers.filter_reviews_for_user(reviewer))


# -- discussions, exports and released reports ------------------------------------


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class ContractDiscussionResyncTest(PanelSlotsBase):
    """Which discussions a contract change syncs: of the steps the panel
    and the evaluator roles take part in, on the rounds it covers."""

    def discussion(self, instance):
        with (
            mock.patch("waldur_mastermind.matrix_chat.tasks.create_room.delay"),
            mock.patch("waldur_mastermind.matrix_chat.tasks.sync_room_members.delay"),
        ):
            return models.StepDiscussion.objects.create(proposal_step=instance)

    def setUp(self):
        super().setUp()
        self.panel_room = self.discussion(self.slots[self.physicist].proposal_step)
        managers_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="managers-only",
            kind=StepKinds.DECISION,
            order=46,
            completer=ResponsibleRoles.CALL_MANAGER,
        )
        managers_step.full_clean()
        self.managers_room = self.discussion(
            factories.ProposalWorkflowStepInstanceFactory(
                proposal=self.of_earth,
                call_step=managers_step,
                step=managers_step.key,
                status=WorkflowStepInstanceStatuses.ACTIVE,
            )
        )
        self.next_round = factories.RoundFactory(call=self.call)
        later = factories.ProposalFactory(round=self.next_round, panel=self.earth)
        self.later_room = self.discussion(
            factories.ProposalWorkflowStepInstanceFactory(
                proposal=later,
                call_step=self.slots[self.physicist].proposal_step.call_step,
                step="panel-discussion",
                status=WorkflowStepInstanceStatuses.ACTIVE,
            )
        )

    def resynced(self, change):
        """What the contract's own change syncs; the slots it settles
        afterwards sync their proposals' discussions too."""
        with (
            mock.patch.object(step_discussions, "_resync") as resync,
            mock.patch(
                "waldur_mastermind.proposal.handlers.tasks.settle_expert_slots_of_contract"
            ),
        ):
            change()
        return {
            pk
            for (discussions,), _ in resync.call_args_list
            for pk in discussions.values_list("pk", flat=True)
        }

    def test_a_round_contract_syncs_the_panel_rooms_of_its_round(self):
        self.assertEqual(
            self.resynced(lambda: contract(self.physicist, self.call, self.round)),
            {self.panel_room.pk},
        )

    def test_a_call_contract_syncs_those_of_every_round(self):
        self.assertEqual(
            self.resynced(lambda: contract(self.physicist, self.call)),
            {self.panel_room.pk, self.later_room.pk},
        )

    def test_unsigning_syncs_them_too(self):
        expert_contract = contract(self.physicist, self.call, self.round)
        self.assertEqual(
            self.resynced(lambda: unsign(expert_contract)), {self.panel_room.pk}
        )


class ContractExportTest(PanelExportTestMixin, test.APITestCase):
    """The exports read the call's proposals as the panel does."""

    def setUp(self):
        super().setUp()
        requires_contract(self.call)

    def test_a_panel_member_exports_nothing_without_a_contract(self):
        for action in ("export-evaluations", "export-panel-sheet"):
            response = self.get(self.p_member, action, panel_uuid=self.physics.uuid.hex)
            if response.status_code == status.HTTP_200_OK:
                _, *body = read_csv(response)
                self.assertEqual(body, [], action)
            else:
                self.assertEqual(
                    response.status_code, status.HTTP_403_FORBIDDEN, action
                )

        contract(self.p_member, self.call, self.proposal.round)
        header, *body = self.rows(
            self.p_member, "export-evaluations", panel_uuid=self.physics.uuid.hex
        )
        self.assertEqual(
            [row[header.index("Comment")] for row in body], ["Strong case"]
        )
        _, *body = self.rows(
            self.p_member, "export-panel-sheet", panel_uuid=self.physics.uuid.hex
        )
        self.assertEqual([row[0] for row in body], ["ROUND-001"])

    def test_the_call_manager_exports_as_before(self):
        _, *body = self.rows(self.fixture.call_manager, "export-evaluations")
        self.assertEqual(len(body), 3)


class ReleasedReportsContractTest(PanelReadsBase):
    def test_a_panel_member_reads_released_reports_only_under_a_contract(self):
        self.call.panel_reads = PanelReads.ALL
        self.call.save()
        requires_contract(self.call)
        self.assertFalse(
            step_inputs.can_read_released_reports(self.physicist, self.of_earth)
        )
        contract(self.physicist, self.call, self.round)
        self.assertTrue(
            step_inputs.can_read_released_reports(self.physicist, self.of_earth)
        )

    def test_a_reviewer_reads_them_without_one(self):
        reviewer = structure_factories.UserFactory()
        self.round.add_user(reviewer, RoundRole.REVIEWER)
        requires_contract(self.call)
        self.assertTrue(step_inputs.can_read_released_reports(reviewer, self.of_earth))


# -- a call without the setting ---------------------------------------------------


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class CompleterFormWithoutTheSettingTest(EvaluatorRoleAccessBase, test.APITestCase):
    """On a call requiring no contract, the completer's form of a step an
    evaluator role completes is its holder's while they hold the role: it
    lapses, opens nothing and seats them in no discussion once the role is
    revoked or a conflict of interest is recorded."""

    def setUp(self):
        super().setUp()
        requires_contract(self.call, False)
        self.confirm_directly()
        self.form = self.completer_form()
        self.instance = self.form.proposal_step
        self.assertIn(self.holder.pk, step_discussions._contributor_ids(self.instance))

    def assert_ended(self):
        self.assertEqual(self.status_of(self.form), StepContributionStatuses.EXPIRED)
        self.assertEqual(
            set(managers.get_contributed_proposals(self.holder, per_offering=False)),
            set(),
        )
        self.assertFalse(self.can_read(self.holder))
        self.assertNotIn(
            self.holder.pk, step_discussions._contributor_ids(self.instance)
        )

    def test_revoking_the_role_ends_the_form(self):
        response = self.revoke(self.assignment_uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_ended()

    def test_a_conflict_ends_it_and_dismissing_it_reopens_it(self):
        conflict = factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.holder),
            proposal=self.proposal,
            call=self.call,
            status=COIStatuses.PENDING,
        )
        self.assert_ended()
        conflict.status = COIStatuses.DISMISSED
        conflict.save()
        self.assertEqual(self.status_of(self.form), StepContributionStatuses.PENDING)
        self.assertTrue(self.can_read(self.holder))


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class EvaluatorStepContractTest(EvaluatorRoleAccessBase, test.APITestCase):
    """A step of the rapporteurs, which the call's managers complete."""

    def setUp(self):
        super().setUp()
        self.confirm_directly()
        contract(self.holder, self.call, self.round)
        self.second = self.rapporteur()

    def rapporteur(self):
        """A rapporteur assigned, and confirming no conflict, before the
        call required contracts."""
        user = structure_factories.UserFactory()
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call, False)
        response = self.assign(user, role=self.external)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.client.force_authenticate(user)
        response = self.client.post(
            f"{ASSIGNMENTS_URL}{response.data['uuid']}/confirm_no_conflict/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        with self.captureOnCommitCallbacks(execute=True):
            requires_contract(self.call)
        return user

    def start_step(self):
        """The rapporteurs' reports, an assessment the call's managers
        complete, started now."""
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="rapporteur-reports",
            name="Rapporteur reports",
            kind=StepKinds.ASSESSMENT,
            order=61,
            contributor_source=f"proposal_role:{self.external.pk}",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        call_step.full_clean()
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=call_step,
            step=call_step.key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )
        self.proposal.current_step = instance
        self.proposal.save()
        contributions.create_contributions(instance)
        return instance

    def slot(self, instance, user):
        return instance.contributions.filter(contributor=user).first()

    def submit_slot(self, user, slot):
        self.client.force_authenticate(user)
        return self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="submit_contribution"
            ),
            {"contribution_uuid": slot.uuid.hex},
            format="json",
        )

    def test_a_contract_change_leaves_the_step_active(self):
        """A regression pin: the step's completer is the call's managers,
        so it derives no outcome, and only a manager's action moves it."""
        contract(self.second, self.call, self.round)
        instance = self.start_step()
        response = self.submit_slot(self.second, self.slot(instance, self.second))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        holders_contract = models.ExpertContract.objects.get(user=self.holder)
        unsign(holders_contract)
        slot = self.slot(instance, self.holder)
        self.assertEqual(slot.status, StepContributionStatuses.EXPIRED)
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.ACTIVE)
        holders_contract.signed_on = SIGNED
        holders_contract.save()
        slot.refresh_from_db()
        self.assertEqual(slot.status, StepContributionStatuses.PENDING)

    def test_a_holder_signing_late_opens_their_slot_on_demand(self):
        instance = self.start_step()
        self.assertIsNone(self.slot(instance, self.second))
        contract(self.second, self.call, self.round)
        # None is made for them by the signature ...
        self.assertIsNone(self.slot(instance, self.second))
        # ... they open it as anyone assigned mid-step does.
        self.client.force_authenticate(self.second)
        response = self.client.post(
            factories.ProposalFactory.get_url(
                self.proposal, action="submit_contribution"
            ),
            {"step_uuid": instance.call_step.uuid.hex},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.slot(instance, self.second).status, StepContributionStatuses.SUBMITTED
        )

    def test_revoking_a_holder_with_no_slot_completes_no_other_step(self):
        """An assessment per requested offering, all in, waiting for its
        completer: revoking a rapporteur with no slot on the proposal -- none
        made for want of a contract -- leaves it so. Revoking one whose open
        slot lapses settles the proposal's steps as on develop, completing
        such a step from its work in, contract or not."""
        requested_offering = factories.RequestedOfferingFactory(call=self.call)
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="technical-assessment",
            name="Technical assessment",
            kind=StepKinds.ASSESSMENT,
            order=70,
            contributor_source=ContributorSources.REQUESTED_OFFERING_TEAM,
            per_requested_offering=True,
            outcome_set=OutcomeSets.PER_OFFERING,
            completer=ResponsibleRoles.CALL_MANAGER,
        )
        call_step.full_clean()
        instance = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.proposal,
            call_step=call_step,
            step=call_step.key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )
        factories.StepContributionFactory(
            proposal_step=instance,
            requested_offering=requested_offering,
            contributor=None,
            status=StepContributionStatuses.SUBMITTED,
            outcome=ContributionOutcomes.ACCEPTED,
        )
        self.proposal.current_step = instance
        self.proposal.save()
        assignment = models.ProposalRoleAssignment.objects.get(user=self.second)
        response = self.revoke(assignment.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        instance.refresh_from_db()
        self.assertEqual(instance.status, WorkflowStepInstanceStatuses.ACTIVE)


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SettleFailureTest(PanelSlotsBase):
    def test_one_proposals_failure_leaves_the_others_settled(self):
        other = factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.of_physics,
            call_step=self.slots[self.physicist].proposal_step.call_step,
            step="panel-discussion",
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )
        other_slot = factories.StepContributionFactory(
            proposal_step=other,
            contributor=self.physicist,
            status=StepContributionStatuses.EXPIRED,
        )
        contract(self.physicist, self.call, self.round)
        unsign(models.ExpertContract.objects.get(user=self.physicist))
        settle_on = workflow_service._settle_expert_on

        def failing(proposal_id, expert):
            if proposal_id == self.of_earth.pk:
                raise RuntimeError("Lock timeout")
            return settle_on(proposal_id, expert)

        models.ExpertContract.objects.filter(user=self.physicist).update(
            signed_on=SIGNED
        )
        with (
            mock.patch.object(
                workflow_service, "_settle_expert_on", side_effect=failing
            ),
            self.assertLogs(
                "waldur_mastermind.proposal.workflow_service", "WARNING"
            ) as logs,
        ):
            with self.assertRaises(workflow_service.ExpertSlotsNotSettled):
                workflow_service.settle_expert_slots(self.call, self.physicist)
        # Not an error before the task's last attempt.
        self.assertEqual([r.levelname for r in logs.records], ["WARNING"])
        self.assertEqual(self.status_of(other_slot), StepContributionStatuses.PENDING)
        self.assertEqual(
            self.status_of(self.slots[self.physicist]),
            StepContributionStatuses.EXPIRED,
        )

    def test_giving_up_is_logged_as_an_error(self):
        with (
            mock.patch.object(
                workflow_service,
                "settle_expert_slots",
                side_effect=RuntimeError("Lock timeout"),
            ),
            self.assertLogs("waldur_mastermind.proposal.tasks", "ERROR") as logs,
        ):
            result = tasks.settle_expert_slots_of_call.apply(
                args=(self.call.uuid.hex,), retries=5, throw=False
            )
        self.assertIsInstance(result.result, RuntimeError)
        self.assertIn("Gave up settling", logs.output[0])

    def test_a_proposal_failing_at_the_last_attempt_is_one_error(self):
        """The proposal is logged as the error; the task's summary of it is
        a warning, not a second error."""
        with (
            mock.patch.object(
                workflow_service,
                "_settle_expert_on",
                side_effect=RuntimeError("Lock timeout"),
            ),
            self.assertLogs("waldur_mastermind.proposal", "WARNING") as logs,
        ):
            result = tasks.settle_expert_slots_of_contract.apply(
                args=(self.call.uuid.hex, self.physicist.uuid.hex),
                retries=5,
                throw=False,
            )
        self.assertIsInstance(result.result, workflow_service.ExpertSlotsNotSettled)
        errors = [r for r in logs.records if r.levelname == "ERROR"]
        # The physicist's one slot, on one proposal.
        self.assertEqual(len(errors), 1, logs.output)
        self.assertIn("Failed to settle", errors[0].getMessage())
        self.assertTrue(
            any(
                r.levelname == "WARNING"
                and "Gave up settling" in r.getMessage()
                and r.getMessage().endswith(f"on proposals id=[{self.of_earth.pk}].")
                for r in logs.records
            ),
            logs.output,
        )

    def test_the_failed_proposals_are_named_once_each_in_order(self):
        # The physicist and the chair hold a slot on the same proposal: two
        # pairs failing, one proposal.
        with (
            mock.patch.object(
                workflow_service,
                "_settle_expert_on",
                side_effect=RuntimeError("Lock timeout"),
            ),
            self.assertLogs("waldur_mastermind.proposal.workflow_service", "WARNING"),
            self.assertRaises(workflow_service.ExpertSlotsNotSettled) as raised,
        ):
            workflow_service.settle_expert_slots(self.call)
        self.assertEqual(raised.exception.args, ([self.of_earth.pk],))

    def test_the_settle_tasks_are_retried(self):
        for task in (
            tasks.settle_expert_slots_of_call,
            tasks.settle_expert_slots_of_contract,
        ):
            self.assertEqual(cast(Any, task).autoretry_for, (Exception,))
            self.assertTrue(cast(Any, task).retry_backoff)
            self.assertEqual(task.max_retries, 5)
