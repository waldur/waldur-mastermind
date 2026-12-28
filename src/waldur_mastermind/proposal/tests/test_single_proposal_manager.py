"""Calls keeping one proposal manager per proposal
(``Call.single_proposal_manager``): granting the role hands the proposal over."""

from datetime import timedelta
from unittest import mock

from django.core import mail
from django.core.exceptions import ValidationError
from django.db import transaction
from django.test import override_settings
from django.utils import timezone
from rest_framework import status, test
from rest_framework.exceptions import ValidationError as DRFValidationError

from waldur_core.core.middleware import skip_side_effects
from waldur_core.core.models import Notification
from waldur_core.core.tests.concurrency import (
    assert_lock_order,
    capture_row_locks,
    inject_before_lock,
    run_concurrently,
)
from waldur_core.logging.enums import EventType
from waldur_core.logging.models import Event, Feed
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import ProposalRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import Invitation
from waldur_core.users.tests import factories as users_factories
from waldur_mastermind.proposal import (
    activity,
    call_transfer,
    models,
    rankings,
    resubmissions,
    utils,
)
from waldur_mastermind.proposal.enums import COIStatuses, ProposalStates
from waldur_mastermind.proposal.tests import factories, fixtures

FIELD = "single_proposal_manager"


class SingleManagerMixin:
    client: test.APIClient

    def setUp(self):
        for permission in (
            PermissionEnum.MANAGE_PROPOSAL,
            PermissionEnum.UPDATE_PROPOSAL,
            PermissionEnum.UPDATE_PROPOSAL_PERMISSION,
            PermissionEnum.DELETE_PROPOSAL_PERMISSION,
        ):
            ProposalRole.MANAGER.add_permission(permission)
        self.fixture = fixtures.ProposalFixture()
        self.call = self.fixture.call
        self.proposal = self.fixture.proposal
        self.old = self.proposal.created_by
        self.proposal.add_user(self.old, ProposalRole.MANAGER)
        self.new = structure_factories.UserFactory()
        self.staff = structure_factories.UserFactory(is_staff=True)
        self.set_flag(True)

    def set_flag(self, value):
        self.call.single_proposal_manager = value
        self.call.save(update_fields=[FIELD])

    def grant(self, user, as_user=None, role=RoleEnum.PROPOSAL_MANAGER):
        self.client.force_authenticate(as_user or self.old)
        return self.client.post(
            factories.ProposalFactory.get_url(self.proposal, action="add_user"),
            {"user": user.uuid.hex, "role": role},
        )

    def managers(self):
        return set(
            UserRole.objects.filter(
                scope=self.proposal,
                is_active=True,
                role__name=RoleEnum.PROPOSAL_MANAGER,
            ).values_list("user", flat=True)
        )

    def roles(self, user):
        return set(
            UserRole.objects.filter(
                scope=self.proposal, user=user, is_active=True
            ).values_list("role__name", flat=True)
        )


class SingleManagerBase(SingleManagerMixin, test.APITestCase):
    def assertHandedOver(self):
        self.proposal.refresh_from_db()
        self.assertEqual(self.managers(), {self.new.pk})
        self.assertEqual(self.roles(self.old), {RoleEnum.PROPOSAL_ADMIN})
        self.assertEqual(self.proposal.created_by, self.new)

    def assertNotHandedOver(self):
        self.proposal.refresh_from_db()
        self.assertEqual(self.managers(), {self.old.pk})
        self.assertEqual(self.roles(self.old), {RoleEnum.PROPOSAL_MANAGER})
        self.assertEqual(self.proposal.created_by, self.old)


