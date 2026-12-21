"""A call that keeps its domain panels to their own proposals.

The EuroHPC Peer Review Office: a scientific domain panel chair sees only
the proposals of their domain; the Super Panel chairs see every proposal of
the cut-off (waldur/waldur-mastermind#1535).
"""

from rest_framework import status, test

from waldur_core.permissions.enums import RoleEnum
from waldur_core.permissions.fixtures import CallRole, RoundRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import (
    call_team,
    models,
    notification_rules,
    permissions,
    rankings,
)
from waldur_mastermind.proposal.enums import (
    PanelReads,
    ProposalStates,
    ResponsibleRoles,
    TeamScopes,
)

from . import factories


class PanelReadsBase(test.APITestCase):
    team_scope = TeamScopes.ROUND

    def setUp(self):
        self.call = factories.CallFactory(
            team_scope=self.team_scope, panel_reads=PanelReads.OWN_PANEL
        )
        self.round = factories.RoundFactory(call=self.call)
        self.earth = models.CallPanel.objects.create(
            call=self.call, key="earth", name="Earth System Sciences"
        )
        self.physics = models.CallPanel.objects.create(
            call=self.call, key="physics", name="Physics"
        )
        self.of_earth = self.proposal(self.earth)
        self.of_physics = self.proposal(self.physics)
        self.unrouted = self.proposal(None)

        # The Earth panel's chair, a Physics member, a Super Panel chair
        # (the round's panel chair seat) and a panel member on no panel.
        self.earth_chair = self.panel_member()
        if self.team_scope == TeamScopes.ROUND:
            # A per-round call names its panels' chairs round by round,
            # from the panel's members.
            self.earth.members.add(self.earth_chair)
            models.CallPanelRoundChair.objects.create(
                panel=self.earth, round=self.round, chair=self.earth_chair
            )
        else:
            self.earth.chair = self.earth_chair
            self.earth.save()
        self.physicist = self.panel_member()
        self.physics.members.add(self.physicist)
        self.super_chair = self.panel_member()
        self.seat(self.super_chair)
        self.unseated = self.panel_member()

    def proposal(self, panel):
        return factories.ProposalFactory(
            round=self.round, state=ProposalStates.SUBMITTED, panel=panel
        )

    def panel_member(self):
        user = structure_factories.UserFactory()
        if self.team_scope == TeamScopes.ROUND:
            self.round.add_user(user, RoundRole.PANEL_MEMBER)
        else:
            self.call.add_user(user, CallRole.PANEL_MEMBER)
        return user

    def seat(self, user):
        scope = self.round if self.team_scope == TeamScopes.ROUND else self.call
        scope.panel_chair = user
        scope.save()

    def list_uuids(self, user, **params):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ProposalFactory.get_list_url(), params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def uuids(self, *proposals):
        return {p.uuid.hex for p in proposals}


class OwnPanelReadsTest(PanelReadsBase):
    def test_a_domain_chair_reads_only_their_panels_proposals(self):
        self.assertEqual(self.list_uuids(self.earth_chair), self.uuids(self.of_earth))

    def test_a_domain_member_reads_only_their_panels_proposals(self):
        self.assertEqual(self.list_uuids(self.physicist), self.uuids(self.of_physics))

    def test_the_super_panel_chair_reads_every_proposal_of_the_round(self):
        self.assertEqual(
            self.list_uuids(self.super_chair),
            self.uuids(self.of_earth, self.of_physics, self.unrouted),
        )

    def test_a_panel_member_on_no_panel_reads_nothing(self):
        self.assertEqual(self.list_uuids(self.unseated), set())

    def test_an_unrouted_proposal_is_read_by_the_seat_alone(self):
        for user in (self.earth_chair, self.physicist, self.unseated):
            self.assertFalse(call_team.reads_as_panel(user, self.unrouted), user)
        self.assertTrue(call_team.reads_as_panel(self.super_chair, self.unrouted))

    def test_the_panel_member_filter_follows(self):
        self.assertEqual(
            self.list_uuids(self.earth_chair, as_role=ResponsibleRoles.PANEL_MEMBER),
            self.uuids(self.of_earth),
        )

    def test_a_panel_member_acts_only_on_their_panels_proposals(self):
        self.assertTrue(
            permissions.holds_call_role_on_proposal(
                self.earth_chair, self.of_earth, RoleEnum.CALL_PANEL_MEMBER
            )
        )
        self.assertFalse(
            permissions.holds_call_role_on_proposal(
                self.earth_chair, self.of_physics, RoleEnum.CALL_PANEL_MEMBER
            )
        )

    def test_the_applicant_team_is_shown_to_their_panel_only(self):
        self.client.force_authenticate(self.physicist)
        own = self.client.get(
            factories.ProposalFactory.get_url(self.of_physics, action="list_users")
        )
        other = self.client.get(
            factories.ProposalFactory.get_url(self.of_earth, action="list_users")
        )
        self.assertEqual(own.status_code, status.HTTP_200_OK)
        self.assertNotEqual(other.status_code, status.HTTP_200_OK)

    def test_step_mail_goes_to_the_proposals_panel(self):
        step = factories.CallWorkflowStepFactory(
            call=self.call, key="panel_review", completer=ResponsibleRoles.PANEL_MEMBER
        )
        recipients = set(
            notification_rules._responsible_role_users(step, self.of_earth)
        )
        self.assertIn(self.earth_chair, recipients)
        self.assertIn(self.super_chair, recipients)
        self.assertNotIn(self.physicist, recipients)
        self.assertNotIn(self.unseated, recipients)

    def test_the_rounds_ranking_is_read_by_the_seat_not_a_domain_panel(self):
        self.assertIn(self.round, rankings.readable_rounds(self.super_chair))
        self.assertNotIn(self.round, rankings.readable_rounds(self.earth_chair))

    def test_a_domain_chair_without_this_rounds_role_reads_nothing(self):
        """Sitting on the panel opens nothing: the round must be given. The
        round's chair seat goes with the role; the panel seat stays."""
        self.round.remove_user(self.earth_chair, RoundRole.PANEL_MEMBER)
        self.assertTrue(self.earth.members.filter(pk=self.earth_chair.pk).exists())
        self.assertFalse(self.earth.round_chairs.exists())
        self.assertEqual(self.list_uuids(self.earth_chair), set())


class OwnPanelReadsOnTheCallTest(OwnPanelReadsTest):
    """The same with the team named on the call, for every round."""

    team_scope = TeamScopes.CALL

    def test_a_domain_chair_without_this_rounds_role_reads_nothing(self):
        # On a call-level call the role is the call's: revoking it takes
        # them off the panels as well.
        self.call.remove_user(self.earth_chair, CallRole.PANEL_MEMBER)
        self.assertEqual(self.list_uuids(self.earth_chair), set())


class EveryProposalReadsTest(PanelReadsBase):
    def setUp(self):
        super().setUp()
        self.call.panel_reads = PanelReads.ALL
        self.call.save()

    def test_a_panel_member_reads_every_submitted_proposal_by_default(self):
        everything = self.uuids(self.of_earth, self.of_physics, self.unrouted)
        for user in (self.earth_chair, self.physicist, self.unseated):
            self.assertEqual(self.list_uuids(user), everything, user)
        self.assertIn(self.round, rankings.readable_rounds(self.earth_chair))

    def test_the_default_is_every_proposal(self):
        self.assertEqual(factories.CallFactory().panel_reads, PanelReads.ALL)
