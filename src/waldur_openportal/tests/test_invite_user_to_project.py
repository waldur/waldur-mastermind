"""invite_user_to_project must not mint duplicate PENDING invitations.

Openportal sync calls this every tick. Without a duplicate guard a single
unaccepted invite turns into N rows over time.
"""

from datetime import timedelta
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.test import TestCase
from django.utils import timezone

from waldur_core.logging.models import Event
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.enums import InvitationState
from waldur_core.users.models import Invitation
from waldur_openportal import utils


class InviteUserToProjectTest(TestCase):
    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.role = ProjectRole.MEMBER
        self.email = "alice@example.com"

    def _pending(self):
        project_ct = ContentType.objects.get_for_model(self.project)
        return Invitation.objects.filter(
            email__iexact=self.email,
            role=self.role,
            content_type=project_ct,
            object_id=self.project.id,
            state=InvitationState.PENDING,
        )

    def test_creates_invitation_when_none_exists(self):
        with mock.patch(
            "waldur_openportal.utils.user_tasks.process_invitation.delay"
        ) as mock_send:
            utils.invite_user_to_project(
                self.project, self.email, self.role, send_email=False
            )

        self.assertEqual(self._pending().count(), 1)
        mock_send.assert_not_called()

    def test_repeated_calls_do_not_create_duplicates(self):
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        self.assertEqual(self._pending().count(), 1)

    def test_case_insensitive_email_match(self):
        utils.invite_user_to_project(
            self.project, "Alice@Example.com", self.role, send_email=False
        )
        utils.invite_user_to_project(
            self.project, "alice@example.com", self.role, send_email=False
        )
        # Either casing — still one row
        project_ct = ContentType.objects.get_for_model(self.project)
        self.assertEqual(
            Invitation.objects.filter(
                role=self.role,
                content_type=project_ct,
                object_id=self.project.id,
                state=InvitationState.PENDING,
            ).count(),
            1,
        )

    def test_different_project_still_creates_invitation(self):
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        other_project = structure_factories.ProjectFactory()
        utils.invite_user_to_project(
            other_project, self.email, self.role, send_email=False
        )
        # Same email+role, different scope — both allowed
        self.assertEqual(
            Invitation.objects.filter(
                email__iexact=self.email,
                role=self.role,
                state=InvitationState.PENDING,
            ).count(),
            2,
        )

    def test_skips_when_existing_invitation_is_pending_project(self):
        Invitation.objects.create(
            scope=self.project,
            email=self.email,
            role=self.role,
            customer=self.project.customer,
            created_by=utils.get_openportal_robot(),
            state=InvitationState.PENDING_PROJECT,
        )
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        # Existing PENDING_PROJECT is honored; no fresh PENDING row added.
        project_ct = ContentType.objects.get_for_model(self.project)
        self.assertEqual(
            Invitation.objects.filter(
                email__iexact=self.email,
                role=self.role,
                content_type=project_ct,
                object_id=self.project.id,
                state__in=[InvitationState.PENDING, InvitationState.PENDING_PROJECT],
            ).count(),
            1,
        )

    def test_sends_email_for_a_pending_invitation(self):
        with mock.patch(
            "waldur_openportal.utils.user_tasks.process_invitation.delay"
        ) as mock_send:
            utils.invite_user_to_project(
                self.project, self.email, self.role, send_email=True
            )

        invitation = self._pending().get()
        mock_send.assert_called_once_with(invitation.uuid.hex, "OpenPortal")

    def test_project_starting_today_sends_email(self):
        self.project.start_date = timezone.now().date()
        self.project.save()

        with mock.patch(
            "waldur_openportal.utils.user_tasks.process_invitation.delay"
        ) as mock_send:
            utils.invite_user_to_project(
                self.project, self.email, self.role, send_email=True
            )

        invitation = self._pending().get()
        mock_send.assert_called_once_with(invitation.uuid.hex, "OpenPortal")

    def test_future_project_start_does_not_send_email(self):
        self.project.start_date = timezone.now().date() + timedelta(days=7)
        self.project.save()

        with mock.patch(
            "waldur_openportal.utils.user_tasks.process_invitation.delay"
        ) as mock_send:
            utils.invite_user_to_project(
                self.project, self.email, self.role, send_email=True
            )

        project_ct = ContentType.objects.get_for_model(self.project)
        invitation = Invitation.objects.get(
            email__iexact=self.email,
            role=self.role,
            content_type=project_ct,
            object_id=self.project.id,
        )
        self.assertEqual(invitation.state, InvitationState.PENDING_PROJECT)
        mock_send.assert_not_called()

    def test_organisation_allowing_early_acceptance_sends_before_start(self):
        self.project.start_date = timezone.now().date() + timedelta(days=7)
        self.project.customer.allow_project_invitations_before_start = True
        self.project.customer.save(
            update_fields=["allow_project_invitations_before_start"]
        )
        self.project.save()

        with mock.patch(
            "waldur_openportal.utils.user_tasks.process_invitation.delay"
        ) as mock_send:
            utils.invite_user_to_project(
                self.project, self.email, self.role, send_email=True
            )

        project_ct = ContentType.objects.get_for_model(self.project)
        invitation = Invitation.objects.get(
            email__iexact=self.email,
            role=self.role,
            content_type=project_ct,
            object_id=self.project.id,
        )
        self.assertEqual(invitation.state, InvitationState.PENDING)
        mock_send.assert_called_once_with(invitation.uuid.hex, "OpenPortal")

    def test_accepted_invitation_does_not_block_new_one(self):
        # The duplicate guard only matches pending states; an accepted
        # invitation must not block re-inviting (e.g. after offboarding).
        Invitation.objects.create(
            scope=self.project,
            email=self.email,
            role=self.role,
            customer=self.project.customer,
            created_by=utils.get_openportal_robot(),
            state=InvitationState.ACCEPTED,
        )
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        self.assertEqual(self._pending().count(), 1)


