"""The mail of policies that limit usage and not cost."""

import importlib
from datetime import timedelta
from unittest import mock

from ddt import data, ddt
from django.apps import apps
from django.core import mail
from django.core.mail import EmailMessage, EmailMultiAlternatives
from django.test import override_settings
from django.utils import timezone
from rest_framework import test

from waldur_core.core import utils as core_utils
from waldur_core.core.models import Notification
from waldur_core.core.tests.helpers import enable_notifications, mailed_addresses
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures
from waldur_mastermind.policy import models, tasks
from waldur_mastermind.policy.tests import factories

migration = importlib.import_module(
    "waldur_mastermind.policy.migrations.0023_forget_slurm_notifications_never_sent"
)

EXTERNAL = {"notify_external_user": "one@example.com, two@example.com"}
ADDRESSES = ["one@example.com", "two@example.com"]


def html_of(message: EmailMessage) -> str:
    assert isinstance(message, EmailMultiAlternatives)
    return str(message.alternatives[0][0])


class UsagePolicyMailTest(test.APITestCase):
    def setUp(self):
        enable_notifications(
            "marketplace_policy.notification_about_project_cost_exceeded_limit"
        )
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.owner = self.fixture.owner

    def _notify(self, task, policy):
        task(core_utils.serialize_instance(policy))

    def assertMailIsAboutUsage(self, scope):
        for message in mail.outbox:
            self.assertIn(f"{scope.name} usage has exceeded the limit", message.subject)
            for text in (message.subject, message.body, html_of(message)):
                self.assertNotIn("cost", text)
                self.assertNotIn("limit of", text)

    def test_external_addresses_of_an_offering_usage_policy(self):
        policy = factories.OfferingUsagePolicyFactory(
            scope=self.fixture.offering, options=EXTERNAL
        )
        self._notify(tasks.notify_external_user, policy)
        self.assertEqual(sorted(mailed_addresses(mail.outbox)), ADDRESSES)
        self.assertMailIsAboutUsage(self.fixture.offering)

    def test_external_addresses_of_a_customer_usage_policy(self):
        policy = factories.CustomerComponentUsagePolicyFactory(
            scope=self.fixture.customer, options=EXTERNAL
        )
        self._notify(tasks.notify_external_user, policy)
        self.assertEqual(sorted(mailed_addresses(mail.outbox)), ADDRESSES)
        self.assertMailIsAboutUsage(self.fixture.customer)

    def test_owners_of_a_customer_usage_policy(self):
        policy = factories.CustomerComponentUsagePolicyFactory(
            scope=self.fixture.customer
        )
        self._notify(tasks.notify_customer_owners, policy)
        self.assertEqual(mailed_addresses(mail.outbox), [self.owner.email])
        self.assertMailIsAboutUsage(self.fixture.customer)

    def test_cost_policy_still_names_its_limit(self):
        policy = factories.CustomerEstimatedCostPolicyFactory(
            scope=self.fixture.customer, options=EXTERNAL
        )
        self._notify(tasks.notify_external_user, policy)
        self.assertEqual(sorted(mailed_addresses(mail.outbox)), ADDRESSES)
        self.assertIn("cost has exceeded the limit", mail.outbox[0].subject)
        self.assertIn("cost has exceeded the limit of 10", mail.outbox[0].body)

    def test_nothing_is_sent_without_an_address(self):
        policy = factories.OfferingUsagePolicyFactory(
            scope=self.fixture.offering, options={"notify_external_user": ""}
        )
        self._notify(tasks.notify_external_user, policy)
        self.assertEqual(mail.outbox, [])


