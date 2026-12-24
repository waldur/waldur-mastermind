"""Experts assigned ahead of their contract, activated once it is signed by
both parties (waldur/waldur-mastermind#1620).

The JU pre-assigns super panel chairs, domain panel chairs, rapporteurs and
reviewers to a cut-off while their contracts are still being signed. The
assignment is kept but opens nothing until the expert and the JU have both
signed; each expert's access then opens on its own, without waiting for
anyone else's.
"""

import datetime
import importlib
from unittest import mock

from django.apps import apps as django_apps
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test

from waldur_core.core.models import User
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event
from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole, RoundRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_team,
    expert_activation,
    managers,
    models,
    permissions,
    proposal_roles,
    views,
)
from waldur_mastermind.proposal.enums import (
    AssignmentBatchStatuses,
    OutcomeSets,
    ResponsibleRoles,
    ReviewerPoolInvitationStatuses,
    RoundLifecycleStates,
    StepKinds,
    WorkflowStepInstanceStatuses,
)
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_team import RoundTeamBase
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    ASSIGNMENTS_URL,
    EvaluatorRoleTestMixin,
)

CONTRACTS_URL = "/api/proposal-expert-contracts/"
EXPERT_SIGNED = datetime.date(2026, 12, 1)
JU_SIGNED = datetime.date(2026, 12, 3)


def round_url(call_round, action=None):
    return factories.RoundFactory.get_own_url(call_round, action)


