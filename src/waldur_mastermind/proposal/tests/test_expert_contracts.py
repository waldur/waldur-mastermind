"""Experts' contracts, and evaluation opening only under a signed one
(waldur/waldur-mastermind#1558); a role given ahead of the contract waits
for it (#1620).

The EuroHPC Peer Review Office gives chairs and rapporteurs access to a
cut-off's proposals only once their contract is fully signed; each expert
signs on another day, and the office kept the dates in a spreadsheet.
"""

import datetime

from rest_framework import status, test

from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole, RoundRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import call_team, models
from waldur_mastermind.proposal.enums import ReviewerPoolInvitationStatuses
from waldur_mastermind.proposal.tests import factories
from waldur_mastermind.proposal.tests.test_call_team import RoundTeamBase
from waldur_mastermind.proposal.tests.test_proposal_roles import (
    EvaluatorRoleTestMixin,
)

CONTRACTS_URL = "/api/proposal-expert-contracts/"
SIGNED = datetime.date(2026, 12, 1)


def contract(user, call, call_round=None, signed_on=SIGNED):
    return models.ExpertContract.objects.create(
        user=user, call=call, round=call_round, signed_on=signed_on
    )


class ExpertContractBase(RoundTeamBase):
    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()

    def round_url(self, call_round, action=None):
        return factories.RoundFactory.get_own_url(call_round, action)


