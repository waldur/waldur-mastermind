"""Structure mails are recorded against the accounts they go to, with the
project or organization concerned (waldur/waldur-mastermind#1654)."""

from unittest import mock

from django.core import mail
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import ChangeEmailRequest
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.permissions.models import UserRole
from waldur_core.structure import digest_tasks, tasks
from waldur_core.structure.models import ProjectDigestConfiguration
from waldur_core.structure.tests import factories, fixtures
from waldur_core.structure.tests.test_project_digest import TEAM_SECTION


class RoleGrantedRecipientTest(test.APITestCase):
    def test_the_grantee_is_recorded_with_the_project(self):
        key = "structure.structure_role_granted"
        enable_notifications(key)
        fixture = fixtures.ProjectFixture()
        admin = fixture.admin
        permission = UserRole.objects.get(user=admin, object_id=fixture.project.id)

        tasks.send_structure_role_granted_notification(
            core_utils.serialize_instance(permission),
            core_utils.serialize_instance(fixture.project),
        )

        self.assertEqual(mailed_addresses(mail.outbox), [admin.email])
        self.assertEqual(recorded_recipients(key), {(admin, admin.email)})
        self.assertEqual(recorded_scopes(key), {fixture.project})


class ProjectEndDateChangeRequestRecipientTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.ProjectFixture()
        self.owner = self.fixture.owner
        self.request = factories.ProjectEndDateChangeRequestFactory(
            project=self.fixture.project
        )

    def test_mailable_owners_are_recorded_with_the_project(self):
        key = "structure.notification_project_end_date_change_request_created"
        enable_notifications(key)
        silent = factories.UserFactory(notifications_enabled=False)
        self.fixture.customer.add_user(silent, CustomerRole.OWNER)

        tasks.send_project_end_date_change_request_notification(self.request.uuid.hex)

        self.assertEqual(mailed_addresses(mail.outbox), [self.owner.email])
        self.assertEqual(recorded_recipients(key), {(self.owner, self.owner.email)})
        self.assertEqual(recorded_scopes(key), {self.fixture.project})

    def test_the_decision_is_recorded_for_the_requester(self):
        requester = self.request.created_by
        for decision, send in (
            (
                "approved",
                tasks.send_project_end_date_change_request_approved_notification,
            ),
            (
                "rejected",
                tasks.send_project_end_date_change_request_rejected_notification,
            ),
        ):
            key = f"structure.notification_project_end_date_change_request_{decision}"
            enable_notifications(key)
            mail.outbox = []
            with self.subTest(decision=decision):
                send(self.request.uuid.hex)

                self.assertEqual(mailed_addresses(mail.outbox), [requester.email])
                self.assertEqual(
                    recorded_recipients(key), {(requester, requester.email)}
                )
                self.assertEqual(recorded_scopes(key), {self.fixture.project})


class ChangeEmailRequestRecipientTest(test.APITestCase):
    def test_the_confirmation_goes_to_the_new_address_only(self):
        key = "structure.change_email_request"
        enable_notifications(key)
        user = factories.UserFactory(email="old@example.com")
        request = ChangeEmailRequest.objects.create(user=user, email="new@example.com")

        tasks.send_change_email_notification(core_utils.serialize_instance(request))

        self.assertEqual(mailed_addresses(mail.outbox), ["new@example.com"])
        # Not the account: the address is not yet its own. And no scope: the
        # request's uuid is the confirmation code.
        self.assertEqual(recorded_recipients(key), {(None, "new@example.com")})
        self.assertEqual(recorded_scopes(key), {None})


@override_config(ENABLE_PROJECT_DIGEST=True)
class ProjectDigestRecipientTest(test.APITestCase):
    @mock.patch.object(
        digest_tasks, "_gather_project_sections", return_value=[TEAM_SECTION]
    )
    def test_each_member_is_recorded_with_the_organization(self, _):
        key = "structure.project_digest"
        enable_notifications(key)
        fixture = fixtures.ProjectFixture()
        member = fixture.member
        config = ProjectDigestConfiguration.objects.create(
            customer=fixture.customer, is_enabled=True
        )

        digest_tasks.send_digest_for_customer(config.pk)

        self.assertEqual(mailed_addresses(mail.outbox), [member.email])
        self.assertEqual(recorded_recipients(key), {(member, member.email)})
        self.assertEqual(recorded_scopes(key), {fixture.customer})
