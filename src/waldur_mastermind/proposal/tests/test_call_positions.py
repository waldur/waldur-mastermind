"""``users/me`` answers the expert positions a user holds on calls
(``call_positions``), which a micro-app may be offered by."""

from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework import status, test

from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.proposal import call_positions, models
from waldur_mastermind.proposal.enums import (
    CallStates,
    ProposalRoleEligibility,
    ReviewerPoolInvitationStatuses,
)
from waldur_mastermind.proposal.tests import factories

ME_URL = structure_factories.UserFactory.get_list_url("me")


class CallPositionsTest(test.APITestCase):
    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.user = structure_factories.UserFactory()

    def positions(self, user=None):
        self.client.force_authenticate(user or self.user)
        response = self.client.get(ME_URL)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.data["call_positions"]

    def archive(self, call=None):
        models.Call.objects.filter(pk=(call or self.call).pk).update(
            state=CallStates.ARCHIVED
        )

    def assign_rapporteur(self, user, call=None, **kwargs):
        call = call or self.call
        call_round = (
            self.round if call == self.call else factories.RoundFactory(call=call)
        )
        role, _ = models.CallProposalRole.objects.get_or_create(
            call=call,
            key="lead_rapporteur",
            defaults=dict(
                name="Lead rapporteur",
                eligible_from=ProposalRoleEligibility.ANY_USER,
                min_holders=0,
                max_holders=2,
            ),
        )
        return models.ProposalRoleAssignment.objects.create(
            proposal=factories.ProposalFactory(round=call_round),
            role=role,
            user=user,
            is_lead=True,
            **kwargs,
        )

    def test_a_user_with_no_position_gets_an_empty_list(self):
        self.assertEqual(self.positions(), [])

    def test_lead_rapporteur(self):
        self.assign_rapporteur(self.user)
        self.assertEqual(self.positions(), ["evaluator_role"])

    def test_rapporteur_waiting_to_confirm_no_conflict(self):
        # Confirming is what the holder opens the app for.
        self.assign_rapporteur(self.user, coi_confirmation_required=True)
        self.assertEqual(self.positions(), ["evaluator_role"])

    def test_revoked_role_does_not_count(self):
        assignment = self.assign_rapporteur(self.user)
        models.ProposalRoleAssignment.objects.filter(pk=assignment.pk).update(
            revoked_at=assignment.created
        )
        self.assertEqual(self.positions(), [])

    def test_rapporteur_blocked_by_a_recorded_conflict_does_not_count(self):
        assignment = self.assign_rapporteur(self.user)
        factories.ConflictOfInterestFactory(
            reviewer=factories.ReviewerProfileFactory(user=self.user),
            proposal=assignment.proposal,
        )
        self.assertEqual(self.positions(), [])

    def test_rapporteur_on_the_applicant_team_does_not_count(self):
        # Joining the team revokes the role; an assignment made while on the
        # team is blocked as well, revoked or not.
        proposal = factories.ProposalFactory(round=self.round)
        proposal.add_user(self.user, ProposalRole.MEMBER)
        assignment = self.assign_rapporteur(self.user)
        models.ProposalRoleAssignment.objects.filter(pk=assignment.pk).update(
            proposal=proposal
        )
        self.assertEqual(self.positions(), [])

    def test_domain_panel_chair(self):
        models.CallPanel.objects.create(call=self.call, name="Physics", chair=self.user)
        self.assertEqual(self.positions(), ["panel_chair"])

    def test_call_panel_vice_chair(self):
        models.Call.objects.filter(pk=self.call.pk).update(panel_vice_chair=self.user)
        self.assertEqual(self.positions(), ["panel_chair"])

    def test_call_panel_chair(self):
        models.Call.objects.filter(pk=self.call.pk).update(panel_chair=self.user)
        self.assertEqual(self.positions(), ["panel_chair"])

    def test_round_panel_vice_chair(self):
        models.Round.objects.filter(pk=self.round.pk).update(panel_vice_chair=self.user)
        self.assertEqual(self.positions(), ["panel_chair"])

    def test_round_panel_chair(self):
        models.Round.objects.filter(pk=self.round.pk).update(panel_chair=self.user)
        self.assertEqual(self.positions(), ["panel_chair"])

    def test_pre_assigned_expert_with_unsigned_contract(self):
        models.ExpertContract.objects.create(
            user=self.user, call=self.call, round=self.round, signed_on=None
        )
        self.assertEqual(self.positions(), ["expert_contract"])

    def test_expert_with_signed_contract(self):
        models.ExpertContract.objects.create(
            user=self.user, call=self.call, signed_on=self.call.created.date()
        )
        self.assertEqual(self.positions(), ["expert_contract"])

    def test_accepted_pool_member(self):
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=factories.ReviewerProfileFactory(user=self.user),
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        self.assertEqual(self.positions(), ["reviewer_pool"])

    def test_pool_place_without_a_reviewer_profile(self):
        # Granting the call's reviewer role to someone with no profile gives
        # them a place addressed to their account.
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=None,
            invited_user=self.user,
            invited_email=self.user.email,
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )
        self.assertEqual(self.positions(), ["reviewer_pool"])

    def test_declined_pool_place_does_not_count(self):
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=factories.ReviewerProfileFactory(user=self.user),
            invitation_status=ReviewerPoolInvitationStatuses.DECLINED,
        )
        self.assertEqual(self.positions(), [])

    def test_pending_pool_invitation_does_not_count(self):
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=factories.ReviewerProfileFactory(user=self.user),
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        self.assertEqual(self.positions(), [])

    def test_every_kind_in_order(self):
        self.assign_rapporteur(self.user)
        models.CallPanel.objects.create(call=self.call, name="Physics", chair=self.user)
        models.ExpertContract.objects.create(user=self.user, call=self.call)
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=factories.ReviewerProfileFactory(user=self.user),
        )
        self.assertEqual(self.positions(), list(call_positions.CallPosition.values))

    def test_positions_on_an_archived_call_do_not_count(self):
        self.assign_rapporteur(self.user)
        models.CallPanel.objects.create(call=self.call, name="Physics", chair=self.user)
        models.Round.objects.filter(pk=self.round.pk).update(panel_chair=self.user)
        models.ExpertContract.objects.create(user=self.user, call=self.call)
        factories.CallReviewerPoolFactory(
            call=self.call,
            reviewer=factories.ReviewerProfileFactory(user=self.user),
        )
        self.archive()
        self.assertEqual(self.positions(), [])

    def test_a_live_call_counts_beside_an_archived_one(self):
        self.assign_rapporteur(self.user)
        self.archive()
        self.assign_rapporteur(self.user, call=factories.CallFactory())
        self.assertEqual(self.positions(), ["evaluator_role"])

    def test_other_users_positions_are_not_the_viewers(self):
        self.assign_rapporteur(structure_factories.UserFactory())
        self.assertEqual(self.positions(), [])

    def test_only_users_me_answers_positions(self):
        # Nobody learns another user's positions: the user detail and list
        # leave the field out, even for staff.
        self.assign_rapporteur(self.user)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        detail = self.client.get(structure_factories.UserFactory.get_url(self.user))
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertNotIn("call_positions", detail.data)
        listed = self.client.get(structure_factories.UserFactory.get_list_url())
        self.assertEqual(listed.status_code, status.HTTP_200_OK)
        self.assertTrue(listed.data)
        for row in listed.data:
            self.assertNotIn("call_positions", row)