class HandOverTest(SingleManagerBase):
    def test_a_grant_hands_the_proposal_over(self):
        response = self.grant(self.new)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertHandedOver()

    def test_the_previous_manager_cannot_take_it_back(self):
        self.grant(self.new)

        third = structure_factories.UserFactory()
        self.assertNotEqual(
            self.grant(third, as_user=self.old).status_code, status.HTTP_201_CREATED
        )
        self.assertHandedOver()

    def test_an_administrator_stays_one(self):
        self.proposal.add_user(self.old, ProposalRole.ADMIN)

        self.grant(self.new)

        self.assertHandedOver()
        self.assertEqual(
            UserRole.objects.filter(
                scope=self.proposal, user=self.old, is_active=True
            ).count(),
            1,
        )

    def test_other_roles_do_not(self):
        self.grant(self.new, role=RoleEnum.PROPOSAL_ADMIN)

        self.assertNotHandedOver()

    def test_without_the_setting_both_manage_it(self):
        self.set_flag(False)

        self.grant(self.new)

        self.proposal.refresh_from_db()
        self.assertEqual(self.managers(), {self.old.pk, self.new.pk})
        self.assertEqual(self.proposal.created_by, self.old)

    def test_a_deactivated_manager_is_given_no_role(self):
        self.old.is_active = False
        self.old.save(update_fields=["is_active"])

        self.grant(self.new, as_user=self.staff)

        self.assertEqual(self.managers(), {self.new.pk})
        self.assertEqual(self.roles(self.old), set())
        self.old.refresh_from_db()
        self.assertFalse(self.old.is_active)

    def test_a_restored_grant_hands_it_over(self):
        self.set_flag(False)
        self.proposal.add_user(self.new, ProposalRole.MANAGER)
        grant = UserRole.objects.get(
            scope=self.proposal, user=self.new, role=ProposalRole.MANAGER
        )
        grant.revoke()
        self.set_flag(True)

        grant.restore(current_user=self.staff)

        self.assertHandedOver()

    def test_a_role_restored_after_the_award_is_refused(self):
        self.set_flag(False)
        grant = self.proposal.add_user(self.new, ProposalRole.MANAGER)
        grant.revoke()
        self.set_flag(True)
        self.proposal.state = ProposalStates.ACCEPTED
        self.proposal.save(update_fields=["state"])

        with self.assertRaises(DRFValidationError):
            grant.restore(current_user=self.staff)

        self.assertNotHandedOver()

    def test_a_proposal_nobody_manages_is_taken_over(self):
        UserRole.objects.get(scope=self.proposal, user=self.old).revoke()

        self.grant(self.new, as_user=self.staff)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.created_by, self.new)
        event = Event.objects.get(event_type=EventType.PROPOSAL_MANAGER_CHANGED)
        self.assertIn(self.old.full_name, event.message)

    def test_the_administrator_role_lasts_as_long_as_the_manager_role_would(self):
        self.proposal.add_user(
            self.old,
            ProposalRole.ADMIN,
            expiration_time=timezone.now() + timedelta(days=1),
        )

        self.grant(self.new)

        self.assertIsNone(
            UserRole.objects.get(
                scope=self.proposal, user=self.old, is_active=True
            ).expiration_time
        )

    def test_the_new_manager_has_to_be_admitted_by_the_call(self):
        self.call.user_email_patterns = [r".*@uni\.example"]
        self.call.save(update_fields=["user_email_patterns"])

        response = self.grant(self.new)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Not which of their attributes fails the call's restrictions.
        self.assertIn("the call does not admit them, or", str(response.data))
        self.assertNotHandedOver()

    def test_the_previous_applicant_stays_in_conflict(self):
        self.grant(self.new)
        UserRole.objects.get(
            scope=self.proposal, user=self.old, is_active=True
        ).revoke()

        proposals = models.Proposal.objects.filter(pk=self.proposal.pk)
        self.assertIn(self.proposal, rankings.conflicted_proposals(self.old))
        self.assertIn(self.old.pk, rankings.conflicted_user_ids(proposals))
        self.assertIn(
            self.old.pk,
            rankings.conflicted_user_ids_by_proposal(proposals)[self.proposal.pk],
        )
        self.assertFalse(resubmissions._may_read_evaluation(self.old, self.proposal))

    def test_the_previous_applicant_cannot_be_made_to_evaluate_it(self):
        self.grant(self.new)

        conflict = models.ConflictOfInterest.objects.get(proposal=self.proposal)
        self.assertEqual(conflict.user, self.old)
        self.assertEqual(conflict.status, COIStatuses.RECUSED)

    def test_the_team_reads_no_personal_details_of_the_new_applicant(self):
        self.new.civil_number = "EE1234567890"
        self.new.save(update_fields=["civil_number"])
        self.grant(self.new)
        url = factories.ProposalFactory.get_url(self.proposal)

        self.client.force_authenticate(self.old)
        data = self.client.get(url).data
        self.assertNotIn("applicant_civil_number", data)
        self.assertNotIn("applicant_birth_date", data)
        self.assertEqual(data["applicant_full_name"], self.new.full_name)

        self.client.force_authenticate(self.new)
        self.assertEqual(
            self.client.get(url).data["applicant_civil_number"], "EE1234567890"
        )

    def test_the_team_reads_them_as_before_without_the_setting(self):
        self.set_flag(False)
        member = structure_factories.UserFactory()
        self.proposal.add_user(member, ProposalRole.MEMBER)
        self.client.force_authenticate(member)

        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))

        self.assertIn("applicant_civil_number", response.data)

    def test_a_preview_leaves_it_alone(self):
        with skip_side_effects():
            self.proposal.add_user(self.new, ProposalRole.MANAGER)

        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.created_by, self.old)

    def test_it_locks_the_proposal_before_the_call(self):
        with capture_row_locks() as locks:
            self.grant(self.new)

        assert_lock_order(
            locks, [models.Proposal, models.Call], prefix=True, unique=True
        )

    def test_a_proposal_submitted_meanwhile_is_not_handed_over(self):
        def submit():
            models.Proposal.objects.filter(pk=self.proposal.pk).update(
                state=ProposalStates.SUBMITTED
            )

        with inject_before_lock(models.Proposal, submit):
            response = self.grant(self.new)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotHandedOver()

    def test_it_is_logged_on_the_proposal(self):
        self.grant(self.new)

        event = Event.objects.get(event_type=EventType.PROPOSAL_MANAGER_CHANGED)
        self.assertTrue(Feed.objects.filter(event=event, scope=self.proposal).exists())
        self.assertEqual(event.context["manager_uuid"], self.new.uuid.hex)
        self.assertEqual(event.context["previous_applicant_uuid"], self.old.uuid.hex)
        self.assertIn(self.old.full_name, event.message)
        self.assertIn(
            EventType.PROPOSAL_MANAGER_CHANGED, activity.APPLICANT_EVENT_TYPES
        )

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_both_are_told(self):
        Notification.objects.update_or_create(
            key="proposal.proposal_manager_changed", defaults={"enabled": True}
        )
        mail.outbox = []

        with self.captureOnCommitCallbacks(execute=True):
            self.grant(self.new)

        mails = {m.to[0]: m for m in mail.outbox}
        self.assertEqual(set(mails), {self.old.email, self.new.email})
        self.assertIn("to you", mails[self.new.email].subject)
        self.assertIn("administrator", mails[self.old.email].body)
        self.assertIn(self.new.full_name, mails[self.old.email].subject)

    def hand_over_from(self, manager, keep_role=None):
        """Hand the proposal over after its applicant stopped managing it;
        the mails by address."""
        Notification.objects.update_or_create(
            key="proposal.proposal_manager_changed", defaults={"enabled": True}
        )
        UserRole.objects.get(scope=self.proposal, user=self.old).revoke()
        if keep_role:
            self.proposal.add_user(self.old, keep_role)
        if manager:
            self.proposal.add_user(manager, ProposalRole.MANAGER)
            # Handed over to them already: the applicant is still the old one.
            self.proposal.created_by = self.old
            self.proposal.save(update_fields=["created_by"])
        mail.outbox = []
        with self.captureOnCommitCallbacks(execute=True):
            response = self.grant(self.new, as_user=self.staff)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(len(mail.outbox), len({m.to[0] for m in mail.outbox}))
        return {m.to[0]: m for m in mail.outbox}

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_a_previous_applicant_who_managed_it_no_longer_is_told(self):
        manager = structure_factories.UserFactory()

        mails = self.hand_over_from(manager)

        self.assertEqual(set(mails), {self.old.email, manager.email, self.new.email})
        told = mails[self.old.email]
        self.assertIn("no longer its applicant", told.body)
        self.assertNotIn("administrator", told.body)
        self.assertIn(self.new.full_name, told.subject)
        # Off the team, they cannot open it.
        self.assertNotIn(self.proposal.uuid.hex, told.body)
        self.assertNotIn(self.proposal.uuid.hex, str(told.alternatives))
        self.assertIn("administrator", mails[manager.email].body)
        self.assertIn(manager.full_name, mails[self.new.email].body)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_a_previous_applicant_still_on_the_team_is_given_the_link(self):
        mails = self.hand_over_from(
            structure_factories.UserFactory(), keep_role=ProposalRole.MEMBER
        )

        self.assertIn(self.proposal.uuid.hex, mails[self.old.email].body)

    @override_settings(CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True)
    def test_the_previous_applicant_is_named_when_nobody_managed_it(self):
        mails = self.hand_over_from(None)

        self.assertEqual(set(mails), {self.old.email, self.new.email})
        self.assertIn(
            f"taking over from {self.old.full_name}", mails[self.new.email].body
        )


