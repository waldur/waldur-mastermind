"""The proposal team: who manages it, and when it may change.

The principal investigator of a proposal is its proposal manager. A proposal
needs at least one to be submitted and keeps at least one; the manager role is
granted and revoked by the proposal's managers and by whoever oversees the
call. Once submitted, the team is frozen for the applicant, and every change
an overseer or staff makes is logged on the proposal.
"""

from datetime import timedelta

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test
from rest_framework.exceptions import ValidationError

from waldur_core.core.enums import ReviewStates
from waldur_core.core.tests.helpers import ApiTestCaseHost
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions import tasks as permissions_tasks
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CallRole, ProposalRole
from waldur_core.permissions.models import Role, UserRole
from waldur_core.permissions.tests.factories import rename_role
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users import models as users_models
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories as users_factories
from waldur_mastermind.proposal import handlers, models
from waldur_mastermind.proposal import permissions as proposal_permissions
from waldur_mastermind.proposal.enums import ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures

MANAGER = RoleEnum.PROPOSAL_MANAGER
MEMBER = RoleEnum.PROPOSAL_MEMBER


class ProposalTeamMixin(ApiTestCaseHost):
    def setUp(self):
        super().setUp()
        # Mirrors permissions.yaml.
        for permission in (
            PermissionEnum.MANAGE_PROPOSAL,
            PermissionEnum.UPDATE_PROPOSAL,
            PermissionEnum.UPDATE_PROPOSAL_PERMISSION,
            PermissionEnum.DELETE_PROPOSAL_PERMISSION,
        ):
            ProposalRole.MANAGER.add_permission(permission)
        self.fixture = fixtures.ProposalFixture()
        self.proposal = self.fixture.proposal
        self.applicant = self.proposal.created_by
        self.proposal.add_user(self.applicant, ProposalRole.MANAGER)
        self.member = structure_factories.UserFactory(email="member@example.com")
        self.proposal.add_user(self.member, ProposalRole.MEMBER)
        self.other_member = structure_factories.UserFactory()
        self.proposal.add_user(self.other_member, ProposalRole.MEMBER)
        self.staff = structure_factories.UserFactory(is_staff=True)

    def _url(self, action):
        return factories.ProposalFactory.get_url(self.proposal, action=action)

    def _post(self, action, user, role, as_user, **extra):
        self.client.force_authenticate(as_user)
        return self.client.post(
            self._url(action), {"user": user.uuid.hex, "role": role, **extra}
        )

    def _grant(self, user, role, as_user=None):
        return self._post("add_user", user, role, as_user or self.applicant)

    def _revoke(self, user, role, as_user=None):
        return self._post("delete_user", user, role, as_user or self.applicant)

    def _update(self, user, role, as_user=None):
        return self._post(
            "update_user",
            user,
            role,
            as_user or self.applicant,
            expiration_time="2099-01-01",
        )

    def _submit_proposal(self):
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save()

    def _is_manager(self, user):
        return self.proposal.has_user(user, ProposalRole.MANAGER)


class SubmissionNeedsManagerTest(ProposalTeamMixin, test.APITestCase):
    def _drop_all_managers(self):
        self.proposal.remove_user(self.applicant, ProposalRole.MANAGER)

    def test_can_submit_explains_a_missing_manager(self):
        self._drop_all_managers()
        can_submit, reason = self.proposal.can_submit()
        self.assertFalse(can_submit)
        self.assertEqual(reason, models.missing_proposal_manager_message())

    def test_can_submit_with_a_manager(self):
        self.assertEqual(self.proposal.can_submit(), (True, None))

    def test_expired_manager_does_not_count(self):
        self.proposal.remove_user(self.applicant, ProposalRole.MANAGER)
        self.proposal.add_user(self.member, ProposalRole.MANAGER)
        self.proposal.remove_user(self.member, ProposalRole.MANAGER)
        self.assertFalse(self.proposal.can_submit()[0])

    def test_serialized_can_submit_reports_a_missing_manager(self):
        self._drop_all_managers()
        self.client.force_authenticate(self.staff)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["can_submit"],
            {
                "can_submit": False,
                "error": models.missing_proposal_manager_message(),
                "code": None,
                "unanswered_questions": None,
            },
        )

    def test_submit_is_refused_without_a_manager(self):
        self._drop_all_managers()
        # The author off the team no longer submits it; staff is told why not.
        self.client.force_authenticate(self.staff)
        response = self.client.post(self._url("submit"))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn(models.missing_proposal_manager_message(), str(response.data))


