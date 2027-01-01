"""A call's panel members and reviewers are told apart by permission.

``PROPOSAL.EVALUATE`` puts its holder on the call's panel and
``PROPOSAL.REVIEW`` in its reviewer pool, whatever the role carrying it is
called: the system roles carry them (permissions.yaml), and so may a custom
call role.
"""

from datetime import timedelta
from pathlib import Path
from unittest import mock

import yaml
from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.urls import reverse
from django.utils import timezone
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.core.tests.helpers import present
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole, RoundRole
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.tests.factories import rename_role
from waldur_core.permissions.utils import RoleChange
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories as users_factories
from waldur_mastermind.proposal import (
    call_team,
    handlers,
    managers,
    models,
    notification_rules,
    panels,
    permissions,
    step_discussions,
)
from waldur_mastermind.proposal.enums import (
    AssignmentItemStatuses,
    COIStatuses,
    ProposalStates,
    ReviewerPoolInvitationStatuses,
    ReviewerStandings,
    RoundLifecycleStates,
    TeamScopes,
)

from . import factories

PERMISSIONS_YAML = Path(settings.BASE_DIR) / "docker/rootfs/etc/waldur/permissions.yaml"


class PermissionsYamlTest(test.APITestCase):
    def test_the_call_roles_carry_their_team_permission(self):
        roles = {
            row["role"]: row["permissions"]
            for row in yaml.safe_load(PERMISSIONS_YAML.read_text())
        }
        self.assertIn(
            PermissionEnum.EVALUATE_PROPOSALS.value, roles[RoleEnum.CALL_PANEL_MEMBER]
        )
        self.assertIn(
            PermissionEnum.REVIEW_PROPOSALS.value, roles[RoleEnum.CALL_REVIEWER]
        )


