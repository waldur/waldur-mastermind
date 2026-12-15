"""Remote sync mails are recorded against the accounts they go to, with the
resource or project concerned (waldur/waldur-mastermind#1654)."""

from datetime import datetime, timedelta

from django.core import mail
from rest_framework import test

from waldur_core.core.enums import ReviewStates
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.core.utils import serialize_instance
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import fixtures
from waldur_mastermind.marketplace_remote import tasks
from waldur_mastermind.marketplace_remote.models import ProjectUpdateRequest


class EndDatePulledRecipientTest(test.APITestCase):
    def test_approvers_are_recorded_once_per_address_with_the_resource(self):
        key = "marketplace_remote.resource_end_date_pulled_from_remote"
        enable_notifications(key)
        fixture = fixtures.MarketplaceFixture()
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_ORDER)
        self.addCleanup(
            ProjectRole.ADMIN.delete_permission, PermissionEnum.APPROVE_ORDER
        )
        admin = fixture.admin
        twin = structure_factories.UserFactory(email=admin.email)
        fixture.project.add_user(twin, ProjectRole.ADMIN)

        tasks.notify_resource_end_date_pulled_from_remote(
            fixture.resource.uuid.hex, "2025-01-01", "2026-01-01"
        )

        self.assertEqual(mailed_addresses(mail.outbox), [admin.email])
        self.assertEqual(recorded_recipients(key), {(admin, admin.email)})
        self.assertEqual(recorded_scopes(key), {fixture.resource})


class ProjectUpdateRecipientTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.owner = self.fixture.owner
        self.project = self.fixture.project

    def make_request(self, **kwargs):
        return ProjectUpdateRequest.objects.create(
            project=self.project,
            offering=self.fixture.offering,
            old_name="old name",
            new_name="new name",
            **kwargs,
        )

    def test_pending_updates_are_recorded_for_the_owners_with_the_project(self):
        key = "marketplace_remote.notification_about_pending_project_updates"
        enable_notifications(key)
        self.make_request(
            state=ReviewStates.PENDING, created=datetime.now() - timedelta(weeks=2)
        )

        tasks.notify_about_pending_project_update_requests()

        self.assertEqual(mailed_addresses(mail.outbox), [self.owner.email])
        self.assertEqual(recorded_recipients(key), {(self.owner, self.owner.email)})
        self.assertEqual(recorded_scopes(key), {self.project})

    def test_the_update_mail_goes_to_mailable_accounts_only(self):
        key = "marketplace_remote.notification_about_project_details_update"
        enable_notifications(key)
        silent = structure_factories.UserFactory(notifications_enabled=False)
        gone = structure_factories.UserFactory(is_active=False)
        blank = structure_factories.UserFactory(email="")

        for reviewer, author in (
            (self.owner, silent),
            (gone, self.owner),
            (None, self.owner),
            (blank, self.owner),
        ):
            mail.outbox = []
            request = self.make_request(
                state=ReviewStates.APPROVED, reviewed_by=reviewer, created_by=author
            )
            with self.subTest(reviewer=reviewer, author=author):
                tasks.notify_about_project_details_update(serialize_instance(request))

                self.assertEqual(mailed_addresses(mail.outbox), [self.owner.email])

        self.assertEqual(recorded_recipients(key), {(self.owner, self.owner.email)})
        self.assertEqual(recorded_scopes(key), {self.project})