class ContractRecordTest(ExpertContractBase):
    def record(self, user=None, **data):
        self.client.force_authenticate(user or self.manager)
        return self.client.post(
            CONTRACTS_URL,
            {
                "call": self.call.uuid.hex,
                "round": self.first.uuid.hex,
                "user": self.user.uuid.hex,
                "reference": "EHPC-2026-123",
                **data,
            },
            format="json",
        )

    def test_the_manager_records_a_contract_before_it_is_signed(self):
        response = self.record()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertFalse(response.data["is_signed"])
        self.assertFalse(response.data["has_access"])
        self.assertEqual(response.data["round_name"], self.first.name)

        response = self.client.patch(
            f"{CONTRACTS_URL}{response.data['uuid']}/",
            {"signed_on": "2026-12-01"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["is_signed"])

    def test_someone_who_does_not_run_the_call_cannot_record_one(self):
        self.assertEqual(
            self.record(user=self.user).status_code, status.HTTP_403_FORBIDDEN
        )

    def test_one_contract_per_expert_and_round(self):
        self.record()
        self.assertEqual(self.record().status_code, status.HTTP_400_BAD_REQUEST)
        # One for the whole call is another contract.
        self.assertEqual(self.record(round=None).status_code, status.HTTP_201_CREATED)

    def test_the_round_must_be_the_calls(self):
        other = factories.RoundFactory()
        self.assertEqual(
            self.record(round=other.uuid.hex).status_code,
            status.HTTP_400_BAD_REQUEST,
        )

    def test_the_expert_and_round_do_not_change(self):
        uuid = self.record().data["uuid"]
        response = self.client.patch(
            f"{CONTRACTS_URL}{uuid}/", {"round": self.second.uuid.hex}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_office_lists_signed_contracts_without_access(self):
        waiting = structure_factories.UserFactory()
        contract(self.user, self.call, self.first)
        contract(waiting, self.call, self.first)
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        rows = self.client.get(
            CONTRACTS_URL,
            {"call_uuid": self.call.uuid.hex, "is_signed": True, "has_access": False},
        ).data
        self.assertEqual([str(r["user"]) for r in rows], [waiting.uuid.hex])

    def test_a_contract_says_whether_its_call_requires_one(self):
        contract(self.user, self.call, self.first)
        self.client.force_authenticate(self.user)
        rows = self.client.get(CONTRACTS_URL).data
        self.assertTrue(rows[0]["call_requires_contract"])

        self.call.requires_expert_contract = False
        self.call.save()
        rows = self.client.get(CONTRACTS_URL).data
        self.assertFalse(rows[0]["call_requires_contract"])

    def test_others_see_only_their_own(self):
        contract(self.user, self.call, self.first)
        contract(structure_factories.UserFactory(), self.call, self.first)
        self.client.force_authenticate(self.user)
        rows = self.client.get(CONTRACTS_URL).data
        self.assertEqual([str(r["user"]) for r in rows], [self.user.uuid.hex])


class ContractGateTest(ExpertContractBase):
    def grant(self, call_round=None, role=None):
        return self.add_user(
            self.round_url(call_round or self.first), role or RoundRole.PANEL_MEMBER
        )

    def test_a_round_role_without_a_signed_contract_waits_for_it(self):
        # Given ahead of the contract (#1620), it opens nothing yet.
        response = self.grant()
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            call_team.holds(self.user, self.first, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(self.user))

        contract(self.user, self.call, self.first, signed_on=None)
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(self.user))

    def test_a_signed_contract_opens_its_round_only(self):
        contract(self.user, self.call, self.first)
        self.assertEqual(self.grant().status_code, status.HTTP_201_CREATED)
        self.assertEqual(
            self.grant(self.second, RoundRole.PANEL_MEMBER).status_code,
            status.HTTP_201_CREATED,
        )
        listed = self.list_uuids(self.user)
        self.assertIn(self.in_first.uuid.hex, listed)
        self.assertNotIn(self.in_second.uuid.hex, listed)

    def test_a_contract_for_the_whole_call_covers_every_round(self):
        contract(self.user, self.call)
        self.assertEqual(self.grant().status_code, status.HTTP_201_CREATED)
        self.assertEqual(self.grant(self.second).status_code, status.HTTP_201_CREATED)

    def test_without_the_setting_nothing_is_asked(self):
        self.call.requires_expert_contract = False
        self.call.save()
        self.assertEqual(self.grant().status_code, status.HTTP_201_CREATED)

    def test_copying_a_team_gives_who_has_no_contract_there_a_waiting_role(self):
        contract(self.user, self.call, self.first)
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            self.round_url(self.second, "copy_team"),
            {"source_round": self.first.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["granted"], 1)
        self.assertEqual(response.data["skipped"], [])
        self.assertTrue(
            call_team.holds(self.user, self.second, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertNotIn(self.in_second.uuid.hex, self.list_uuids(self.user))

    def test_an_accepted_pool_invitation_waits_for_the_contract(self):
        profile = factories.ReviewerProfileFactory(user=self.user)
        factories.CallReviewerPoolFactory(
            call=self.call,
            round=self.first,
            reviewer=profile,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        self.assertFalse(call_team.holds(self.user, self.first, RoleEnum.CALL_REVIEWER))
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            CONTRACTS_URL,
            {
                "call": self.call.uuid.hex,
                "round": self.first.uuid.hex,
                "user": self.user.uuid.hex,
                "signed_on": "2026-12-01",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(call_team.holds(self.user, self.first, RoleEnum.CALL_REVIEWER))

    def test_roles_held_without_a_contract_are_listed(self):
        # Granted before the call asked for contracts.
        self.call.requires_expert_contract = False
        self.call.save()
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        covered = structure_factories.UserFactory()
        contract(covered, self.call, self.first)
        self.first.add_user(covered, RoundRole.REVIEWER)

        self.client.force_authenticate(self.manager)
        rows = self.client.get(
            f"{CONTRACTS_URL}uncontracted/", {"call_uuid": self.call.uuid.hex}
        ).data
        self.assertEqual([r["user_uuid"] for r in rows], [self.user.uuid.hex])
        self.assertEqual(rows[0]["round_uuid"], self.first.uuid.hex)

        self.client.force_authenticate(self.user)
        response = self.client.get(
            f"{CONTRACTS_URL}uncontracted/", {"call_uuid": self.call.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class ContractOnTheCallTest(ExpertContractBase):
    """A call naming one team for every round asks for a contract for the
    whole call."""

    def setUp(self):
        super().setUp()
        self.call.team_scope = "call"
        self.call.save()

    def test_a_call_role_opens_each_round_its_contract_covers(self):
        url = factories.CallFactory.get_protected_url(self.call)
        self.assertEqual(
            self.add_user(url, CallRole.PANEL_MEMBER).status_code,
            status.HTTP_201_CREATED,
        )
        self.assertEqual(self.list_uuids(self.user), set())
        contract(self.user, self.call, self.first)
        self.assertEqual(self.list_uuids(self.user), {self.in_first.uuid.hex})
        contract(self.user, self.call)
        self.assertEqual(
            self.list_uuids(self.user),
            {self.in_first.uuid.hex, self.in_second.uuid.hex},
        )

    def test_a_call_manager_needs_none(self):
        url = factories.CallFactory.get_protected_url(self.call)
        self.assertEqual(
            self.add_user(url, CallRole.MANAGER).status_code, status.HTTP_201_CREATED
        )


class TeamScopeSwitchContractTest(ExpertContractBase):
    """Moving a call's team to its rounds opens no round they have no
    contract for: the role moves and waits for the contract."""

    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = False
        self.call.team_scope = "call"
        self.call.save()
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        self.call.requires_expert_contract = True
        self.call.save()

    def switch(self, rounds):
        self.client.force_authenticate(self.manager)
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call),
            {"team_scope": "round", "team_rounds": [r.uuid.hex for r in rounds]},
            format="json",
        )

    def test_moving_the_team_to_a_round_without_a_contract_leaves_it_waiting(self):
        response = self.switch([self.first])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.first.has_user(self.user, RoundRole.PANEL_MEMBER))
        self.assertNotIn(self.in_first.uuid.hex, self.list_uuids(self.user))

    def test_with_the_contract_signed_the_team_moves(self):
        contract(self.user, self.call, self.first)
        response = self.switch([self.first])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.first.has_user(self.user, RoundRole.PANEL_MEMBER))

    def test_naming_no_round_moves_nobody_and_is_not_refused(self):
        response = self.switch([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.first.has_user(self.user))


class EvaluatorRoleContractTest(EvaluatorRoleTestMixin, test.APITestCase):
    """A rapporteur assigned to a proposal reads it only under a signed
    contract for its round."""

    def setUp(self):
        super().setUp()
        self.call.requires_expert_contract = True
        self.call.save()
        self.external = self.any_user_role()
        self.step.assigns_roles.set([self.external])
        self.reach_assignment_step()
        self.holder = structure_factories.UserFactory()

    def test_an_assignment_without_a_signed_contract_waits_for_it(self):
        response = self.assign(self.holder, role=self.external)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(response.data["awaits_expert_contract"])
        self.assertFalse(self.can_read(self.holder))

        contract(self.holder, self.call, self.proposal.round)
        self.assertTrue(self.can_read(self.holder))