class LastManagerTest(ProposalTeamMixin, test.APITestCase):
    def test_staff_cannot_revoke_the_last_manager(self):
        response = self._revoke(self.applicant, MANAGER, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self._is_manager(self.applicant))

    def test_call_manager_cannot_revoke_the_last_manager(self):
        response = self._revoke(
            self.applicant, MANAGER, as_user=self.fixture.call_manager
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self._is_manager(self.applicant))

    def test_a_manager_may_be_revoked_while_another_remains(self):
        self.proposal.add_user(self.member, ProposalRole.MANAGER)
        response = self._revoke(self.applicant, MANAGER, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self._is_manager(self.applicant))

    def test_revoking_other_roles_is_not_affected(self):
        response = self._revoke(self.member, MEMBER, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


class RoleNamesInRefusalsTest(ProposalTeamMixin, test.APITestCase):
    """The refusals name the roles as the deployment does."""

    def _rename_roles(self):
        rename_role(ProposalRole.MANAGER, "Lead applicant")
        rename_role(ProposalRole.ADMIN, "Co-applicant")
        rename_role(CallRole.MANAGER, "Programme officer")

    def test_shipped_names_read_as_usual(self):
        self.assertEqual(
            handlers.team_frozen_message(),
            "The proposal team cannot be changed once the proposal is submitted. "
            "Ask the call manager to change it.",
        )
        self.assertEqual(
            handlers.only_managers_message(),
            "Only the proposal manager or the call manager may grant or revoke "
            "the proposal manager and proposal administrator roles.",
        )
        self.assertEqual(
            handlers.evaluator_joins_message(),
            "This person evaluates the call's proposals. Ask the call manager to "
            "add them to the team of a submitted proposal.",
        )
        self.assertEqual(
            handlers.last_manager_message(),
            "A proposal must keep at least one proposal manager. Grant the role "
            "to someone else first.",
        )
        self.assertEqual(
            models.missing_proposal_manager_message(),
            "A proposal needs at least one proposal manager to be submitted. "
            "Grant the proposal manager role to one of the team members.",
        )

    def test_renamed_roles_are_named_in_every_message(self):
        self._rename_roles()
        self.assertEqual(
            handlers.only_managers_message(),
            "Only the Lead applicant or the Programme officer may grant or revoke "
            "the Lead applicant and Co-applicant roles.",
        )
        self.assertIn("Ask the Programme officer", handlers.evaluator_joins_message())

    def test_can_submit_names_the_renamed_manager(self):
        self._rename_roles()
        self.proposal.remove_user(self.applicant, ProposalRole.MANAGER)
        self.client.force_authenticate(self.staff)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))
        error = response.data["can_submit"]["error"]
        self.assertIn("at least one Lead applicant", error)
        self.assertNotIn("proposal manager", error)

    def _list_drafts_without_manager(self, count):
        for _ in range(count):
            factories.ProposalFactory(round=self.fixture.round)
        with CaptureQueriesContext(connection) as captured:
            response = self.client.get(
                factories.ProposalFactory.get_list_url(),
                {"field": ["uuid", "can_submit"]},
            )
        errors = [str(row["can_submit"]["error"]) for row in response.data]
        named = sum("at least one Lead applicant" in error for error in errors)
        return named, len(captured.captured_queries)

    def test_listing_looks_the_managers_name_up_once(self):
        self._rename_roles()
        self.client.force_authenticate(self.staff)
        named, queries = self._list_drafts_without_manager(2)
        self.assertGreaterEqual(named, 2)
        self.assertEqual(self._list_drafts_without_manager(5), (named + 5, queries))

    def test_last_manager_refusal_names_the_renamed_manager(self):
        self._rename_roles()
        response = self._revoke(self.applicant, MANAGER, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("at least one Lead applicant", str(response.data))

    def test_frozen_team_refusal_names_the_renamed_call_manager(self):
        self._rename_roles()
        self._submit_proposal()
        response = self._revoke(self.member, MEMBER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Ask the Programme officer to change it", str(response.data))


class WhoManagesManagersTest(ProposalTeamMixin, test.APITestCase):
    """On a draft, the proposal manager role is granted and revoked by the
    proposal's managers, by whoever oversees the call, and by staff."""

    def test_manager_may_grant_and_revoke_manager(self):
        response = self._grant(self.member, MANAGER)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self._revoke(self.member, MANAGER)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self._is_manager(self.member))

    def test_manager_cannot_revoke_themselves(self):
        self.proposal.add_user(self.member, ProposalRole.MANAGER)
        response = self._revoke(self.applicant, MANAGER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self._is_manager(self.applicant))

    def test_member_cannot_grant_manager(self):
        response = self._grant(self.other_member, MANAGER, as_user=self.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_member_cannot_revoke_manager(self):
        self.proposal.add_user(self.other_member, ProposalRole.MANAGER)
        response = self._revoke(self.other_member, MANAGER, as_user=self.member)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_team_permission_without_the_manager_role_cannot_grant_manager(self):
        # A role carrying the team permission manages the rest of the team,
        # but not who manages the proposal.
        editor_role = Role.objects.create(
            name="PROPOSAL.EDITOR",
            content_type=ProposalRole.MANAGER.content_type,
        )
        editor_role.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        editor = structure_factories.UserFactory()
        self.proposal.add_user(editor, editor_role)

        response = self._grant(self.other_member, MANAGER, as_user=editor)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self._is_manager(self.other_member))

        outsider = structure_factories.UserFactory()
        response = self._grant(outsider, MEMBER, as_user=editor)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_call_manager_may_grant_and_revoke_manager_on_a_draft(self):
        call_manager = self.fixture.call_manager
        response = self._grant(self.member, MANAGER, as_user=call_manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self._revoke(self.applicant, MANAGER, as_user=call_manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self._is_manager(self.applicant))
        self.assertTrue(self._is_manager(self.member))

    def test_call_organiser_may_grant_and_revoke_manager_on_a_draft(self):
        organiser = self.fixture.call_organizer_user
        response = self._grant(self.member, MANAGER, as_user=organiser)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self._revoke(self.applicant, MANAGER, as_user=organiser)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self._is_manager(self.member))

    def test_call_manager_manages_members_on_a_draft(self):
        call_manager = self.fixture.call_manager
        outsider = structure_factories.UserFactory()
        response = self._grant(outsider, MEMBER, as_user=call_manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self._revoke(self.member, MEMBER, as_user=call_manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def test_manager_removes_and_re_roles_a_member(self):
        response = self._update(self.member, MEMBER)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self._revoke(self.member, MEMBER)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.proposal.has_user(self.member, ProposalRole.MEMBER))
        response = self._grant(self.member, RoleEnum.PROPOSAL_ADMIN)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_member_cannot_manage_the_team(self):
        outsider = structure_factories.UserFactory()
        self.assertEqual(
            self._grant(outsider, MEMBER, as_user=self.member).status_code,
            status.HTTP_403_FORBIDDEN,
        )
        self.assertEqual(
            self._revoke(self.other_member, MEMBER, as_user=self.member).status_code,
            status.HTTP_403_FORBIDDEN,
        )

    def test_call_manager_cannot_make_themselves_manager(self):
        call_manager = self.fixture.call_manager
        response = self._grant(call_manager, MANAGER, as_user=call_manager)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_reviewer_cannot_grant_manager(self):
        response = self._grant(self.member, MANAGER, as_user=self.fixture.reviewer_1)
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_staff_may_grant_manager(self):
        response = self._grant(self.member, MANAGER, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_overseer_helper(self):
        helper = proposal_permissions.oversees_proposal_call
        self.assertTrue(helper(self.staff, self.proposal))
        self.assertTrue(helper(self.fixture.call_manager, self.proposal))
        self.assertTrue(helper(self.fixture.call_organizer_user, self.proposal))
        self.assertFalse(helper(self.fixture.reviewer_1, self.proposal))
        self.assertFalse(helper(self.applicant, self.proposal))
        self.assertFalse(helper(None, self.proposal))


class ManagerInvitationTest(ProposalTeamMixin, test.APITestCase):
    def _invite(self, role, as_user):
        self.client.force_authenticate(as_user)
        return self.client.post(
            users_factories.InvitationBaseFactory.get_list_url(),
            {
                "email": "invitee@example.com",
                "scope": factories.ProposalFactory.get_url(self.proposal),
                "role": role.uuid.hex,
            },
        )

    def _invitation(self, role, created_by):
        return users_models.Invitation.objects.create(
            scope=self.proposal,
            customer=self.proposal.project.customer,
            role=role,
            email="invitee@example.com",
            created_by=created_by,
        )

    def _accept(self, invitation):
        invitee = structure_factories.UserFactory(email=invitation.email)
        self.client.force_authenticate(invitee)
        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "accept")
        )
        return invitee, response

    def test_manager_may_invite_a_manager(self):
        response = self._invite(ProposalRole.MANAGER, self.applicant)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_team_permission_without_the_manager_role_cannot_invite_a_manager(self):
        editor_role = Role.objects.create(
            name="PROPOSAL.EDITOR",
            content_type=ProposalRole.MANAGER.content_type,
        )
        editor_role.add_permission(PermissionEnum.MANAGE_PROPOSAL)
        editor = structure_factories.UserFactory()
        self.proposal.add_user(editor, editor_role)

        response = self._invite(ProposalRole.MANAGER, editor)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_invitation_by_a_former_manager_is_accepted(self):
        # The inviter's authority is checked once, when the invitation is
        # created; it stays valid after they stop being a manager.
        former = structure_factories.UserFactory()
        self.proposal.add_user(former, ProposalRole.MANAGER)
        response = self._invite(ProposalRole.MANAGER, former)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.proposal.remove_user(former, ProposalRole.MANAGER)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self._is_manager(invitee))

    def test_invitation_by_a_manager_is_accepted(self):
        invitation = self._invitation(ProposalRole.MANAGER, self.applicant)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self._is_manager(invitee))

    def test_call_manager_invites_on_a_draft(self):
        response = self._invite(ProposalRole.MEMBER, self.fixture.call_manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_call_overseers_invite_after_submission(self):
        self._submit_proposal()
        for overseer in (self.fixture.call_manager, self.fixture.call_organizer_user):
            response = self._invite(ProposalRole.MANAGER, overseer)
            self.assertEqual(
                response.status_code, status.HTTP_201_CREATED, response.data
            )
            users_models.Invitation.objects.all().delete()

    def test_invitation_by_a_call_manager_is_accepted_after_submission(self):
        self._submit_proposal()
        invitation = self._invitation(ProposalRole.MEMBER, self.fixture.call_manager)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.proposal.has_user(invitee, ProposalRole.MEMBER))

    def test_overseer_invitation_is_accepted_after_they_stop_overseeing(self):
        # Whether the inviter oversaw the call is judged when they invited.
        self._submit_proposal()
        call_manager = self.fixture.call_manager
        response = self._invite(ProposalRole.MEMBER, call_manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertTrue(invitation.inviter_oversees_scope)
        self.fixture.call.remove_user(call_manager)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.proposal.has_user(invitee, ProposalRole.MEMBER))

    def test_applicant_invitation_is_refused_after_submission(self):
        response = self._invite(ProposalRole.MEMBER, self.applicant)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        self.assertIs(invitation.inviter_oversees_scope, False)
        self._submit_proposal()
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.has_user(invitee))

    def test_unrecorded_invitation_falls_back_to_current_standing(self):
        # Invitations created before the inviter's standing was recorded.
        self._submit_proposal()
        call_manager = self.fixture.call_manager
        invitation = self._invitation(ProposalRole.MEMBER, call_manager)
        self.assertIsNone(invitation.inviter_oversees_scope)
        self.fixture.call.remove_user(call_manager)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.has_user(invitee))

    def _act(self, invitation, action, as_user):
        self.client.force_authenticate(as_user)
        return self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, action)
        )

    def _made_on_the_draft(self, state=InvitationState.PENDING):
        """An invitation of the applicant's, the proposal submitted since."""
        response = self._invite(ProposalRole.MEMBER, self.applicant)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        invitation.state = state
        invitation.save(update_fields=["state"])
        self._submit_proposal()
        return invitation

    def test_one_resent_by_an_overseer_is_accepted_after_submission(self):
        for state in (
            InvitationState.EXPIRED,
            InvitationState.CANCELED,
            InvitationState.PENDING,
        ):
            for name in ("staff", "call_manager", "call_organizer_user"):
                with self.subTest(state=state, by=name):
                    overseer = (
                        self.staff if name == "staff" else getattr(self.fixture, name)
                    )
                    invitation = self._made_on_the_draft(state)

                    response = self._act(invitation, "send", overseer)
                    self.assertEqual(response.status_code, status.HTTP_200_OK)
                    invitation.refresh_from_db()
                    invitee, response = self._accept(invitation)

                    self.assertEqual(
                        response.status_code, status.HTTP_200_OK, response.data
                    )
                    # The change is logged as theirs who admitted it.
                    grant = UserRole.objects.get(scope=self.proposal, user=invitee)
                    self.assertEqual(grant.created_by, overseer)
                    invitee.delete()
                    invitation.delete()
                    self.proposal.state = ProposalStates.DRAFT
                    self.proposal.save(update_fields=["state"])

    def test_one_resent_by_the_applicant_stays_refused_after_submission(self):
        invitation = self._made_on_the_draft()
        response = self._act(invitation, "send", self.applicant)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.has_user(invitee))

    def test_the_applicant_does_not_revive_one_after_submission(self):
        for state in (InvitationState.EXPIRED, InvitationState.CANCELED):
            invitation = self._invitation(ProposalRole.MEMBER, self.applicant)
            invitation.state = state
            invitation.save(update_fields=["state"])
            self._submit_proposal()
            response = self._act(invitation, "send", self.applicant)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_the_applicant_repeating_the_mail_keeps_an_overseers_invitation(self):
        self._submit_proposal()
        response = self._invite(ProposalRole.MEMBER, self.fixture.call_manager)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        self._act(invitation, "send", self.applicant)
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(self.proposal.has_user(invitee, ProposalRole.MEMBER))

    def test_an_edit_rests_on_the_editor(self):
        call_manager = self.fixture.call_manager
        response = self._invite(ProposalRole.MEMBER, call_manager)
        invitation = users_models.Invitation.objects.get(uuid=response.data["uuid"])
        url = users_factories.InvitationBaseFactory.get_url(invitation)
        self.client.force_authenticate(self.applicant)

        # Saved as it was, it is still the call manager's.
        self.client.patch(url, {"email": invitation.email})
        invitation.refresh_from_db()
        self.assertTrue(invitation.inviter_oversees_scope)

        response = self.client.patch(url, {"email": "other@example.com"})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertFalse(invitation.inviter_oversees_scope)
        self.assertEqual(invitation.created_by, self.applicant)
        self._submit_proposal()
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def _listed(self, user):
        self.client.force_authenticate(user)
        response = self.client.get(users_factories.InvitationBaseFactory.get_list_url())
        return {row["uuid"] for row in response.data}

    def test_overseers_see_and_cancel_the_invitations_of_their_calls_proposals(self):
        invitation = self._invitation(ProposalRole.MEMBER, self.applicant)
        other = factories.ProposalFactory()
        users_models.Invitation.objects.create(
            scope=other,
            customer=self.proposal.project.customer,
            role=ProposalRole.MEMBER,
            email="other@example.com",
            created_by=self.applicant,
        )
        for overseer in (self.fixture.call_manager, self.fixture.call_organizer_user):
            self.assertEqual(self._listed(overseer), {invitation.uuid.hex})
        for outsider in (self.fixture.reviewer_1, self.member):
            self.assertEqual(self._listed(outsider), set())

        response = self._act(invitation, "cancel", self.fixture.call_manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)

    def _delete(self, invitation, as_user):
        self.client.force_authenticate(as_user)
        return self.client.delete(
            users_factories.InvitationBaseFactory.get_url(invitation)
        )

    def _withdraw(self, invitation, how, as_user):
        if how == "cancel":
            return self._act(invitation, "cancel", as_user)
        return self._delete(invitation, as_user)

    def _invited_by(self, user):
        response = self._invite(ProposalRole.MEMBER, user)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return users_models.Invitation.objects.get(uuid=response.data["uuid"])

    def test_the_applicant_does_not_withdraw_an_overseers_after_submission(self):
        self._submit_proposal()
        for inviter in (self.staff, self.fixture.call_manager):
            for how in ("cancel", "delete"):
                with self.subTest(inviter=inviter, how=how):
                    invitation = self._invited_by(inviter)
                    response = self._withdraw(invitation, how, self.applicant)
                    self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
                    self.assertIn(handlers.team_frozen_message(), str(response.data))
                    invitation.refresh_from_db()
                    self.assertEqual(invitation.state, InvitationState.PENDING)
                    self.assertTrue(invitation.inviter_oversees_scope)
                    invitation.delete()

    def test_overseers_withdraw_an_overseers_after_submission(self):
        # Also once the award is accepted, when nobody changes the team.
        for state in (ProposalStates.SUBMITTED, ProposalStates.ACCEPTED):
            for user in (
                self.staff,
                self.fixture.call_manager,
                self.fixture.call_organizer_user,
            ):
                for how in ("cancel", "delete"):
                    with self.subTest(state=state, user=user, how=how):
                        self._submit_proposal()
                        invitation = self._invited_by(self.fixture.call_manager)
                        self.proposal.state = state
                        self.proposal.save()
                        response = self._withdraw(invitation, how, user)
                        self.assertTrue(status.is_success(response.status_code))
                        users_models.Invitation.objects.all().delete()

    def test_the_applicant_withdraws_an_overseers_on_a_draft(self):
        for how in ("cancel", "delete"):
            with self.subTest(how=how):
                invitation = self._invited_by(self.fixture.call_manager)
                response = self._withdraw(invitation, how, self.applicant)
                self.assertTrue(status.is_success(response.status_code))
                users_models.Invitation.objects.all().delete()

    def test_the_applicant_withdraws_their_own_at_any_time(self):
        for submitted in (False, True):
            for how in ("cancel", "delete"):
                with self.subTest(submitted=submitted, how=how):
                    self.proposal.state = ProposalStates.DRAFT
                    self.proposal.save()
                    invitation = self._invited_by(self.applicant)
                    if submitted:
                        self._submit_proposal()
                    response = self._withdraw(invitation, how, self.applicant)
                    self.assertTrue(status.is_success(response.status_code))
                    users_models.Invitation.objects.all().delete()

    def test_a_call_manager_on_the_team_does_not_oversee_its_invitations(self):
        self._invitation(ProposalRole.MEMBER, self.applicant)
        call_manager = self.fixture.call_manager
        self.proposal.add_user(call_manager, ProposalRole.MEMBER)
        self.assertEqual(self._listed(call_manager), set())

    def test_reviewer_cannot_invite(self):
        response = self._invite(ProposalRole.MEMBER, self.fixture.reviewer_1)
        self.assertIn(
            response.status_code,
            (status.HTTP_400_BAD_REQUEST, status.HTTP_404_NOT_FOUND),
        )
        self.assertFalse(users_models.Invitation.objects.exists())

    def test_invitations_are_refused_after_submission(self):
        self._submit_proposal()
        for role in (ProposalRole.MANAGER, ProposalRole.MEMBER):
            response = self._invite(role, self.applicant)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_pending_invitation_cannot_be_accepted_after_submission(self):
        invitation = self._invitation(ProposalRole.MEMBER, self.applicant)
        self._submit_proposal()
        invitee, response = self._accept(invitation)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.has_user(invitee))

    def test_permission_request_for_manager_needs_a_manager_to_approve(self):
        group_invitation = users_models.GroupInvitation.objects.create(
            scope=self.proposal,
            customer=self.proposal.project.customer,
            role=ProposalRole.MANAGER,
            created_by=self.applicant,
        )
        requester = structure_factories.UserFactory()
        permission_request = users_models.PermissionRequest.objects.create(
            invitation=group_invitation,
            created_by=requester,
            state=ReviewStates.PENDING,
        )
        with self.assertRaises(ValidationError):
            permission_request.approve(self.member, "")
        self.assertFalse(self._is_manager(requester))

        permission_request.refresh_from_db()
        permission_request.approve(self.applicant, "")
        self.assertTrue(self._is_manager(requester))