class CallPositionsQueryCountTest(test.APITestCase):
    """The positions cost one query, however many calls and proposals the
    user holds them on."""

    def setUp(self):
        self.user = structure_factories.UserFactory()

    def hold_everything_on_a_new_call(self, proposals=1):
        call = factories.CallFactory()
        call_round = factories.RoundFactory(call=call, panel_chair=self.user)
        role = models.CallProposalRole.objects.create(
            call=call,
            key="rapporteur",
            name="Rapporteur",
            eligible_from=ProposalRoleEligibility.ANY_USER,
            min_holders=0,
            max_holders=2,
        )
        for _ in range(proposals):
            models.ProposalRoleAssignment.objects.create(
                proposal=factories.ProposalFactory(round=call_round),
                role=role,
                user=self.user,
            )
        models.CallPanel.objects.create(call=call, name="Physics", chair=self.user)
        models.ExpertContract.objects.create(
            user=self.user, call=call, round=call_round
        )
        factories.CallReviewerPoolFactory(
            call=call,
            reviewer=models.ReviewerProfile.objects.filter(user=self.user).first()
            or factories.ReviewerProfileFactory(user=self.user),
        )

    def count_queries(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(
                call_positions.positions_of(self.user),
                list(call_positions.CallPosition.values),
            )
        return len(queries)

    def test_query_count_does_not_grow_with_calls_or_proposals(self):
        self.hold_everything_on_a_new_call()
        few = self.count_queries()
        for _ in range(3):
            self.hold_everything_on_a_new_call(proposals=3)
        self.assertEqual(self.count_queries(), few)
        self.assertEqual(few, 1)

    def test_me_endpoint_query_count_does_not_grow(self):
        self.client.force_authenticate(self.user)
        self.hold_everything_on_a_new_call()
        with CaptureQueriesContext(connection) as few:
            self.client.get(ME_URL)
        for _ in range(3):
            self.hold_everything_on_a_new_call(proposals=3)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(ME_URL)
        self.assertEqual(
            response.data["call_positions"], list(call_positions.CallPosition.values)
        )
        # The rest of users/me lists the user's roles, which a pool place
        # grants on each call, and reads each role's scope; only the query of
        # the positions is this test's.
        self.assertEqual(self.position_queries(few), 1)
        self.assertEqual(self.position_queries(many), 1)

    def position_queries(self, captured):
        return len([query for query in captured if '"held_0"' in query["sql"]])
