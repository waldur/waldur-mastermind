"""Resource mails are recorded against the accounts they go to, with the
resource or project concerned (waldur/waldur-mastermind#1654)."""

import datetime

from dateutil.relativedelta import relativedelta
from django.core import mail
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.models import User
from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.permissions.fixtures import ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.tests import factories, fixtures


class ResourceChangeRecipientTest(test.APITestCase):
    def test_mailable_project_members_are_recorded_with_the_resource(self):
        key = "marketplace.marketplace_resource_update_limits_succeeded"
        enable_notifications(key)
        fixture = fixtures.MarketplaceFixture()
        admin, manager = fixture.admin, fixture.manager
        silent = fixture.member
        silent.notifications_enabled = False
        silent.save()

        resources_tasks.notify_about_resource_change(
            "marketplace_resource_update_limits_succeeded",
            {"resource_name": fixture.resource.name},
            fixture.resource.uuid.hex,
        )

        self.assertEqual(
            mailed_addresses(mail.outbox), sorted([admin.email, manager.email])
        )
        self.assertEqual(
            recorded_recipients(key),
            {(admin, admin.email), (manager, manager.email)},
        )
        self.assertEqual(recorded_scopes(key), {fixture.resource})


class ResourceTerminationRecipientTest(test.APITestCase):
    def test_admins_and_managers_are_recorded_and_the_terminator_copied(self):
        key = "marketplace.marketplace_resource_termination_scheduled"
        enable_notifications(key)
        fixture = fixtures.MarketplaceFixture()
        admin, manager = fixture.admin, fixture.manager
        terminator = fixture.offering_owner

        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid, terminator.uuid
        )

        self.assertEqual(
            sorted(m.to[0] for m in mail.outbox), sorted([admin.email, manager.email])
        )
        # Each copy is also sent blind to whoever terminated it, as before.
        self.assertEqual([m.bcc for m in mail.outbox], [[terminator.email]] * 2)
        self.assertEqual(
            recorded_recipients(key),
            {(admin, admin.email), (manager, manager.email)},
        )
        self.assertEqual(recorded_scopes(key), {fixture.resource})

    def test_an_admin_who_is_also_a_manager_gets_one_mail(self):
        enable_notifications("marketplace.marketplace_resource_termination_scheduled")
        fixture = fixtures.MarketplaceFixture()
        twin = structure_factories.UserFactory(email=fixture.admin.email)
        fixture.project.add_user(twin, ProjectRole.MANAGER)

        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid, fixture.offering_owner.uuid
        )

        self.assertEqual(mailed_addresses(mail.outbox).count(fixture.admin.email), 1)


@override_config(ENABLE_STALE_RESOURCE_NOTIFICATIONS=True)
class StaleResourceRecipientTest(test.APITestCase):
    key = "marketplace.notification_about_stale_resources"

    def setUp(self):
        enable_notifications(self.key)

    def stale_resource(self, fixture):
        resource = factories.ResourceFactory(
            project=fixture.project, state=ResourceStates.OK
        )
        resource.offering.type = "Test.Type"
        resource.offering.save()
        models.Resource.objects.filter(pk=resource.pk).update(
            created=timezone.now() - relativedelta(months=4)
        )
        return resource

    def test_an_owner_is_recorded_for_their_account(self):
        fixture = fixtures.MarketplaceFixture()
        owner = fixture.owner
        self.stale_resource(fixture)

        resources_tasks.notify_about_stale_resource()

        self.assertEqual(mailed_addresses(mail.outbox), [owner.email])
        self.assertEqual(recorded_recipients(self.key), {(owner, owner.email)})

    def test_an_address_shared_by_owners_of_others_is_recorded_as_the_address(self):
        # Two accounts on one address own different organizations: the
        # address gets one mail listing both, as before, and neither account
        # may read the other's resources in its notifications.
        first, second = fixtures.MarketplaceFixture(), fixtures.MarketplaceFixture()
        address = first.owner.email
        User.objects.filter(pk=second.owner.pk).update(email=address)
        mine, theirs = self.stale_resource(first), self.stale_resource(second)

        resources_tasks.notify_about_stale_resource()

        self.assertEqual(mailed_addresses(mail.outbox), [address])
        body = mail.outbox[0].body
        self.assertIn(mine.name, body)
        self.assertIn(theirs.name, body)
        self.assertEqual(recorded_recipients(self.key), {(None, address)})
        for owner in (first.owner, second.owner):
            self.client.force_authenticate(owner)
            response = self.client.get("/api/my-notifications/")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, [])


class EndingRecipientTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()

    def test_resource_ending_is_recorded_for_each_member_with_the_resource(self):
        key = "marketplace.notification_about_resource_ending"
        enable_notifications(key)
        manager = self.fixture.manager
        self.fixture.resource.end_date = datetime.date(2020, 1, 8)
        self.fixture.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()

        self.assertEqual(mailed_addresses(mail.outbox), [manager.email])
        self.assertEqual(recorded_recipients(key), {(manager, manager.email)})
        self.assertEqual(recorded_scopes(key), {self.fixture.resource})

    def test_project_ending_is_recorded_with_the_project(self):
        key = "marketplace.notification_about_project_ending"
        enable_notifications(key)
        manager, owner = self.fixture.manager, self.fixture.owner
        self.fixture.project.end_date = datetime.date(2020, 1, 8)
        self.fixture.project.save()

        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_project_ending()

        self.assertEqual(
            mailed_addresses(mail.outbox), sorted([manager.email, owner.email])
        )
        self.assertEqual(
            recorded_recipients(key), {(manager, manager.email), (owner, owner.email)}
        )
        self.assertEqual(recorded_scopes(key), {self.fixture.project})


class ResourceScopeVisibilityTest(test.APITestCase):
    """A resource is linked on my-notifications only for whoever may see it."""

    def test_project_members_see_the_resource_and_others_do_not(self):
        fixture = fixtures.MarketplaceFixture()
        enable_notifications("marketplace.marketplace_resource_update_succeeded")
        # The provider's owner does not see the consumer's resource.
        member, outsider = fixture.manager, fixture.offering_owner

        core_utils.broadcast_mail(
            "marketplace",
            "marketplace_resource_update_succeeded",
            {},
            [member, outsider],
            rendered=("Subject", "Text", "<p>Html</p>"),
            scope=fixture.resource,
        )

        self.client.force_authenticate(member)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertEqual(row["scope_type"], "marketplace.resource")
        self.assertEqual(row["scope_uuid"], fixture.resource.uuid.hex)

        self.client.force_authenticate(outsider)
        [row] = self.client.get("/api/my-notifications/").data
        self.assertIsNone(row["scope_type"])
        self.assertIsNone(row["scope_uuid"])