class TeamFrozenAfterSubmissionTest(ProposalTeamMixin, test.APITestCase):
    def setUp(self):
        super().setUp()
        self.co_manager = structure_factories.UserFactory()
        self.proposal.add_user(self.co_manager, ProposalRole.MANAGER)
        self._submit_proposal()

    def test_manager_cannot_change_managers(self):
        self.assertEqual(
            self._grant(self.member, MANAGER).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self._revoke(self.co_manager, MANAGER).status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertTrue(self._is_manager(self.co_manager))

    def test_manager_cannot_change_members(self):
        outsider = structure_factories.UserFactory()
        response = self._grant(outsider, MEMBER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(self.proposal.has_user(outsider))

    def test_staff_may_change_the_team(self):
        self.assertEqual(
            self._revoke(self.member, MEMBER, as_user=self.staff).status_code,
            status.HTTP_200_OK,
        )
        self.assertEqual(
            self._grant(self.member, MANAGER, as_user=self.staff).status_code,
            status.HTTP_201_CREATED,
        )

    def test_call_manager_may_change_managers(self):
        call_manager = self.fixture.call_manager
        self.assertEqual(
            self._grant(self.member, MANAGER, as_user=call_manager).status_code,
            status.HTTP_201_CREATED,
        )
        self.assertEqual(
            self._revoke(self.co_manager, MANAGER, as_user=call_manager).status_code,
            status.HTTP_200_OK,
        )

    def test_call_organiser_may_change_managers(self):
        response = self._grant(
            self.member, MANAGER, as_user=self.fixture.call_organizer_user
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)

    def test_call_manager_may_change_members(self):
        response = self._revoke(self.member, MEMBER, as_user=self.fixture.call_manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertFalse(self.proposal.has_user(self.member, ProposalRole.MEMBER))

    def test_manager_cannot_remove_members(self):
        response = self._revoke(self.member, MEMBER)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(self.proposal.has_user(self.member, ProposalRole.MEMBER))


class TeamChangeEventTest(ProposalTeamMixin, test.APITestCase):
    """Each team change is logged once, as the generic role event.

    On a proposal the event also says which state the proposal was in and
    whether the change happened after submission.
    """

    def setUp(self):
        super().setUp()
        self.call_manager = self.fixture.call_manager
        self._submit_proposal()
        self.since = timezone.now()

    def _events(self):
        return Event.objects.filter(created__gte=self.since).order_by("created")

    def test_call_manager_grant_and_revoke_log_one_event_each(self):
        response = self._grant(self.member, MANAGER, as_user=self.call_manager)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        response = self._revoke(self.applicant, MANAGER, as_user=self.call_manager)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        granted, revoked = self._events()
        self.assertEqual(granted.event_type, EventType.ROLE_GRANTED)
        self.assertEqual(revoked.event_type, EventType.ROLE_REVOKED)
        for event in (granted, revoked):
            self.assertTrue(event.context["after_submission"])
            self.assertEqual(event.context["proposal_state"], ProposalStates.SUBMITTED)
            self.assertEqual(event.context["scope_uuid"], self.proposal.uuid.hex)
            self.assertEqual(event.context["role_name"], MANAGER)
            self.assertEqual(event.context["user_uuid"], self.call_manager.uuid.hex)
            self.assertIn(f"in {self.proposal.name} (after submission).", event.message)
            self.assertIn("Proposal manager", event.message)
            self.assertNotIn(MANAGER, event.message)
        self.assertEqual(granted.context["affected_user_uuid"], self.member.uuid.hex)
        self.assertEqual(revoked.context["affected_user_uuid"], self.applicant.uuid.hex)

    def test_event_is_filed_on_the_proposal_feed(self):
        self._grant(self.member, MANAGER, as_user=self.call_manager)
        (event,) = self._events()
        self.assertIn(
            self.proposal, [feed.scope for feed in Feed.objects.filter(event=event)]
        )

    def test_staff_expiry_update_and_revoke_log_one_event_each(self):
        self._update(self.member, MEMBER, as_user=self.staff)
        self._revoke(self.member, MEMBER, as_user=self.staff)
        updated, revoked = self._events()
        self.assertEqual(updated.event_type, EventType.ROLE_UPDATED)
        self.assertTrue(updated.context["after_submission"])
        self.assertIn(f"in {self.proposal.name} (after submission) is", updated.message)
        self.assertEqual(revoked.event_type, EventType.ROLE_REVOKED)
        self.assertEqual(revoked.context["role_name"], MEMBER)
        self.assertEqual(revoked.context["user_uuid"], self.staff.uuid.hex)

    def test_accepted_invitation_is_logged_on_the_inviters_authority(self):
        invitee = structure_factories.UserFactory(email="late@example.com")
        invitation = users_models.Invitation.objects.create(
            scope=self.proposal,
            customer=self.proposal.project.customer,
            role=ProposalRole.MANAGER,
            email=invitee.email,
            created_by=self.call_manager,
        )
        self.client.force_authenticate(invitee)
        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "accept")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

        (event,) = self._events().filter(event_type=EventType.ROLE_GRANTED)
        self.assertEqual(event.context["affected_user_uuid"], invitee.uuid.hex)
        self.assertEqual(event.context["user_uuid"], self.call_manager.uuid.hex)
        self.assertTrue(event.context["after_submission"])

    def test_approved_permission_request_is_logged_with_the_approver(self):
        requester = structure_factories.UserFactory()
        group_invitation = users_models.GroupInvitation.objects.create(
            scope=self.proposal,
            customer=self.proposal.project.customer,
            role=ProposalRole.MANAGER,
            created_by=self.call_manager,
        )
        permission_request = users_models.PermissionRequest.objects.create(
            invitation=group_invitation,
            created_by=requester,
            state=ReviewStates.PENDING,
        )
        permission_request.approve(self.call_manager, "")

        (event,) = self._events().filter(event_type=EventType.ROLE_GRANTED)
        self.assertEqual(event.context["affected_user_uuid"], requester.uuid.hex)
        self.assertEqual(event.context["user_uuid"], self.call_manager.uuid.hex)
        self.assertTrue(event.context["after_submission"])

    def test_draft_change_logs_one_event_not_after_submission(self):
        self.proposal.state = ProposalStates.DRAFT
        self.proposal.save()
        self.since = timezone.now()
        self.assertEqual(
            self._grant(self.member, MANAGER).status_code, status.HTTP_201_CREATED
        )
        (event,) = self._events()
        self.assertEqual(event.event_type, EventType.ROLE_GRANTED)
        self.assertFalse(event.context["after_submission"])
        self.assertEqual(event.context["proposal_state"], ProposalStates.DRAFT)
        self.assertNotIn("after submission", event.message)
        self.assertIn(f"in {self.proposal.name}.", event.message)


class ExpiryKeepsLastManagerTest(ProposalTeamMixin, test.APITestCase):
    def _expire(self, user, role):
        UserRole.objects.filter(scope=self.proposal, user=user, role=role).update(
            expiration_time=timezone.now() - timedelta(minutes=1)
        )

    def test_last_manager_is_not_expired(self):
        self._expire(self.applicant, ProposalRole.MANAGER)
        permissions_tasks.check_expired_permissions()
        self.assertTrue(self._is_manager(self.applicant))

    def test_one_of_two_expiring_managers_is_kept(self):
        self.proposal.add_user(self.member, ProposalRole.MANAGER)
        self._expire(self.applicant, ProposalRole.MANAGER)
        self._expire(self.member, ProposalRole.MANAGER)
        permissions_tasks.check_expired_permissions()
        self.assertEqual(
            UserRole.objects.filter(
                scope=self.proposal, is_active=True, role=ProposalRole.MANAGER
            ).count(),
            1,
        )

    def test_manager_expires_while_another_remains(self):
        self.proposal.add_user(self.member, ProposalRole.MANAGER)
        self._expire(self.applicant, ProposalRole.MANAGER)
        permissions_tasks.check_expired_permissions()
        self.assertFalse(self._is_manager(self.applicant))

    def test_other_draft_roles_still_expire(self):
        self._expire(self.member, ProposalRole.MEMBER)
        permissions_tasks.check_expired_permissions()
        self.assertFalse(self.proposal.has_user(self.member, ProposalRole.MEMBER))


class OwnProposalRoleTest(ProposalTeamMixin, test.APITestCase):
    """Nobody changes their own proposal role, staff included."""

    def setUp(self):
        super().setUp()
        self.proposal.add_user(self.staff, ProposalRole.MEMBER)
        # Another manager remains, so the last-manager rule is not what refuses.
        self.proposal.add_user(self.member, ProposalRole.MANAGER)

    def _assert_refused_in_any_state(self, check):
        check()
        self._submit_proposal()
        check()

    def test_staff_cannot_grant_themselves_a_role(self):
        def check():
            response = self._grant(self.staff, MANAGER, as_user=self.staff)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertFalse(self._is_manager(self.staff))

        self._assert_refused_in_any_state(check)

    def test_staff_cannot_revoke_their_own_role(self):
        def check():
            response = self._revoke(self.staff, MEMBER, as_user=self.staff)
            self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertTrue(self.proposal.has_user(self.staff, ProposalRole.MEMBER))

        self._assert_refused_in_any_state(check)

    def test_staff_creating_a_proposal_becomes_its_manager(self):
        self.client.force_authenticate(self.staff)
        response = self.client.post(
            factories.ProposalFactory.get_list_url(),
            {
                "name": "Staff proposal",
                "round_uuid": self.fixture.round.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        proposal = models.Proposal.objects.get(uuid=response.data["uuid"])
        self.assertTrue(proposal.has_user(self.staff, ProposalRole.MANAGER))