class ContractActions(ApiTestCaseHost):
    """Recording contracts and signatures as the call's manager."""

    call: models.Call
    manager: User

    def record(self, user, call_round=None, **data):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            CONTRACTS_URL,
            {
                "call": self.call.uuid.hex,
                "round": call_round.uuid.hex if call_round else None,
                "user": user.uuid.hex,
                **data,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data

    def sign(self, contract_uuid, **dates):
        self.client.force_authenticate(self.manager)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.patch(
                f"{CONTRACTS_URL}{contract_uuid}/",
                {
                    key: value.isoformat() if hasattr(value, "isoformat") else value
                    for key, value in dates.items()
                },
                format="json",
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return response.data

    def experts(self, user=None, **params):
        self.client.force_authenticate(user or self.manager)
        return self.client.get(
            f"{CONTRACTS_URL}experts/", {"call_uuid": self.call.uuid.hex, **params}
        )


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class PendingTeamRoleTest(ContractActions, RoundTeamBase):
    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        structure_factories.NotificationFactory(
            key="proposal.expert_assignments_activated"
        )

    def grant(self, role, call_round=None, user=None):
        self.client.force_authenticate(self.manager)
        return self.client.post(
            round_url(call_round or self.first) + "add_user/",
            {"user": (user or self.user).uuid.hex, "role": role.name},
        )

    def test_a_panel_member_and_a_reviewer_are_assigned_pending(self):
        reviewer = structure_factories.UserFactory()
        for role, user in (
            (RoundRole.PANEL_MEMBER, self.user),
            (RoundRole.REVIEWER, reviewer),
        ):
            response = self.grant(role, user=user)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
        self.assertTrue(
            call_team.holds(self.user, self.first, RoleEnum.CALL_PANEL_MEMBER)
        )
        rows = {r["user_uuid"]: r for r in self.experts().data}
        for user, kind in ((self.user, "panel_member"), (reviewer, "reviewer")):
            row = rows[user.uuid.hex]
            self.assertTrue(row["pending"])
            self.assertEqual(row["contract_state"], "none")
            self.assertEqual(row["round_uuid"], self.first.uuid.hex)
            self.assertEqual([a["kind"] for a in row["assignments"]], [kind])

    def test_a_panel_chair_is_seated_pending(self):
        self.grant(RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            round_url(self.first, "set_panel_chairs"),
            {"panel_chair": self.user.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn(
            self.user.pk, permissions.panel_chair_ids(self.call, self.in_first)
        )
        [row] = self.experts().data
        self.assertEqual(
            {a["kind"] for a in row["assignments"]}, {"panel_member", "panel_chair"}
        )
        self.assertTrue(row["pending"])

    def test_a_pending_panel_member_reads_nothing_of_the_round(self):
        self.grant(RoundRole.PANEL_MEMBER)
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ProposalFactory.get_url(self.in_first))
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "panels")
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(
            call_team.reads_as_panel(self.user, self.in_first),
        )

    def test_a_pending_holder_is_not_counted_for_staffing(self):
        self.grant(RoundRole.PANEL_MEMBER)
        self.grant(RoundRole.PANEL_MEMBER, self.second)
        self.assertEqual(
            call_team.fewest_holders(self.call, RoleEnum.CALL_PANEL_MEMBER)[1], 0
        )
        self.assertNotIn(
            self.first.pk,
            set(
                call_team.staffed_round_ids([self.call.pk], RoleEnum.CALL_PANEL_MEMBER)
            ),
        )

    def test_a_pending_reviewer_is_given_no_review(self):
        self.grant(RoundRole.REVIEWER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.ReviewFactory.get_list_url(),
            {
                "proposal": factories.ProposalFactory.get_url(self.in_first),
                "reviewer": structure_factories.UserFactory.get_url(self.user),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no signed expert contract", str(response.data))

    def test_one_signature_activates_nothing(self):
        self.grant(RoundRole.PANEL_MEMBER)
        contract = self.record(self.user, self.first)
        data = self.sign(contract["uuid"], expert_signed_on=EXPERT_SIGNED)
        self.assertFalse(data["is_signed"])
        self.assertIsNone(data["signed_on"])
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        self.assertEqual(self.experts().data[0]["contract_state"], "sent")
        self.assertEqual(len(mail.outbox), 0)

    def test_the_second_signature_activates_notifies_and_logs(self):
        self.grant(RoundRole.PANEL_MEMBER)
        contract = self.record(self.user, self.first)
        self.sign(contract["uuid"], ju_signed_on=JU_SIGNED)
        data = self.sign(contract["uuid"], expert_signed_on=EXPERT_SIGNED)
        self.assertTrue(data["is_signed"])
        self.assertEqual(str(data["signed_on"]), JU_SIGNED.isoformat())
        self.assertEqual(str(data["expert_signed_on"]), EXPERT_SIGNED.isoformat())

        self.assertIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        self.assertNotIn(self.in_second.uuid.hex, self.list_uuids(self.user))
        [row] = self.experts().data
        self.assertFalse(row["pending"])
        self.assertEqual(row["contract_state"], "signed")

        [message] = mail.outbox
        self.assertEqual(message.to, [self.user.email])
        self.assertIn("Panel member", message.body)

        event = Event.objects.get(
            event_type=EventType.EXPERT_ASSIGNMENTS_ACTIVATED,
            context__affected_user_uuid=self.user.uuid.hex,
        )
        self.assertIn(self.manager.full_name, event.message)
        self.assertEqual(event.context["recorded_by_uuid"], self.manager.uuid.hex)

    def test_each_experts_access_opens_on_its_own(self):
        other = structure_factories.UserFactory()
        self.grant(RoundRole.PANEL_MEMBER)
        self.grant(RoundRole.PANEL_MEMBER, user=other)
        mine = self.record(self.user, self.first)
        self.record(other, self.first, expert_signed_on=EXPERT_SIGNED.isoformat())
        self.sign(mine["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED)

        self.assertIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(other))
        self.assertEqual([m.to for m in mail.outbox], [[self.user.email]])
        rows = {r["user_uuid"]: r for r in self.experts().data}
        self.assertFalse(rows[self.user.uuid.hex]["pending"])
        self.assertTrue(rows[other.uuid.hex]["pending"])

    def test_a_contract_for_the_whole_call_activates_every_round(self):
        self.grant(RoundRole.PANEL_MEMBER)
        self.grant(RoundRole.REVIEWER, self.second)
        contract = self.record(self.user)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )
        self.assertIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        [message] = mail.outbox
        self.assertIn("Panel member", message.body)
        self.assertIn("Reviewer", message.body)
        self.assertFalse(any(r["pending"] for r in self.experts().data))

    def test_a_contract_already_signed_activates_nothing_again(self):
        self.grant(RoundRole.PANEL_MEMBER)
        contract = self.record(self.user, self.first)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )
        self.sign(contract["uuid"], reference="EHPC-1")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            Event.objects.filter(
                event_type=EventType.EXPERT_ASSIGNMENTS_ACTIVATED
            ).count(),
            1,
        )

    def test_only_the_calls_managers_list_its_experts(self):
        self.grant(RoundRole.PANEL_MEMBER)
        self.assertEqual(
            self.experts(user=self.user).status_code, status.HTTP_403_FORBIDDEN
        )
        rows = self.experts(round_uuid=self.second.uuid.hex).data
        self.assertEqual(rows, [])


class WithoutTheSettingTest(ContractActions, RoundTeamBase):
    def test_a_role_is_in_effect_at_once(self):
        self.client.force_authenticate(self.manager)
        response = self.add_user(round_url(self.first), RoundRole.PANEL_MEMBER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn(self.in_first.uuid.hex, self.list_uuids(self.user))
        [row] = self.experts().data
        self.assertFalse(row["pending"])
        self.assertEqual(row["contract_state"], "not_required")


class PendingCallRoleTest(ContractActions, RoundTeamBase):
    """A call naming one team for every round."""

    def setUp(self):
        super().setUp()
        self.call.team_scope = "call"
        self.call.requires_expert_contract = True
        self.call.save()

    def test_a_call_role_waits_for_a_contract_for_the_whole_call(self):
        response = self.add_user(
            factories.CallFactory.get_protected_url(self.call), CallRole.PANEL_MEMBER
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        rows = self.experts().data
        self.assertEqual(
            {r["round_uuid"] for r in rows}, {self.first.uuid.hex, self.second.uuid.hex}
        )
        self.assertTrue(all(r["pending"] for r in rows))
        self.assertEqual(self.list_uuids(self.user), set())


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class PendingEvaluatorRoleTest(
    ContractActions, EvaluatorRoleTestMixin, test.APITestCase
):
    """A rapporteur assigned to a proposal ahead of their contract."""

    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        self.external = self.any_user_role()
        self.step.assigns_roles.set([self.external])
        self.reach_assignment_step()
        self.holder = structure_factories.UserFactory()
        for key in (
            "proposal.proposal_role_assigned",
            "proposal.expert_assignments_activated",
        ):
            structure_factories.NotificationFactory(key=key)

    def assign_pending(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.assign(self.holder, role=self.external)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data

    def test_the_assignment_is_stored_waiting_and_told_of_nothing(self):
        data = self.assign_pending()
        self.client.force_authenticate(self.holder)
        row = self.client.get(f"{ASSIGNMENTS_URL}{data['uuid']}/").data
        self.assertTrue(row["awaits_expert_contract"])
        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(self.can_read(self.holder))
        self.assertNotIn(
            self.holder,
            list(proposal_roles.proposal_role_holders(self.proposal, self.external)),
        )

    def test_the_candidate_list_says_the_role_would_wait(self):
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.ProposalFactory.get_url(
                self.proposal, action="role_assignment_candidates"
            ),
            {"role_uuid": self.external.uuid.hex, "query": self.holder.username},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        [candidate] = response.data
        self.assertTrue(candidate["awaits_expert_contract"])

    def test_signing_activates_it(self):
        self.assign_pending()
        contract = self.record(self.holder, self.proposal.round)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )
        self.assertTrue(self.can_read(self.holder))
        self.assertIn(
            self.holder,
            list(proposal_roles.proposal_role_holders(self.proposal, self.external)),
        )
        [message] = mail.outbox
        self.assertIn(self.external.name, message.body)
        self.assertIn(self.proposal.name, message.body)
        rows = self.experts().data
        [row] = [r for r in rows if r["user_uuid"] == self.holder.uuid.hex]
        self.assertEqual(row["assignments"][0]["kind"], "evaluator")
        self.assertEqual(row["assignments"][0]["proposal_uuid"], self.proposal.uuid.hex)

    def test_a_waiting_holder_does_not_satisfy_the_step_gate(self):
        self.external.min_holders = 1
        self.external.save()
        self.assign_pending()
        reason = proposal_roles.missing_holders(self.proposal, self.step)
        assert reason is not None
        self.assertIn("wait", reason)
        contract = self.record(self.holder, self.proposal.round)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )
        self.assertIsNone(proposal_roles.missing_holders(self.proposal, self.step))

    def test_without_the_setting_the_role_is_given_and_told_at_once(self):
        self.call.requires_expert_contract = False
        self.call.save()
        self.assign_pending()
        self.assertTrue(self.can_read(self.holder))
        self.assertEqual(len(mail.outbox), 1)


class SignatureDatesTest(ContractActions, RoundTeamBase):
    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()

    def test_signed_on_is_the_later_of_both_signatures(self):
        contract = models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.first
        )
        contract.ju_signed_on = JU_SIGNED
        contract.save()
        self.assertIsNone(contract.signed_on)
        contract.expert_signed_on = EXPERT_SIGNED
        contract.save()
        self.assertEqual(contract.signed_on, JU_SIGNED)
        contract.ju_signed_on = None
        contract.save(update_fields=["ju_signed_on"])
        contract.refresh_from_db()
        self.assertIsNone(contract.signed_on)

    def test_signed_on_alone_records_both_signatures(self):
        data = self.record(self.user, self.first, signed_on="2026-12-02")
        self.assertTrue(data["is_signed"])
        self.assertEqual(str(data["expert_signed_on"]), "2026-12-02")
        self.assertEqual(str(data["ju_signed_on"]), "2026-12-02")
        contract = models.ExpertContract.objects.get(uuid=data["uuid"])
        contract.signed_on = None
        contract.save()
        self.assertIsNone(contract.expert_signed_on)
        self.assertIsNone(contract.ju_signed_on)

    def test_the_migration_copies_the_signature_to_both_parties(self):
        contract = models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.first, signed_on=JU_SIGNED
        )
        models.ExpertContract.objects.filter(pk=contract.pk).update(
            expert_signed_on=None, ju_signed_on=None
        )
        migration = importlib.import_module(
            "waldur_mastermind.proposal.migrations.0163_expertcontract_party_signatures"
        )
        migration.copy_signed_on(django_apps, None)
        contract.refresh_from_db()
        self.assertEqual(contract.expert_signed_on, JU_SIGNED)
        self.assertEqual(contract.ju_signed_on, JU_SIGNED)

    def test_a_round_another_signed_contract_covers_activates_nothing(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        whole = models.ExpertContract.objects.create(
            user=self.user, call=self.call, signed_on=EXPERT_SIGNED
        )
        own = models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.first, signed_on=JU_SIGNED
        )
        self.assertEqual(expert_activation.activated_by(own), [])
        # The whole call's contract newly covers the second round alone,
        # where nothing is assigned.
        self.assertEqual(
            expert_activation.newly_covered_round_ids(whole), [self.second.pk]
        )
        self.assertEqual(expert_activation.activated_by(whole), [])


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class PendingReviewerTest(ContractActions, RoundTeamBase):
    """A reviewer named ahead of their contract joins the pool, but is given
    no review work, reads nothing and is not counted until it is signed."""

    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        factories.ReviewerProfileFactory(user=self.user)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            round_url(self.first) + "add_user/",
            {"user": self.user.uuid.hex, "role": RoundRole.REVIEWER.name},
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.entry = models.CallReviewerPool.objects.get(
            call=self.call, reviewer__user=self.user
        )
        self.staff = structure_factories.UserFactory(is_staff=True)

    def assign_manually(self):
        self.client.force_authenticate(self.staff)
        return self.client.post(
            factories.CallFactory.get_protected_url(
                self.call, action="create-manual-assignment"
            ),
            {
                "reviewer_pool_entry_uuid": str(self.entry.uuid),
                "proposal_uuids": [str(self.in_first.uuid)],
            },
            format="json",
        )

    def send(self, batch_uuid):
        self.client.force_authenticate(self.staff)
        return self.client.post(
            f"/api/assignment-batches/{batch_uuid}/send/", {}, format="json"
        )

    def sign_for_the_round(self):
        contract = self.record(self.user, self.first)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )

    def test_a_waiting_reviewer_is_in_the_pool_but_given_no_work(self):
        self.assertEqual(
            self.entry.invitation_status, ReviewerPoolInvitationStatuses.ACCEPTED
        )
        self.assertFalse(
            models.CallReviewerPool.objects.eligible().filter(pk=self.entry.pk).exists()
        )
        response = self.assign_manually()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(models.AssignmentItem.objects.exists())
        self.assertEqual(call_team.fewest_in_pool(self.call), 0)

    def test_a_batch_made_before_is_neither_sent_nor_read(self):
        batch = factories.AssignmentBatchFactory(
            call=self.call, reviewer_pool_entry=self.entry
        )
        factories.AssignmentItemFactory(batch=batch, proposal=self.in_first)
        response = self.send(batch.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("no signed expert contract", str(response.data))
        self.assertEqual(len(mail.outbox), 0)
        # Sent anyway, it opens nothing while the reviewer waits.
        batch.status = AssignmentBatchStatuses.SENT
        batch.save()
        self.assertFalse(managers.get_assigned_proposals(self.user).exists())
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ProposalFactory.get_url(self.in_first))
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )
        self.sign_for_the_round()
        self.assertTrue(managers.get_assigned_proposals(self.user).exists())

    def test_once_signed_the_reviewer_is_assigned_and_sent_work(self):
        self.sign_for_the_round()
        response = self.assign_manually()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.send(response.data["batch_uuid"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ProposalFactory.get_url(self.in_first))
        self.assertEqual(response.status_code, status.HTTP_200_OK)

    def sent_batch_under_contract(self):
        contract = models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.first, signed_on=JU_SIGNED
        )
        response = self.assign_manually()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        batch_uuid = response.data["batch_uuid"]
        response = self.send(batch_uuid)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return contract, batch_uuid

    def test_losing_the_contract_closes_the_assignments_not_answered(self):
        contract, batch_uuid = self.sent_batch_under_contract()
        contract.delete()
        item = models.AssignmentItem.objects.get(batch__uuid=batch_uuid)
        self.assertEqual(item.status, models.AssignmentItemStatuses.EXPIRED)
        self.assertFalse(managers.get_assigned_proposals(self.user).exists())
        self.client.force_authenticate(self.user)
        response = self.client.get(f"/api/my-assignment-batches/{batch_uuid}/")
        self.assertNotIn(self.in_first.uuid.hex, str(response.data))

    def test_unsigning_the_contract_closes_them_too(self):
        contract, batch_uuid = self.sent_batch_under_contract()
        contract.expert_signed_on = None
        contract.save()
        item = models.AssignmentItem.objects.get(batch__uuid=batch_uuid)
        self.assertEqual(item.status, models.AssignmentItemStatuses.EXPIRED)

    def test_a_batch_tells_nothing_of_a_proposal_while_uncovered(self):
        contract, batch_uuid = self.sent_batch_under_contract()
        # As if the contract had gone without the change being seen.
        models.ExpertContract.objects.filter(pk=contract.pk).delete()
        models.AssignmentItem.objects.filter(batch__uuid=batch_uuid).update(
            status=models.AssignmentItemStatuses.PENDING
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(f"/api/my-assignment-batches/{batch_uuid}/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["items"], [])

    def test_a_contract_for_another_round_gives_no_work_in_this_one(self):
        models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.second, signed_on=JU_SIGNED
        )
        self.assertFalse(
            models.CallReviewerPool.objects.contracted_for(self.first)
            .filter(pk=self.entry.pk)
            .exists()
        )

    def test_a_waiting_reviewer_does_not_staff_the_round(self):
        self.assertNotIn(
            self.first.pk,
            set(call_team.staffed_round_ids([self.call.pk], RoleEnum.CALL_REVIEWER)),
        )
        self.sign_for_the_round()
        self.assertIn(
            self.first.pk,
            set(call_team.staffed_round_ids([self.call.pk], RoleEnum.CALL_REVIEWER)),
        )

    def test_my_tasks_lists_nothing_to_a_waiting_reviewer(self):
        call_step = factories.CallWorkflowStepFactory(
            call=self.call,
            key="reviewer-notes",
            kind=StepKinds.ASSESSMENT,
            order=45,
            contributor_source="call_role:reviewer",
            completer=ResponsibleRoles.CALL_MANAGER,
            outcome_set=OutcomeSets.DONE,
        )
        factories.ProposalWorkflowStepInstanceFactory(
            proposal=self.in_first,
            call_step=call_step,
            step=call_step.key,
            status=WorkflowStepInstanceStatuses.ACTIVE,
            started_at=timezone.now(),
        )
        self.client.force_authenticate(self.user)
        response = self.client.get("/api/proposal-my-tasks/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(self.in_first.uuid.hex, str(response.data))


@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SignatureRecordingTest(ContractActions, RoundTeamBase):
    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        structure_factories.NotificationFactory(
            key="proposal.expert_assignments_activated"
        )
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)

    def test_signatures_recorded_at_once_are_both_kept_and_activate_once(self):
        contract = self.record(self.user, self.first)
        stale = models.ExpertContract.objects.get(uuid=contract["uuid"])
        self.sign(contract["uuid"], expert_signed_on=EXPERT_SIGNED)
        # The JU's signature, by a request that read the contract before the
        # expert's was saved.
        with mock.patch.object(
            views.ExpertContractViewSet, "get_object", return_value=stale
        ):
            data = self.sign(contract["uuid"], ju_signed_on=JU_SIGNED)
        self.assertEqual(str(data["expert_signed_on"]), EXPERT_SIGNED.isoformat())
        self.assertTrue(data["is_signed"])
        self.assertEqual(
            Event.objects.filter(
                event_type=EventType.EXPERT_ASSIGNMENTS_ACTIVATED
            ).count(),
            1,
        )

    def test_signed_on_alone_keeps_a_signature_already_recorded(self):
        contract = self.record(
            self.user, self.first, expert_signed_on=EXPERT_SIGNED.isoformat()
        )
        data = self.sign(contract["uuid"], signed_on=JU_SIGNED)
        self.assertEqual(str(data["expert_signed_on"]), EXPERT_SIGNED.isoformat())
        self.assertEqual(str(data["ju_signed_on"]), JU_SIGNED.isoformat())
        self.assertEqual(str(data["signed_on"]), JU_SIGNED.isoformat())

    def test_a_signature_cannot_be_dated_ahead(self):
        contract = self.record(self.user, self.first)
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            f"{CONTRACTS_URL}{contract['uuid']}/",
            {
                "ju_signed_on": (
                    timezone.localdate() + datetime.timedelta(days=1)
                ).isoformat()
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_a_closed_round_is_left_out_of_what_is_activated(self):
        self.second.add_user(self.user, RoundRole.REVIEWER)
        self.first.lifecycle_state = RoundLifecycleStates.CLOSED
        self.first.save()
        contract = self.record(self.user)
        self.sign(
            contract["uuid"], expert_signed_on=EXPERT_SIGNED, ju_signed_on=JU_SIGNED
        )
        [message] = mail.outbox
        self.assertIn("Reviewer", message.body)
        self.assertNotIn("Panel member", message.body)

    def test_the_row_shows_the_contract_that_puts_it_in_effect(self):
        whole = models.ExpertContract.objects.create(
            user=self.user, call=self.call, signed_on=JU_SIGNED
        )
        models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.first
        )
        [row] = [
            r
            for r in self.experts(round_uuid=self.first.uuid.hex).data
            if r["user_uuid"] == self.user.uuid.hex
        ]
        self.assertEqual(row["contract_state"], "signed")
        self.assertEqual(row["contract_uuid"], whole.uuid.hex)
        self.assertIsNone(row["contract_round_uuid"])