@ddt
@override_settings(CELERY_TASK_ALWAYS_EAGER=True)
class SlurmPolicyMailTest(test.APITestCase):
    def setUp(self):
        enable_notifications(
            "marketplace_policy.notification_about_project_cost_exceeded_limit",
            "policy_notifications.slurm_resource_usage_threshold_exceeded",
        )
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.owner = self.fixture.owner
        self.resource = self.fixture.resource
        self.policy = factories.SlurmPeriodicUsagePolicyFactory(
            scope=self.resource.offering,
            actions="notify_organization_owners,notify_external_user",
            options=EXTERNAL,
        )
        self.usage = {self.resource.pk: 90.0}
        patcher = mock.patch.object(
            models.SlurmPeriodicUsagePolicy,
            "get_resource_usage_percentage",
            lambda _, resource, period=None: self.usage.get(resource.pk, 0),
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _evaluate(self, resource=None):
        resource = resource or self.resource
        tasks.evaluate_resource_against_policy(resource.uuid.hex, self.policy.uuid.hex)

    def _mailed(self):
        addresses = sorted(mailed_addresses(mail.outbox))
        mail.outbox.clear()
        return addresses

    def test_evaluation_of_a_resource_notifies_everyone(self):
        self._evaluate()
        for message in mail.outbox:
            self.assertIn(self.resource.name, message.subject)
            self.assertIn("90% of its allocation", message.body)
            self.assertIn("90% of its allocation", html_of(message))
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))

    def test_nobody_is_notified_below_the_threshold(self):
        self.usage[self.resource.pk] = 79.0
        self._evaluate()
        tasks.check_polices()
        self.assertEqual(self._mailed(), [])

    def test_notification_is_not_repeated(self):
        self._evaluate()
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))
        for _attempt in range(2):
            self._evaluate()
            tasks.check_polices()
        self.assertEqual(self._mailed(), [])

    def test_periodic_check_notifies_once(self):
        tasks.check_polices()
        self.assertEqual(self._mailed(), ADDRESSES)
        tasks.check_polices()
        self.assertEqual(self._mailed(), [])
        # The owners are told when the resource is evaluated.
        self._evaluate()
        self.assertEqual(self._mailed(), [self.owner.email])

    @data("sweep", "evaluation")
    def test_simultaneous_evaluation_does_not_repeat_it(self, other):
        task = tasks.notify_external_user_about_resource_usage
        original = task.delay

        def overlap(*args):
            with mock.patch.object(task, "delay", original):
                if other == "sweep":
                    tasks.check_polices()
                else:
                    self._evaluate()
                original(*args)

        with mock.patch.object(task, "delay", side_effect=overlap):
            self._evaluate()
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))

    def test_cleanup_of_the_log_does_not_repeat_it(self):
        logs = models.SlurmPolicyEvaluationLog.objects
        with mock.patch.object(
            models.SlurmPeriodicUsagePolicy,
            "_get_current_period",
            lambda policy: policy.running_periods()[-1],
        ):
            self._evaluate()
            self._mailed()
            self._evaluate()
            logs.update(evaluated_at=timezone.now() - timedelta(days=1000))
            tasks.cleanup_slurm_evaluation_logs()
            self.assertEqual(logs.count(), 1)
            self._evaluate()
        self.assertEqual(self._mailed(), [])
        logs.update(
            evaluated_at=timezone.now() - timedelta(days=1000), billing_period="2001"
        )
        tasks.cleanup_slurm_evaluation_logs()
        self.assertFalse(logs.exists())

    def test_mail_switched_on_later_is_sent(self):
        notifications = Notification.objects.filter(
            key="policy_notifications.slurm_resource_usage_threshold_exceeded"
        )
        notifications.update(enabled=False)
        tasks.check_polices()
        self._evaluate()
        self.assertEqual(self._mailed(), [])
        notifications.update(enabled=True)
        self._evaluate()
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))

    @data("evaluation", "sweep")
    def test_mail_that_could_not_be_queued_is_sent_later(self, by):
        evaluate = self._evaluate if by == "evaluation" else tasks.check_polices
        with mock.patch.object(
            tasks.notify_external_user_about_resource_usage,
            "delay",
            side_effect=ConnectionError,
        ):
            evaluate()
        # One that fails does not stop the other.
        owners = [self.owner.email] if by == "evaluation" else []
        self.assertEqual(self._mailed(), owners)
        self._evaluate()
        self._evaluate()
        self.assertEqual(
            self._mailed(), sorted({*ADDRESSES, self.owner.email} - set(owners))
        )

    def test_mail_recorded_before_it_existed_is_sent(self):
        logs = models.SlurmPolicyEvaluationLog.objects
        log = logs.create(
            policy=self.policy,
            resource=self.resource,
            billing_period=self.policy._get_current_period(),
            usage_percentage=90,
            grace_limit_percentage=120,
            actions_taken=["downscale", "notify"],
            previous_state={},
            new_state={},
        )
        migration.forget_notifications_never_sent(apps, None)
        log.refresh_from_db()
        self.assertEqual(log.actions_taken, ["downscale"])
        self._evaluate()
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))

    def test_each_resource_is_notified_of(self):
        self._evaluate()
        self._mailed()
        other = marketplace_factories.ResourceFactory(
            offering=self.resource.offering, project=self.fixture.project
        )
        self.usage[other.pk] = 85.0
        self._evaluate(other)
        self.assertEqual(self._mailed(), sorted([*ADDRESSES, self.owner.email]))

    def test_external_addresses_added_later_are_notified(self):
        self.policy.actions = "notify_organization_owners"
        self.policy.save()
        self._evaluate()
        self.assertEqual(self._mailed(), [self.owner.email])
        self.policy.actions = "notify_organization_owners,notify_external_user"
        self.policy.save()
        self._evaluate()
        self.assertEqual(self._mailed(), ADDRESSES)

    @data("notify_organization_owners", "notify_external_user")
    def test_policy_stays_fired_while_usage_is_over_the_threshold(self, action):
        self.policy.actions = action
        self.policy.save()
        for _attempt in range(2):
            self._evaluate()
            self.policy.refresh_from_db()
            self.assertTrue(self.policy.has_fired)
        self.usage[self.resource.pk] = 10.0
        self._evaluate()
        self.policy.refresh_from_db()
        self.assertFalse(self.policy.has_fired)
