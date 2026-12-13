"""Mails about invitations and permission requests are recorded against the
accounts they go to (waldur/waldur-mastermind#1654); the invitee's own mails
stay address-only."""

from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib.contenttypes.models import ContentType
from django.core import mail
from django.utils import timezone
from rest_framework import test

from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.models import Role
from waldur_core.permissions.utils import add_user
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.users import models, tasks
from waldur_core.users.enums import InvitationState
from waldur_core.users.tests import factories


class InviterMailRecipientsTest(test.APITestCase):
    def setUp(self):
        self.inviter = structure_factories.UserFactory(email="inviter@example.com")
        self.invitation = factories.ProjectInvitationFactory(
            created_by=self.inviter, email="invitee@example.com"
        )

    def test_the_expired_invitation_mail_records_the_inviter_and_the_project(self):
        enable_notifications("users.invitation_expired")
        waldur_section = settings.WALDUR_CORE.copy()
        waldur_section["INVITATION_LIFETIME"] = timedelta(weeks=1)
        models.Invitation.objects.filter(pk=self.invitation.pk).update(
            created=timezone.now() - timedelta(weeks=2)
        )

        with self.settings(WALDUR_CORE=waldur_section):
            tasks.cancel_expired_invitations(models.Invitation.objects.all())

        self.assertEqual(mailed_addresses(mail.outbox), ["inviter@example.com"])
        self.assertEqual(
            recorded_recipients("users.invitation_expired"),
            {(self.inviter, "inviter@example.com")},
        )
        self.assertEqual(
            recorded_scopes("users.invitation_expired"), {self.invitation.scope}
        )

    def test_the_rejected_invitation_mail_records_the_inviter(self):
        enable_notifications("users.invitation_rejected")

        tasks.send_invitation_rejected(self.invitation.uuid.hex, "Staff")

        self.assertEqual(mailed_addresses(mail.outbox), ["inviter@example.com"])
        self.assertEqual(
            recorded_recipients("users.invitation_rejected"),
            {(self.inviter, "inviter@example.com")},
        )
        self.assertEqual(
            recorded_scopes("users.invitation_rejected"), {self.invitation.scope}
        )

    def test_the_invitation_request_records_each_mailable_staff_user(self):
        enable_notifications("users.invitation_requested")
        staff = structure_factories.UserFactory(is_staff=True, email="s@example.com")
        structure_factories.UserFactory(
            is_staff=True, email="off@example.com", notifications_enabled=False
        )
        structure_factories.UserFactory(is_staff=True, email="")

        tasks.send_invitation_requested(self.invitation.uuid.hex, "Inviter")

        self.assertEqual(mailed_addresses(mail.outbox), ["s@example.com"])
        self.assertEqual(
            recorded_recipients("users.invitation_requested"),
            {(staff, "s@example.com")},
        )

    def test_the_invitation_is_never_the_scope(self):
        enable_notifications("users.invitation_rejected")

        tasks.send_invitation_rejected(self.invitation.uuid.hex, "Staff")

        self.assertNotIn(self.invitation, recorded_scopes("users.invitation_rejected"))


class InviteeMailRecipientsTest(test.APITestCase):
    """The invitee may have no account yet: their mails stay addresses."""

    def test_the_invitation_stays_address_only_even_for_an_existing_account(self):
        account = structure_factories.UserFactory(email="invitee@example.com")
        invitation = factories.CustomerInvitationFactory(
            email=account.email,
            created_by=structure_factories.UserFactory(),
            state=InvitationState.PENDING,
        )
        key = "users.invitation_created"
        enable_notifications(key)

        with self.settings(
            WALDUR_CORE={**settings.WALDUR_CORE, "INVITATION_USE_WEBHOOKS": False}
        ):
            tasks.send_invitation_created(invitation.uuid.hex, "Inviter")

        self.assertEqual(mailed_addresses(mail.outbox), ["invitee@example.com"])
        self.assertEqual(recorded_recipients(key), {(None, "invitee@example.com")})

    def test_the_approved_invitation_stays_address_only(self):
        invitation = factories.ProjectInvitationFactory(
            email="new@example.com", created_by=structure_factories.UserFactory()
        )
        enable_notifications("users.invitation_approved")

        with mock.patch.object(
            tasks.utils, "get_or_create_profile", return_value=(None, True)
        ):
            tasks.get_or_create_user(invitation.uuid.hex, "Inviter")

        self.assertEqual(mailed_addresses(mail.outbox), ["new@example.com"])
        self.assertEqual(
            recorded_recipients("users.invitation_approved"),
            {(None, "new@example.com")},
        )


class PermissionRequestMailRecipientsTest(test.APITestCase):
    def setUp(self):
        self.customer = structure_factories.CustomerFactory(
            email="", notification_emails="ops@example.com"
        )
        # An approver: one who may create projects in the customer.
        role = Role.objects.create(
            name="TEST.PROJECT_CREATOR",
            content_type=ContentType.objects.get_for_model(self.customer),
        )
        role.add_permission(PermissionEnum.CREATE_PROJECT_PERMISSION)
        self.owner = structure_factories.UserFactory(email="owner@example.com")
        add_user(self.customer, self.owner, role)
        self.request = factories.PermissionRequestFactory(
            invitation=factories.CustomerGroupInvitationFactory(
                scope=self.customer, auto_create_project=True
            ),
            created_by=structure_factories.UserFactory(email="asker@example.com"),
        )

    def test_approvers_are_users_and_configured_addresses_stay_addresses(self):
        key = "users.permission_request_submitted"
        enable_notifications(key)

        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            self.request.id
        )

        self.assertEqual(
            mailed_addresses(mail.outbox), ["ops@example.com", "owner@example.com"]
        )
        self.assertEqual(
            recorded_recipients(key),
            {(self.owner, "owner@example.com"), (None, "ops@example.com")},
        )
        self.assertEqual(recorded_scopes(key), {self.customer})

    def test_the_approvers_own_address_is_mailed_once_to_the_user(self):
        key = "users.permission_request_submitted"
        enable_notifications(key)
        self.customer.notification_emails = "owner@example.com"
        self.customer.save()

        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            self.request.id
        )

        self.assertEqual(mailed_addresses(mail.outbox), ["owner@example.com"])
        self.assertEqual(recorded_recipients(key), {(self.owner, "owner@example.com")})

    def test_an_address_differing_only_in_case_is_mailed_as_before(self):
        key = "users.permission_request_submitted"
        enable_notifications(key)
        self.customer.notification_emails = "OWNER@example.com"
        self.customer.save()

        tasks.send_mail_notification_about_permission_request_has_been_submitted(
            self.request.id
        )

        self.assertEqual(
            mailed_addresses(mail.outbox), ["OWNER@example.com", "owner@example.com"]
        )
        self.assertEqual(
            recorded_recipients(key),
            {(self.owner, "owner@example.com"), (None, "OWNER@example.com")},
        )

    def test_the_rejection_records_the_requester(self):
        key = "users.permission_request_rejected"
        enable_notifications(key)

        tasks.send_mail_notification_about_permission_request_has_been_rejected(
            self.request.id
        )

        self.assertEqual(mailed_addresses(mail.outbox), ["asker@example.com"])
        self.assertEqual(
            recorded_recipients(key),
            {(self.request.created_by, "asker@example.com")},
        )
