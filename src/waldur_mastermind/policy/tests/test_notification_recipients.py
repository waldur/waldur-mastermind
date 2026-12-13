"""Policy alerts are recorded against the accounts they go to, with the
resource concerned (waldur/waldur-mastermind#1654)."""

from unittest import mock

from django.core import mail
from rest_framework import test

from waldur_core.core.tests.helpers import (
    enable_notifications,
    mailed_addresses,
    recorded_recipients,
    recorded_scopes,
)
from waldur_core.permissions.fixtures import CustomerRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import tasks
from waldur_mastermind.policy.tests import factories


class SlurmUsageAlertRecipientTest(test.APITestCase):
    # The alert has no templates on develop, so it is rendered here.
    @mock.patch(
        "waldur_core.core.utils.render_mail",
        return_value=("Usage", "Usage is high", "<p>Usage is high</p>"),
    )
    def test_mailable_owners_are_recorded_with_the_resource(self, _):
        key = "policy_notifications.slurm_resource_usage_threshold_exceeded"
        enable_notifications(key)
        fixture = marketplace_fixtures.MarketplaceFixture()
        owner = fixture.owner
        silent = structure_factories.UserFactory(notifications_enabled=False)
        fixture.customer.add_user(silent, CustomerRole.OWNER)
        policy = factories.SlurmPeriodicUsagePolicyFactory(
            scope=fixture.resource.offering
        )

        tasks.notify_about_resource_usage(
            fixture.resource.uuid.hex, policy.uuid.hex, 85.0
        )

        self.assertEqual(mailed_addresses(mail.outbox), [owner.email])
        self.assertEqual(recorded_recipients(key), {(owner, owner.email)})
        self.assertEqual(recorded_scopes(key), {fixture.resource})