class OpenPortalInvitationEventsTest(TestCase):
    """OpenPortal sync creates and cancels invitations outside the API, so its
    changes must reach the project's audit log as the API's do."""

    def setUp(self):
        self.project = structure_factories.ProjectFactory()
        self.role = ProjectRole.MEMBER
        self.email = "alice@example.com"

    def _events(self, event_type):
        return Event.objects.filter(event_type=event_type)

    def test_created_invitation_is_logged_with_robot_as_actor(self):
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )

        event = self._events("user_invitation_created").get()
        self.assertIn(self.email, event.message)
        self.assertEqual(
            event.context["user_uuid"], utils.get_openportal_robot().uuid.hex
        )
        self.assertEqual(event.context["invitation_state"], InvitationState.PENDING)

    def test_skipped_duplicate_is_not_logged(self):
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )

        self.assertEqual(self._events("user_invitation_created").count(), 1)

    def test_invitation_for_future_project_is_logged_as_pending_project(self):
        self.project.start_date = timezone.now().date() + timedelta(days=5)
        self.project.save()

        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )

        event = self._events("user_invitation_created").get()
        self.assertEqual(
            event.context["invitation_state"], InvitationState.PENDING_PROJECT
        )

    def test_removing_member_logs_each_canceled_invitation(self):
        utils.invite_user_to_project(
            self.project, self.email, self.role, send_email=False
        )
        utils.invite_user_to_project(
            self.project, self.email, ProjectRole.ADMIN, send_email=False
        )

        utils.remove_project_member(self.project, self.email.upper())

        self.assertFalse(
            Invitation.objects.filter(state=InvitationState.PENDING).exists()
        )
        events = self._events("user_invitation_canceled")
        self.assertEqual(events.count(), 2)
        robot_uuid = utils.get_openportal_robot().uuid.hex
        for event in events:
            self.assertEqual(event.context["user_uuid"], robot_uuid)