class SubmittedProposalTest(SingleManagerBase):
    def setUp(self):
        super().setUp()
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save(update_fields=["state"])

    def test_the_applicant_does_not_hand_it_over(self):
        response = self.grant(self.new)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotHandedOver()

    def test_the_call_manager_does(self):
        response = self.grant(self.new, as_user=self.fixture.call_manager)

        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertHandedOver()

    def test_it_is_refused_to_someone_at_the_organisations_limit(self):
        manager = self.call.manager
        manager.max_active_proposals_per_applicant = 1
        manager.save(update_fields=["max_active_proposals_per_applicant"])
        factories.ProposalFactory(
            round=self.proposal.round,
            created_by=self.new,
            state=ProposalStates.SUBMITTED,
        )

        response = self.grant(self.new, as_user=self.staff)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("cannot take over", str(response.data))
        self.assertNotHandedOver()
        self.assertEqual(self.roles(self.new), set())


class InvitationTest(SingleManagerBase):
    def invite(self, email, role=None):
        return Invitation.objects.create(
            scope=self.proposal,
            customer=self.proposal.project.customer,
            role=role or ProposalRole.MANAGER,
            email=email,
            created_by=self.old,
            state=InvitationState.PENDING,
        )

    def test_accepting_one_hands_it_over_and_cancels_the_others(self):
        accepted = self.invite(self.new.email)
        other = self.invite("other@example.com")
        member = self.invite("member@example.com", ProposalRole.MEMBER)
        self.client.force_authenticate(self.new)

        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(accepted, "accept")
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertHandedOver()
        for invitation, state in (
            (accepted, InvitationState.ACCEPTED),
            (other, InvitationState.CANCELED),
            (member, InvitationState.PENDING),
        ):
            invitation.refresh_from_db()
            self.assertEqual(invitation.state, state)

    def accept(self, invitation):
        self.client.force_authenticate(self.new)
        return self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "accept")
        )

    def replace_manager(self):
        UserRole.objects.get(scope=self.proposal, user=self.old).revoke()
        current = structure_factories.UserFactory()
        self.proposal.add_user(current, ProposalRole.MANAGER)
        return current

    def test_one_from_a_former_manager_stays_valid(self):
        # The inviter's authority is checked once, when they invite.
        invitation = self.invite(self.new.email)
        self.replace_manager()
        invitation.state = InvitationState.PENDING
        invitation.save(update_fields=["state"])

        response = self.accept(invitation)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.managers(), {self.new.pk})

    def test_one_from_a_former_manager_is_revived_by_the_current_one(self):
        invitation = self.invite(self.new.email)
        current = self.replace_manager()
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)
        self.client.force_authenticate(current)

        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "send")
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        response = self.accept(invitation)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.managers(), {self.new.pk})

    def test_the_applicant_does_not_revive_one_after_submission(self):
        invitation = self.invite(self.new.email)
        invitation.inviter_oversees_scope = True
        invitation.state = InvitationState.CANCELED
        invitation.save(update_fields=["inviter_oversees_scope", "state"])
        self.proposal.state = ProposalStates.SUBMITTED
        self.proposal.save(update_fields=["state"])
        self.client.force_authenticate(self.old)

        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "send")
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        invitation.refresh_from_db()
        self.assertEqual(invitation.state, InvitationState.CANCELED)

    def test_one_revived_rests_on_who_revived_it(self):
        invitation = self.invite(self.new.email)
        invitation.inviter_oversees_scope = True
        invitation.state = InvitationState.CANCELED
        invitation.save(update_fields=["inviter_oversees_scope", "state"])
        self.client.force_authenticate(self.old)

        response = self.client.post(
            users_factories.InvitationBaseFactory.get_url(invitation, "send")
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        invitation.refresh_from_db()
        self.assertFalse(invitation.inviter_oversees_scope)


# APITransactionTestCase required: rollback of the request itself, and two
# connections that see each other's commits.
class OneTransactionTest(SingleManagerMixin, test.APITransactionTestCase):
    def test_a_failing_hand_over_leaves_the_grant_out(self):
        with mock.patch(
            "waldur_mastermind.proposal.single_manager.activity.log_manager_changed",
            side_effect=RuntimeError,
        ):
            with self.assertRaises(RuntimeError):
                self.grant(self.new)

        self.assertFalse(transaction.get_connection().in_atomic_block)
        self.proposal.refresh_from_db()
        self.assertEqual(self.managers(), {self.old.pk})
        self.assertEqual(self.proposal.created_by, self.old)
        self.assertEqual(self.roles(self.new), set())

    def test_two_grants_at_once_leave_one_manager(self):
        third = structure_factories.UserFactory()

        def grant(user):
            return lambda: self.proposal.add_user(user, ProposalRole.MANAGER)

        run_concurrently(grant(self.new), grant(third))

        self.proposal.refresh_from_db()
        self.assertEqual(self.managers(), {self.proposal.created_by_id})
        self.assertEqual(self.roles(self.old), {RoleEnum.PROPOSAL_ADMIN})


class SwitchTest(SingleManagerBase):
    def switch(self, value, user=None):
        self.client.force_authenticate(user or self.staff)
        return self.client.patch(
            factories.CallFactory.get_protected_url(self.call), {FIELD: value}
        )

    def test_it_is_refused_while_a_proposal_has_several(self):
        self.set_flag(False)
        self.proposal.add_user(self.new, ProposalRole.MANAGER)

        response = self.switch(True)

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("(1)", str(response.data[FIELD]))
        self.call.refresh_from_db()
        self.assertFalse(self.call.single_proposal_manager)
        self.call.single_proposal_manager = True
        with self.assertRaises(ValidationError):
            self.call.clean()

    def test_decided_proposals_do_not_block_it(self):
        self.set_flag(False)
        self.proposal.add_user(self.new, ProposalRole.MANAGER)
        self.proposal.state = ProposalStates.ACCEPTED
        self.proposal.save(update_fields=["state"])

        response = self.switch(True)

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data[FIELD])

    def test_the_applicant_does_not_switch_it(self):
        self.assertNotEqual(
            self.switch(False, user=self.old).status_code, status.HTTP_200_OK
        )

    def test_the_proposal_says_so(self):
        self.client.force_authenticate(self.old)
        response = self.client.get(factories.ProposalFactory.get_url(self.proposal))

        self.assertTrue(response.data["call_single_proposal_manager"])

    def test_copies_and_exports_keep_it(self):
        copy = utils.duplicate_call(self.call, "Copy", self.staff)
        document, _ = call_transfer.export_call(self.call)

        self.assertTrue(models.Call.objects.get(pk=copy.pk).single_proposal_manager)
        self.assertTrue(document["call"][FIELD])
