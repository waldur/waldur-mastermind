import datetime
from uuid import uuid4

from django.utils import timezone
from rest_framework import status

from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.logging import models as logging_models
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories
from waldur_core.users.tests.test_invitation import BaseInvitationTest
from waldur_core.users.utils import get_invitation_token


class InvitationEventsTest(BaseInvitationTest):
    def setUp(self):
        super().setUp()
        CustomerRole.OWNER.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)

    def get_event(self, event_type):
        return logging_models.Event.objects.get(event_type=event_type)

    def get_feed_scopes(self, event):
        return {feed.scope for feed in logging_models.Feed.objects.filter(event=event)}

    def assert_project_event(self, event_type, actor):
        event = self.get_event(event_type)
        self.assertIn(self.project_invitation.email, event.message)
        self.assertIn(self.project.name, event.message)
        self.assertIn(actor.username, event.message)
        self.assertEqual(
            event.context["invitation_uuid"], self.project_invitation.uuid.hex
        )
        self.assertEqual(event.context["user_uuid"], actor.uuid.hex)
        self.assertEqual(self.get_feed_scopes(event), {self.project, self.customer})
        return event

    def create_project_invitation(self, user):
        self.client.force_authenticate(user=user)
        email = f"invite-{uuid4().hex}@example.com"
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url(),
            {
                "email": email,
                "scope": structure_factories.ProjectFactory.get_url(self.project),
                "role": ProjectRole.ADMIN.uuid.hex,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return email

    def test_creating_invitation_is_logged_on_project_and_customer_feeds(self):
        email = self.create_project_invitation(self.customer_owner)

        event = self.get_event("user_invitation_created")
        self.assertEqual(
            event.message,
            f"Invitation to {email} for {self.project.name} with role "
            f"{ProjectRole.ADMIN.name} has been created by "
            f"{self.customer_owner.username}.",
        )
        self.assertEqual(event.context["invitation_state"], InvitationState.PENDING)
        self.assertEqual(event.context["user_uuid"], self.customer_owner.uuid.hex)
        self.assertEqual(self.get_feed_scopes(event), {self.project, self.customer})

    @override_waldur_core_settings(ONLY_STAFF_CAN_INVITE_USERS=True)
    def test_creating_invitation_request_is_logged(self):
        self.create_project_invitation(self.customer_owner)

        event = self.get_event("user_invitation_created")
        self.assertEqual(event.context["invitation_state"], InvitationState.REQUESTED)

    def test_creating_invitation_for_future_project_is_logged(self):
        self.project.start_date = timezone.now().date() + datetime.timedelta(days=5)
        self.project.save()

        self.create_project_invitation(self.customer_owner)

        event = self.get_event("user_invitation_created")
        self.assertEqual(
            event.context["invitation_state"], InvitationState.PENDING_PROJECT
        )

    def test_resending_invitation_is_logged(self):
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = self.assert_project_event("user_invitation_resent", self.customer_owner)
        self.assertIn("has been resent by", event.message)
        self.assertFalse(event.context["rescheduled"])

    def test_resending_invitation_for_future_project_is_logged_as_rescheduled(self):
        self.project.start_date = timezone.now().date() + datetime.timedelta(days=5)
        self.project.save()
        # A pending invitation was already sent, so resend repeats the mail.
        # Reviving an expired one is a new send and waits for the start date.
        self.project_invitation.state = InvitationState.EXPIRED
        self.project_invitation.save(update_fields=["state"])
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="send"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = self.assert_project_event("user_invitation_resent", self.customer_owner)
        self.assertNotIn("resent", event.message)
        self.assertIn("has been rescheduled by", event.message)
        self.assertIn("when the project starts", event.message)
        self.assertTrue(event.context["rescheduled"])

    def test_canceling_invitation_is_logged(self):
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = self.assert_project_event(
            "user_invitation_canceled", self.customer_owner
        )
        self.assertIn("has been canceled by", event.message)

    def test_failed_cancel_is_not_logged(self):
        self.project_invitation.state = InvitationState.ACCEPTED
        self.project_invitation.save()
        self.client.force_authenticate(user=self.customer_owner)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertFalse(
            logging_models.Event.objects.filter(
                event_type="user_invitation_canceled"
            ).exists()
        )

    def test_approving_invitation_names_the_staff_user_from_the_token(self):
        self.project_invitation.state = InvitationState.REQUESTED
        self.project_invitation.save()
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("approve"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_project_event("user_invitation_approved", self.staff)

    def test_rejecting_invitation_names_the_staff_user_from_the_token(self):
        self.project_invitation.state = InvitationState.REQUESTED
        self.project_invitation.save()
        response = self.client.post(
            factories.InvitationBaseFactory.get_list_url("reject"),
            {"token": get_invitation_token(self.project_invitation, self.staff)},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_project_event("user_invitation_rejected", self.staff)

    def test_accepting_invitation_is_logged(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="accept"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = self.assert_project_event("user_invitation_accepted", self.user)
        self.assertEqual(event.context["affected_user_uuid"], self.user.uuid.hex)

    def test_accepting_invitation_on_behalf_names_both_users(self):
        invitee = structure_factories.UserFactory(email=self.project_invitation.email)
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="accept"
            ),
            {"user": invitee.uuid.hex},
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        event = self.assert_project_event("user_invitation_accepted", self.staff)
        self.assertIn(
            f"accepted for {invitee.username} by {self.staff.username}", event.message
        )
        self.assertEqual(event.context["affected_user_uuid"], invitee.uuid.hex)

    def test_staff_delete_action_is_logged(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.ProjectInvitationFactory.get_url(
                self.project_invitation, action="delete"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_project_event("user_invitation_deleted", self.staff)

    def test_destroying_invitation_is_logged(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.delete(
            factories.ProjectInvitationFactory.get_url(self.project_invitation)
        )
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assert_project_event("user_invitation_deleted", self.staff)

    def test_customer_invitation_event_is_filed_on_customer_feed_once(self):
        self.client.force_authenticate(user=self.staff)
        response = self.client.post(
            factories.CustomerInvitationFactory.get_url(
                self.customer_invitation, action="cancel"
            )
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        event = self.get_event("user_invitation_canceled")
        self.assertEqual(logging_models.Feed.objects.filter(event=event).count(), 1)
        self.assertEqual(self.get_feed_scopes(event), {self.customer})