class CallTeamBase(test.APITestCase):
    def setUp(self):
        self.call = factories.CallFactory()
        self.round = factories.RoundFactory(call=self.call)
        self.submitted = factories.ProposalFactory(
            round=self.round, state=ProposalStates.SUBMITTED
        )
        self.draft = factories.ProposalFactory(
            round=self.round, state=ProposalStates.DRAFT
        )
        self.user = structure_factories.UserFactory()

    def list_uuids(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(factories.ProposalFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}


class PanelByPermissionTest(CallTeamBase):
    def test_panel_member_reads_the_submitted_proposals(self):
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        self.assertEqual(self.list_uuids(), {self.submitted.uuid.hex})
        self.assertTrue(
            call_team.holds(self.user, self.round, RoleEnum.CALL_PANEL_MEMBER)
        )

    def test_a_custom_call_role_carrying_evaluate_sits_on_the_panel(self):
        role = Role.objects.create(
            name="CALL.FEDERATION_REPRESENTATIVE",
            content_type=ContentType.objects.get_for_model(models.Call),
        )
        role.add_permission(PermissionEnum.EVALUATE_PROPOSALS)
        self.call.add_user(self.user, role)
        self.assertEqual(self.list_uuids(), {self.submitted.uuid.hex})
        self.assertIn(
            self.user,
            call_team.holders(self.round, RoleEnum.CALL_PANEL_MEMBER),
        )

    def test_the_panel_member_role_without_evaluate_reads_nothing(self):
        role = CallRole.PANEL_MEMBER
        self.call.add_user(self.user, role)
        role.permissions.filter(permission=PermissionEnum.EVALUATE_PROPOSALS).delete()
        self.assertEqual(self.list_uuids(), set())
        self.assertFalse(
            call_team.holds(self.user, self.round, RoleEnum.CALL_PANEL_MEMBER)
        )

    def test_a_site_wide_grant_puts_nobody_on_the_panel(self):
        self.assertFalse(
            call_team.holds(self.user, self.round, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertNotIn(
            self.call.pk,
            set(managers.get_connected_calls(self.user, CallRole.PANEL_MEMBER)),
        )


class ReviewerByPermissionTest(CallTeamBase):
    def test_reviewer_is_in_the_pool_and_reads_nothing_by_it(self):
        self.call.add_user(self.user, CallRole.REVIEWER)
        self.assertIn(self.user, self.call.reviewers)
        self.assertTrue(call_team.holds(self.user, self.round, RoleEnum.CALL_REVIEWER))
        self.assertEqual(self.list_uuids(), set())

    def test_a_reviewer_is_not_a_panel_member(self):
        self.call.add_user(self.user, CallRole.REVIEWER)
        self.assertFalse(
            call_team.holds(self.user, self.round, RoleEnum.CALL_PANEL_MEMBER)
        )


class RoundTeamBase(test.APITestCase):
    """A call whose team is per round, with two rounds of submitted
    proposals and a manager allowed to run the team."""

    def setUp(self):
        for permission in (
            PermissionEnum.UPDATE_CALL,
            PermissionEnum.LIST_CALLS,
            PermissionEnum.LIST_ROUNDS,
            PermissionEnum.CREATE_CALL_PERMISSION,
            PermissionEnum.UPDATE_CALL_PERMISSION,
            PermissionEnum.DELETE_CALL_PERMISSION,
        ):
            CallRole.MANAGER.add_permission(permission)
        self.call = factories.CallFactory(team_scope=TeamScopes.ROUND)
        self.manager = structure_factories.UserFactory()
        self.call.add_user(self.manager, CallRole.MANAGER)
        self.first = factories.RoundFactory(call=self.call)
        self.second = factories.RoundFactory(call=self.call)
        self.in_first = factories.ProposalFactory(
            round=self.first, state=ProposalStates.SUBMITTED
        )
        self.in_second = factories.ProposalFactory(
            round=self.second, state=ProposalStates.SUBMITTED
        )
        self.user = structure_factories.UserFactory()

    def list_uuids(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(factories.ProposalFactory.get_list_url())
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {item["uuid"] for item in response.data}

    def add_user(self, scope_url, role):
        self.client.force_authenticate(self.manager)
        return self.client.post(
            scope_url + "add_user/", {"user": self.user.uuid.hex, "role": role.name}
        )


class RoundScopedTeamTest(RoundTeamBase):
    def test_a_round_panel_member_reads_only_their_rounds_proposals(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.assertEqual(self.list_uuids(self.user), {self.in_first.uuid.hex})
        self.assertTrue(
            call_team.holds(self.user, self.first, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertFalse(
            call_team.holds(self.user, self.second, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.assertIn(
            self.call.pk,
            set(managers.get_connected_calls(self.user, CallRole.PANEL_MEMBER)),
        )

    def read_call(self, user, action=None, call=None):
        self.client.force_authenticate(user)
        return self.client.get(
            factories.CallFactory.get_protected_url(call or self.call, action=action)
        ).status_code

    def test_a_rounds_team_reads_the_calls_evaluator_roles_and_steps(self):
        reviewer, outsider = structure_factories.UserFactory.create_batch(2)
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.first.add_user(reviewer, RoundRole.REVIEWER)
        other_call = factories.RoundFactory().call
        for action in ("proposal_roles", "workflow_steps"):
            with self.subTest(action):
                self.assertEqual(self.read_call(self.user, action), 200)
                self.assertEqual(self.read_call(reviewer, action), 200)
                self.assertEqual(self.read_call(outsider, action), 404)
                self.assertEqual(self.read_call(self.user, action, other_call), 404)
        # The call's settings stay with those who hold a role on it.
        self.assertEqual(self.read_call(self.user), 404)
        self.assertEqual(self.read_call(self.user, "rounds"), 404)

    def test_a_rounds_team_reads_no_step_field_of_the_call_team(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        factories.CallWorkflowStepFactory(
            call=self.call, status_labels={"applicant": {"active": "Checking"}}
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, action="workflow_steps")
        )
        self.assertTrue(response.data)
        for step in response.data:
            self.assertEqual(step["status_labels"], {})
            self.assertEqual(step["responsible_users"], [])

    def test_a_rounds_team_changes_neither_roles_nor_steps(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.user)
        for action in ("proposal_roles", "workflow_steps"):
            response = self.client.post(
                factories.CallFactory.get_protected_url(self.call, action=action),
                {"name": "New"},
            )
            self.assertIn(response.status_code, (403, 404), response.data)

    def test_the_manager_grants_a_round_role_on_the_round(self):
        response = self.add_user(
            factories.RoundFactory.get_own_url(self.first), RoundRole.PANEL_MEMBER
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertTrue(
            call_team.holds(self.user, self.first, RoleEnum.CALL_PANEL_MEMBER)
        )
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.RoundFactory.get_own_url(self.first, "list_users")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [row["user_uuid"] for row in response.data], [self.user.uuid.hex]
        )

    def test_a_call_wide_team_role_is_refused(self):
        response = self.add_user(
            factories.CallFactory.get_protected_url(self.call), CallRole.PANEL_MEMBER
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            call_team.holds_on_call(self.user, self.call, RoleEnum.CALL_PANEL_MEMBER)
        )

    def test_a_round_role_is_refused_while_the_team_is_the_calls(self):
        self.call.team_scope = TeamScopes.CALL
        self.call.save()
        response = self.add_user(
            factories.RoundFactory.get_own_url(self.first), RoundRole.REVIEWER
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_rounds_chair_chairs_that_round_alone(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.RoundFactory.get_own_url(self.first, "set_panel_chairs"),
            {"panel_chair": self.user.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["panel_chair_uuid"], self.user.uuid.hex)
        self.in_first.refresh_from_db()
        self.in_second.refresh_from_db()
        self.assertIn(
            self.user.pk, permissions.panel_chair_ids(self.call, self.in_first)
        )
        self.assertNotIn(
            self.user.pk, permissions.panel_chair_ids(self.call, self.in_second)
        )

    def test_the_step_configuration_lists_each_rounds_chair(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.first.panel_chair = self.user
        self.first.save()
        call_step = self.call.workflow_steps.get(key="administrative_check")
        call_step.contributor_source = "call_role:panel_chair"
        call_step.save()
        self.assertEqual(
            list(notification_rules.contributing_users_for_step(call_step)),
            [self.user],
        )

    def test_a_chair_must_sit_on_the_rounds_panel(self):
        self.second.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.RoundFactory.get_own_url(self.first, "set_panel_chairs"),
            {"panel_chair": self.user.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_seat_refusal_names_the_rounds_own_role(self):
        rename_role(CallRole.PANEL_MEMBER, "Committee member")
        rename_role(RoundRole.PANEL_MEMBER, "Cut-off expert")
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.RoundFactory.get_own_url(self.first, "set_panel_chairs"),
            {"panel_chair": self.user.uuid.hex},
        )
        self.assertEqual(
            response.data["panel_chair"],
            ["The panel chair must hold the Cut-off expert role on this round."],
        )

    def test_revoking_the_round_role_empties_its_seat(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.first.panel_chair = self.user
        self.first.save()
        UserRole.objects.get(user=self.user, is_active=True).revoke()
        self.first.refresh_from_db()
        self.assertIsNone(self.first.panel_chair)

    def test_a_round_copies_another_rounds_team(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.first.panel_chair = self.user
        self.first.save()
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.RoundFactory.get_own_url(self.second, "copy_team"),
            {"source_round": self.first.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["granted"], 1)
        self.second.refresh_from_db()
        self.assertEqual(self.second.panel_chair, self.user)
        self.assertEqual(
            self.list_uuids(self.user),
            {self.in_first.uuid.hex, self.in_second.uuid.hex},
        )

    def test_copying_a_team_keeps_each_roles_expiry(self):
        until = timezone.now() + timedelta(days=30)
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER, expiration_time=until)
        call_team.copy_team(self.first, self.second, self.manager)
        self.assertEqual(
            UserRole.objects.get(
                is_active=True,
                user=self.user,
                content_type=ContentType.objects.get_for_model(models.Round),
                object_id=self.second.pk,
            ).expiration_time,
            until,
        )

    def test_copying_a_team_keeps_each_roles_reason(self):
        self.first.add_user(
            self.user, RoundRole.PANEL_MEMBER, grant_reason="Contract EHPC-1"
        )
        call_team.copy_team(self.first, self.second, self.manager)
        self.assertEqual(
            UserRole.objects.get(
                is_active=True,
                user=self.user,
                content_type=ContentType.objects.get_for_model(models.Round),
                object_id=self.second.pk,
            ).grant_reason,
            "Contract EHPC-1",
        )

    def test_copying_a_team_skips_whom_the_round_may_not_be_given(self):
        suspended = factories.ReviewerProfileFactory().user
        models.ReviewerProfile.objects.filter(user=suspended).update(
            standing=ReviewerStandings.SUSPENDED
        )
        self.first.add_user(suspended, RoundRole.REVIEWER)
        inactive = structure_factories.UserFactory()
        self.first.add_user(inactive, RoundRole.PANEL_MEMBER)
        inactive.is_active = False
        inactive.save()
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.RoundFactory.get_own_url(self.second, "copy_team"),
            {"source_round": self.first.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["granted"], 1)
        self.assertEqual(
            {row["user_uuid"] for row in response.data["skipped"]},
            {suspended.uuid.hex, inactive.uuid.hex},
        )
        self.assertTrue(all(row["reason"] for row in response.data["skipped"]))
        self.assertFalse(self.second.has_user(suspended, RoundRole.REVIEWER))
        self.assertFalse(self.second.has_user(inactive, RoundRole.PANEL_MEMBER))
        self.assertTrue(self.second.has_user(self.user, RoundRole.PANEL_MEMBER))

    def test_copying_the_chairs_updates_the_rounds_discussions(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.first.panel_chair = self.user
        self.first.save()
        self.client.force_authenticate(self.manager)
        with (
            mock.patch.object(step_discussions, "resync_call_chairs") as resync,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                factories.RoundFactory.get_own_url(self.second, "copy_team"),
                {"source_round": self.first.uuid.hex},
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        resync.assert_any_call(self.call.pk)


class RoundEvaluatorJoinsTeamTest(RoundTeamBase):
    """The applicant does not add someone evaluating the proposal's round to
    its team once it is submitted."""

    def test_a_round_panel_member_is_not_added_to_the_team(self):
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        applicant = structure_factories.UserFactory()
        self.in_first.add_user(applicant, ProposalRole.MANAGER)
        with (
            mock.patch.object(
                handlers.change_requests, "applicant_may_edit", return_value=True
            ),
            self.assertRaises(ValidationError),
        ):
            handlers.guard_proposal_team_change(
                self.in_first,
                ProposalRole.MEMBER,
                applicant,
                RoleChange.GRANT,
                user=self.user,
            )
        # Evaluating another round of the call is no bar.
        with mock.patch.object(
            handlers.change_requests, "applicant_may_edit", return_value=True
        ):
            handlers.guard_proposal_team_change(
                self.in_second,
                ProposalRole.MEMBER,
                applicant,
                RoleChange.GRANT,
                user=self.user,
            )


class TeamScopeSwitchTest(RoundTeamBase):
    def setUp(self):
        super().setUp()
        self.call.team_scope = TeamScopes.CALL
        self.call.save()

    def switch(self, team_scope, rounds=None):
        self.client.force_authenticate(self.manager)
        payload = {"team_scope": team_scope}
        if rounds is not None:
            payload["team_rounds"] = [r.uuid.hex for r in rounds]
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call), payload, format="json"
        )

    def test_to_rounds_moves_the_team_and_the_seats_to_the_named_rounds(self):
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        self.call.panel_chair = self.user
        self.call.save()
        response = self.switch(TeamScopes.ROUND, rounds=[self.first])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertIsNone(self.call.panel_chair)
        self.assertFalse(
            call_team.holders_on(self.call, RoleEnum.CALL_PANEL_MEMBER).exists()
        )
        self.first.refresh_from_db()
        self.assertEqual(self.first.panel_chair, self.user)
        self.assertTrue(self.first.has_user(self.user, RoundRole.PANEL_MEMBER))
        # A round not named is given to nobody: its proposals stay closed
        # until the call's managers name its team.
        self.second.refresh_from_db()
        self.assertIsNone(self.second.panel_chair)
        self.assertFalse(self.second.has_user(self.user))

    def suspended_reviewer(self):
        reviewer = factories.ReviewerProfileFactory().user
        models.ReviewerProfile.objects.filter(user=reviewer).update(
            standing=ReviewerStandings.SUSPENDED
        )
        return reviewer

    def test_to_rounds_is_refused_while_a_role_could_not_be_given_there(self):
        reviewer = self.suspended_reviewer()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        inactive = structure_factories.UserFactory()
        self.call.add_user(inactive, CallRole.PANEL_MEMBER)
        inactive.is_active = False
        inactive.save()
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        response = self.switch(TeamScopes.ROUND, rounds=[self.first])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        refusals = " ".join(response.data["team_scope"])
        self.assertIn(reviewer.full_name, refusals)
        self.assertIn(inactive.full_name, refusals)
        self.assertNotIn(self.user.full_name, refusals)
        # Nothing moved: nobody is dropped from the team.
        self.call.refresh_from_db()
        self.assertEqual(self.call.team_scope, TeamScopes.CALL)
        self.assertTrue(self.call.has_user(reviewer, CallRole.REVIEWER))
        self.assertTrue(self.call.has_user(self.user, CallRole.PANEL_MEMBER))
        self.assertFalse(self.first.has_user(self.user))

    def test_to_rounds_naming_no_round_is_never_refused(self):
        self.call.add_user(self.suspended_reviewer(), CallRole.REVIEWER)
        response = self.switch(TeamScopes.ROUND)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_back_to_the_call_is_refused_while_a_role_could_not_be_given_there(self):
        self.call.team_scope = TeamScopes.ROUND
        self.call.save()
        reviewer = factories.ReviewerProfileFactory().user
        self.first.add_user(reviewer, RoundRole.REVIEWER)
        models.ReviewerProfile.objects.filter(user=reviewer).update(
            standing=ReviewerStandings.SUSPENDED
        )
        response = self.switch(TeamScopes.CALL)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(reviewer.full_name, " ".join(response.data["team_scope"]))
        self.assertTrue(self.first.has_user(reviewer, RoundRole.REVIEWER))

    def test_to_rounds_without_named_rounds_leaves_every_round_without_a_team(self):
        reviewer = structure_factories.UserFactory()
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        self.call.add_user(reviewer, CallRole.REVIEWER)
        response = self.switch(TeamScopes.ROUND)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.call.refresh_from_db()
        self.assertEqual(self.call.team_scope, TeamScopes.ROUND)
        for user in (self.user, reviewer):
            self.assertFalse(self.call.has_user(user))
            for call_round in (self.first, self.second):
                self.assertFalse(call_round.has_user(user), call_round)
        self.assertEqual(
            list(call_team.round_ids(self.user, RoleEnum.CALL_PANEL_MEMBER)), []
        )

    def test_named_rounds_must_be_the_calls(self):
        other = factories.RoundFactory()
        response = self.switch(TeamScopes.ROUND, rounds=[self.first, other])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("team_rounds", response.data)
        self.call.refresh_from_db()
        self.assertEqual(self.call.team_scope, TeamScopes.CALL)

    def test_rounds_are_named_only_on_a_change_to_per_round(self):
        response = self.switch(TeamScopes.CALL, rounds=[self.first])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("team_rounds", response.data)

    def test_to_rounds_keeps_the_panel_seats(self):
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        panel = models.CallPanel.objects.create(call=self.call, name="Physics")
        panel.members.add(self.user)
        self.switch(TeamScopes.ROUND)
        self.assertTrue(panel.members.filter(pk=self.user.pk).exists())

    def test_a_per_round_call_keeps_its_panels_between_rounds(self):
        """Ending someone's round leaves the call's panels as set up: they
        count on their panel again once given the next round."""
        self.call.team_scope = TeamScopes.ROUND
        self.call.save()
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        panel = models.CallPanel.objects.create(
            call=self.call, name="Earth", chair=self.user
        )
        panel.members.add(self.user)
        self.first.remove_user(self.user, RoundRole.PANEL_MEMBER)
        panel.refresh_from_db()
        self.assertEqual(panel.chair, self.user)
        self.assertTrue(panel.members.filter(pk=self.user.pk).exists())
        # Not counted for a round they were not given.
        self.assertFalse(
            panels.members_of(panel, self.second).filter(pk=self.user.pk).exists()
        )
        self.second.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.assertTrue(
            panels.members_of(panel, self.second).filter(pk=self.user.pk).exists()
        )

    def test_a_call_level_call_still_clears_its_panels_on_revocation(self):
        self.call.add_user(self.user, CallRole.PANEL_MEMBER)
        panel = models.CallPanel.objects.create(call=self.call, name="Earth")
        panel.members.add(self.user)
        self.call.remove_user(self.user, CallRole.PANEL_MEMBER)
        self.assertFalse(panel.members.filter(pk=self.user.pk).exists())

    def test_back_to_the_call_gathers_every_rounds_team(self):
        self.call.team_scope = TeamScopes.ROUND
        self.call.save()
        other = structure_factories.UserFactory()
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER)
        self.second.add_user(other, RoundRole.REVIEWER)
        response = self.switch(TeamScopes.CALL)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.call.has_user(self.user, CallRole.PANEL_MEMBER))
        self.assertTrue(self.call.has_user(other, CallRole.REVIEWER))
        self.assertFalse(self.first.has_user(self.user))

    def test_refused_once_a_round_has_begun_evaluation(self):
        self.first.lifecycle_state = RoundLifecycleStates.EVALUATING
        self.first.save()
        response = self.switch(TeamScopes.ROUND)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.call.refresh_from_db()
        self.assertEqual(self.call.team_scope, TeamScopes.CALL)

    def locked(self):
        self.client.force_authenticate(self.manager)
        url = factories.CallFactory.get_protected_url(self.call)
        detail = self.client.get(url).data["team_scope_locked"]
        listed = {
            row["uuid"]: row["team_scope_locked"]
            for row in self.client.get(
                factories.CallFactory.get_protected_list_url()
            ).data
        }
        self.assertEqual(listed[self.call.uuid.hex], detail)
        return detail

    def test_the_call_says_when_its_team_scope_is_locked(self):
        self.assertFalse(self.locked())
        self.first.lifecycle_state = RoundLifecycleStates.EVALUATING
        self.first.save()
        self.assertTrue(self.locked())

    def test_a_started_workflow_locks_the_team_scope(self):
        proposal = factories.ProposalFactory(round=self.first)
        models.ProposalWorkflowStepInstance.objects.create(
            proposal=proposal,
            step=present(self.call.workflow_steps.first()).key,
            order=0,
        )
        self.assertTrue(self.locked())

    def test_a_refused_move_names_the_role_as_people_read_it(self):
        reviewer = self.suspended_reviewer()
        self.call.add_user(reviewer, CallRole.REVIEWER)
        response = self.switch(TeamScopes.ROUND, rounds=[self.first])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        [refusal] = response.data["team_scope"]
        self.assertIn("Round reviewer", refusal)
        self.assertNotIn("ROUND.REVIEWER", refusal)

    def grant_on(self, scope, user, role):
        return UserRole.objects.get(
            is_active=True,
            user=user,
            role=role,
            content_type=ContentType.objects.get_for_model(scope),
            object_id=scope.pk,
        )

    def test_to_rounds_keeps_each_roles_expiry(self):
        reviewer = structure_factories.UserFactory()
        until = timezone.now() + timedelta(days=30)
        self.call.add_user(self.user, CallRole.PANEL_MEMBER, expiration_time=until)
        # Moved through the reviewer pool, whose acceptance grants the role.
        self.call.add_user(reviewer, CallRole.REVIEWER, expiration_time=until)
        response = self.switch(TeamScopes.ROUND, rounds=[self.first, self.second])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for call_round in (self.first, self.second):
            for user, role in (
                (self.user, RoundRole.PANEL_MEMBER),
                (reviewer, RoundRole.REVIEWER),
            ):
                self.assertEqual(
                    self.grant_on(call_round, user, role).expiration_time, until
                )

    def test_to_rounds_keeps_each_roles_reason(self):
        self.call.add_user(
            self.user, CallRole.PANEL_MEMBER, grant_reason="Contract EHPC-1"
        )
        response = self.switch(TeamScopes.ROUND, rounds=[self.first, self.second])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for call_round in (self.first, self.second):
            self.assertEqual(
                self.grant_on(
                    call_round, self.user, RoundRole.PANEL_MEMBER
                ).grant_reason,
                "Contract EHPC-1",
            )

    def test_back_to_the_call_keeps_every_rounds_reason(self):
        self.call.team_scope = TeamScopes.ROUND
        self.call.save()
        self.first.add_user(
            self.user, RoundRole.PANEL_MEMBER, grant_reason="Contract EHPC-1"
        )
        self.second.add_user(
            self.user, RoundRole.PANEL_MEMBER, grant_reason="Contract EHPC-2"
        )
        response = self.switch(TeamScopes.CALL)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            set(
                self.grant_on(
                    self.call, self.user, CallRole.PANEL_MEMBER
                ).grant_reason.split("; ")
            ),
            {"Contract EHPC-1", "Contract EHPC-2"},
        )

    def test_back_to_the_call_keeps_the_latest_expiry(self):
        self.call.team_scope = TeamScopes.ROUND
        self.call.save()
        reviewer = structure_factories.UserFactory()
        soon = timezone.now() + timedelta(days=10)
        later = timezone.now() + timedelta(days=30)
        self.first.add_user(self.user, RoundRole.PANEL_MEMBER, expiration_time=soon)
        self.second.add_user(self.user, RoundRole.PANEL_MEMBER, expiration_time=later)
        self.first.add_user(reviewer, RoundRole.REVIEWER, expiration_time=soon)
        self.second.add_user(reviewer, RoundRole.REVIEWER)
        response = self.switch(TeamScopes.CALL)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.grant_on(self.call, self.user, CallRole.PANEL_MEMBER).expiration_time,
            later,
        )
        # One of the reviewer's grants was permanent.
        self.assertIsNone(
            self.grant_on(self.call, reviewer, CallRole.REVIEWER).expiration_time
        )

    def test_to_rounds_cancels_the_open_team_invitations(self):
        customer = self.call.manager.customer
        panel = users_factories.CustomerInvitationFactory(
            scope=self.call, customer=customer, role=CallRole.PANEL_MEMBER
        )
        manager = users_factories.CustomerInvitationFactory(
            scope=self.call, customer=customer, role=CallRole.MANAGER
        )
        group = users_factories.CustomerGroupInvitationFactory(
            scope=self.call, customer=customer, role=CallRole.REVIEWER
        )
        response = self.switch(TeamScopes.ROUND)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        for invitation in (panel, manager, group):
            invitation.refresh_from_db()
        self.assertEqual(panel.state, InvitationState.CANCELED)
        self.assertEqual(manager.state, InvitationState.PENDING)
        self.assertFalse(group.is_active)

    def test_refused_to_rounds_while_the_call_has_none(self):
        call = factories.CallFactory()
        call.add_user(self.manager, CallRole.MANAGER)
        call.add_user(self.user, CallRole.PANEL_MEMBER)
        self.client.force_authenticate(self.manager)
        response = self.client.patch(
            factories.CallFactory.get_protected_url(call),
            {"team_scope": TeamScopes.ROUND},
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        with self.assertRaises(ValidationError):
            call_team.set_team_scope(call, TeamScopes.ROUND)
        call.refresh_from_db()
        self.assertEqual(call.team_scope, TeamScopes.CALL)
        self.assertTrue(call.has_user(self.user, CallRole.PANEL_MEMBER))


class RoundPoolTest(RoundTeamBase):
    """On a call whose team is per round, each round has its own pool."""

    def setUp(self):
        super().setUp()
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.profile = factories.ReviewerProfileFactory(user=self.user)

    def invite(self, **data):
        self.client.force_authenticate(self.manager)
        return self.client.post(
            factories.CallFactory.get_protected_url(self.call, "reviewer-pool"),
            {"reviewer_uuids": [self.profile.uuid.hex], **data},
        )

    def test_an_invitation_names_the_round(self):
        self.assertEqual(self.invite().status_code, status.HTTP_400_BAD_REQUEST)
        response = self.invite(round=self.first.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data[0]["round_uuid"], self.first.uuid.hex)
        entry = models.CallReviewerPool.objects.get(reviewer=self.profile)
        self.assertEqual(entry.round, self.first)

    def test_a_round_is_refused_while_the_team_is_the_calls(self):
        self.call.team_scope = TeamScopes.CALL
        self.call.save()
        response = self.invite(round=self.first.uuid.hex)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_accepting_grants_the_reviewer_role_on_that_round(self):
        entry = factories.CallReviewerPoolFactory(
            call=self.call,
            round=self.first,
            reviewer=self.profile,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        entry.invitation_status = ReviewerPoolInvitationStatuses.ACCEPTED
        entry.save()
        self.assertTrue(self.first.has_user(self.user, RoundRole.REVIEWER))
        self.assertFalse(self.second.has_user(self.user, RoundRole.REVIEWER))
        self.assertFalse(self.call.has_user(self.user, CallRole.REVIEWER))

    def test_a_reviewer_of_one_round_accepts_an_invitation_to_another(self):
        self.profile.is_published = True
        self.profile.save()
        factories.CallReviewerPoolFactory(
            call=self.call, round=self.first, reviewer=self.profile
        )
        invitation = factories.CallReviewerPoolFactory(
            call=self.call,
            round=self.second,
            reviewer=None,
            invited_email=self.user.email,
            invited_user=self.user,
            invitation_status=ReviewerPoolInvitationStatuses.PENDING,
        )
        self.client.force_authenticate(self.user)
        response = self.client.post(
            factories.CallReviewerPoolFactory.get_url(invitation, action="accept"),
            [],
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertEqual(invitation.reviewer, self.profile)
        self.assertTrue(self.second.has_user(self.user, RoundRole.REVIEWER))

    def test_a_reviewer_bids_only_on_their_rounds_proposals(self):
        factories.CallReviewerPoolFactory(
            call=self.call, round=self.first, reviewer=self.profile
        )
        self.client.force_authenticate(self.user)
        submit = reverse("reviewer-bid-submit-bid")
        response = self.client.post(
            submit, {"proposal_uuid": self.in_second.uuid.hex, "bid": "willing"}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(
            submit, {"proposal_uuid": self.in_first.uuid.hex, "bid": "willing"}
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self.client.post(
            reverse("reviewer-bid-bulk-submit"),
            {
                "bids": [
                    {"proposal_uuid": self.in_first.uuid.hex, "bid": "eager"},
                    {"proposal_uuid": self.in_second.uuid.hex, "bid": "eager"},
                ]
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["submitted"], 1)
        self.assertFalse(
            models.ReviewerBid.objects.filter(proposal=self.in_second).exists()
        )
        # A bid left from before the pool was per round.
        bid = models.ReviewerBid.objects.create(
            call=self.call, reviewer=self.profile, proposal=self.in_second, bid="eager"
        )
        url = reverse("reviewer-bid-detail", kwargs={"uuid": bid.uuid.hex})
        response = self.client.patch(url, {"bid": "willing"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_round_reviewer_role_and_its_pool_go_together(self):
        self.first.add_user(self.user, RoundRole.REVIEWER)
        entry = models.CallReviewerPool.objects.get(reviewer=self.profile)
        self.assertEqual(entry.round, self.first)
        self.assertTrue(entry.is_accepted)
        UserRole.objects.get(user=self.user, is_active=True).revoke()
        entry.refresh_from_db()
        self.assertEqual(
            entry.invitation_status, ReviewerPoolInvitationStatuses.DECLINED
        )

    def test_a_rounds_pool_lists_its_own_entries(self):
        factories.CallReviewerPoolFactory(
            call=self.call, round=self.first, reviewer=self.profile
        )
        other = factories.CallReviewerPoolFactory(call=self.call, round=self.second)
        self.client.force_authenticate(self.manager)
        response = self.client.get(
            factories.CallFactory.get_protected_url(self.call, "reviewer-pool"),
            {"round_uuid": self.second.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([row["uuid"] for row in response.data], [other.uuid.hex])

    def test_a_reviewer_is_not_assigned_another_rounds_proposals(self):
        entry = factories.CallReviewerPoolFactory(
            call=self.call, round=self.first, reviewer=self.profile
        )
        self.in_second.state = ProposalStates.IN_REVIEW
        self.in_second.save()
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.CallFactory.get_protected_url(
                self.call, "create-manual-assignment"
            ),
            {
                "reviewer_pool_entry_uuid": entry.uuid.hex,
                "proposal_uuids": [self.in_second.uuid.hex],
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("another round", str(response.data))

    def test_switching_to_rounds_moves_the_pool(self):
        self.call.team_scope = TeamScopes.CALL
        self.call.save()
        entry = factories.CallReviewerPoolFactory(
            call=self.call, reviewer=self.profile, max_assignments=3
        )
        self.call.add_user(self.user, CallRole.REVIEWER)
        call_team.set_team_scope(
            self.call, TeamScopes.ROUND, self.manager, rounds=[self.first, self.second]
        )
        entry.refresh_from_db()
        self.assertEqual(
            entry.invitation_status, ReviewerPoolInvitationStatuses.DECLINED
        )
        for call_round in (self.first, self.second):
            moved = models.CallReviewerPool.objects.get(round=call_round)
            self.assertTrue(moved.is_accepted)
            self.assertEqual(moved.max_assignments, 3)
            self.assertTrue(call_round.has_user(self.user, RoundRole.REVIEWER))
        self.assertFalse(self.call.has_user(self.user, CallRole.REVIEWER))


class RoundPoolReassignTest(RoundTeamBase):
    """A declined assignment goes to a reviewer of the proposal's round."""

    def setUp(self):
        super().setUp()
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        self.of_first = self.pool_entry(self.first)
        self.of_second = self.pool_entry(self.second)
        self.item = factories.AssignmentItemFactory(
            batch=factories.AssignmentBatchFactory(
                call=self.call, reviewer_pool_entry=self.pool_entry(self.first)
            ),
            proposal=self.in_first,
            status=AssignmentItemStatuses.DECLINED,
        )
        self.client.force_authenticate(self.manager)

    def pool_entry(self, call_round):
        return factories.CallReviewerPoolFactory(
            call=self.call,
            round=call_round,
            reviewer=factories.ReviewerProfileFactory(),
            invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
        )

    def test_alternatives_come_from_the_proposals_round(self):
        response = self.client.get(
            factories.AssignmentItemFactory.get_url(self.item, "suggest_alternatives")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            [row["pool_entry_uuid"] for row in response.data["suggestions"]],
            [str(self.of_first.uuid)],
        )

    def suggested(self):
        response = self.client.get(
            factories.AssignmentItemFactory.get_url(self.item, "suggest_alternatives")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        return [row["pool_entry_uuid"] for row in response.data["suggestions"]]

    def test_only_a_standing_conflict_rules_an_alternative_out(self):
        conflict = factories.ConflictOfInterestFactory(
            reviewer=self.of_first.reviewer, proposal=self.in_first
        )
        for coi_status, expected in (
            (COIStatuses.PENDING, []),
            (COIStatuses.RECUSED, []),
            (COIStatuses.WAIVED, [str(self.of_first.uuid)]),
            (COIStatuses.DISMISSED, [str(self.of_first.uuid)]),
        ):
            with self.subTest(status=coi_status):
                conflict.status = coi_status
                conflict.save()
                self.assertEqual(self.suggested(), expected)

    def test_reviewers_with_a_conflict_do_not_use_up_the_limit(self):
        # Ten with a conflict on either side of the one without.
        entries = [self.pool_entry(self.first) for _ in range(21)]
        free = entries[10]
        for entry in [self.of_first, *entries]:
            if entry != free:
                factories.ConflictOfInterestFactory(
                    reviewer=entry.reviewer, proposal=self.in_first
                )
        self.assertEqual(self.suggested(), [str(free.uuid)])

    def test_reassigning_to_another_rounds_reviewer_is_refused(self):
        url = factories.AssignmentItemFactory.get_url(self.item, "reassign")
        response = self.client.post(
            url, {"reviewer_pool_entry_uuid": self.of_second.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        response = self.client.post(
            url, {"reviewer_pool_entry_uuid": self.of_first.uuid.hex}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class RoundReviewLimitTest(RoundTeamBase):
    """A review given directly counts against the reviewer's entry in the
    pool of the proposal's round."""

    def setUp(self):
        super().setUp()
        CallRole.MANAGER.add_permission(PermissionEnum.MANAGE_PROPOSAL_REVIEW)
        profile = factories.ReviewerProfileFactory(user=self.user)
        for call_round, limit in ((self.second, 1), (self.first, 5)):
            factories.CallReviewerPoolFactory(
                call=self.call,
                round=call_round,
                reviewer=profile,
                invitation_status=ReviewerPoolInvitationStatuses.ACCEPTED,
                max_assignments=limit,
            )
        # The other round's entry comes first in the pool's ordering.
        models.CallReviewerPool.objects.filter(round=self.first).update(
            invited_at=timezone.now() + timedelta(minutes=1)
        )
        factories.ReviewFactory(
            proposal=factories.ProposalFactory(
                round=self.second, state=ProposalStates.SUBMITTED
            ),
            reviewer=self.user,
            state=models.Review.States.IN_REVIEW,
        )

    def test_the_limit_of_the_proposals_round_counts(self):
        self.client.force_authenticate(self.manager)
        response = self.client.post(
            factories.ReviewFactory.get_list_url(),
            {
                "proposal": factories.ProposalFactory.get_url(self.in_second),
                "reviewer": structure_factories.UserFactory.get_url(self.user),
            },
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("override_workload_limit", str(response.data))
