import datetime
from unittest import mock
from unittest.mock import patch

from dateutil.relativedelta import relativedelta
from ddt import data, ddt, unpack
from django.core import mail
from django.test import override_settings
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.configuration import config
from waldur_core.configuration.testing import override_config
from waldur_core.core import models as core_models
from waldur_core.core import utils as core_utils
from waldur_core.core import validators as core_validators
from waldur_core.core.enums import CoreStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.fixtures import CustomerRole, ProjectRole
from waldur_core.structure.registry import SupportedServices
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.common.enums import Units
from waldur_mastermind.invoices.tests import factories as invoices_factories
from waldur_mastermind.marketplace import models, tasks
from waldur_mastermind.marketplace.accounts import tasks as accounts_tasks
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_INSTANCE_OFFERING,
    BillingTypes,
    OfferingStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
    RobotAccountStates,
)
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_openstack.tests.fixtures import OpenStackFixture

from . import factories, fixtures


class CalculateUsageForCurrentMonthTest(test.APITestCase):
    def setUp(self):
        offering = factories.OfferingFactory()
        plan = factories.PlanFactory(offering=offering)
        resource = factories.ResourceFactory(offering=offering)
        category_component = factories.CategoryComponentFactory()
        self.offering_component = factories.OfferingComponentFactory(
            offering=offering,
            parent=category_component,
            billing_type=BillingTypes.USAGE,
        )
        factories.PlanComponentFactory(plan=plan, component=self.offering_component)
        plan_period = models.ResourcePlanPeriod.objects.create(
            resource=resource, plan=plan, start=timezone.now()
        )
        models.ComponentUsage.objects.create(
            resource=resource,
            component=self.offering_component,
            usage=10,
            date=timezone.now(),
            billing_period=core_utils.month_start(timezone.now()),
            plan_period=plan_period,
        )

    def test_calculate_usage_if_category_component_is_set(self):
        tasks.calculate_usage_for_current_month()
        self.assertEqual(models.CategoryComponentUsage.objects.count(), 2)

    def test_calculate_usage_if_category_component_is_not_set(self):
        self.offering_component.parent = None
        self.offering_component.save()
        tasks.calculate_usage_for_current_month()
        self.assertEqual(models.CategoryComponentUsage.objects.count(), 0)

    def test_calculate_usage_is_idempotent(self):
        tasks.calculate_usage_for_current_month()
        self.assertEqual(models.CategoryComponentUsage.objects.count(), 2)

        # Re-running must update existing rows in place, not create duplicates.
        models.ComponentUsage.objects.update(usage=25)
        tasks.calculate_usage_for_current_month()
        self.assertEqual(models.CategoryComponentUsage.objects.count(), 2)
        self.assertEqual(
            set(
                models.CategoryComponentUsage.objects.values_list(
                    "reported_usage", flat=True
                )
            ),
            {25},
        )


class NotificationTest(test.APITestCase):
    @patch("waldur_mastermind.marketplace.orders.tasks.core_utils.broadcast_mail")
    def test_notify_user_that_order_been_rejected(self, mock_broadcast_mail):
        """
        Test that when an order is rejected, a notification is sent to the user who created the order.

        This test verifies:
        1. The notification task is called with the correct template
        2. The email is sent to the user who created the order
        3. The context contains the necessary information about the rejected order
        """
        fixture = fixtures.MarketplaceFixture()
        order = fixture.order

        # Call the task that sends the notification
        orders_tasks.notify_user_that_order_been_rejected(order.uuid.hex)

        # Verify that broadcast_mail was called
        mock_broadcast_mail.assert_called_once(), "Notification email was not sent"

        # Verify the correct template was used
        self.assertEqual(
            mock_broadcast_mail.call_args[0][1],
            "notification_to_user_that_order_been_rejected",
            "Wrong email template was used for notification",
        )

        # Verify the email was sent to the user who created the order
        recipients = mock_broadcast_mail.call_args[0][3]
        self.assertEqual(len(recipients), 1, "There should be exactly one recipient")
        self.assertEqual(
            recipients[0],
            order.created_by.email,
            "Notification was not sent to the user who created the order",
        )

        # Verify the context contains the necessary information
        context = mock_broadcast_mail.call_args[0][2]
        self.assertIn("order", context, "Context is missing the order object")
        self.assertEqual(context["order"], order, "Context contains wrong order object")
        self.assertIn("order_url", context, "Context is missing the order URL")
        self.assertIn("site_name", context, "Context is missing the site name")
        self.assertIn("order_type", context, "Context is missing the order type")


class ResourceEndDateNotificationTest(test.APITestCase):
    def test_notify_about_resource_scheduled_termination(self):
        fixture = fixtures.MarketplaceFixture()
        admin = fixture.admin
        manager = fixture.manager
        event_type = "marketplace_resource_termination_scheduled"
        structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid,
            fixture.offering_owner.uuid,
        )
        recipients = {m.to[0] for m in mail.outbox}
        self.assertEqual(recipients, {admin.email, manager.email})
        self.assertEqual(len(mail.outbox), 2)
        self.assertTrue(fixture.resource.name in mail.outbox[0].body)
        self.assertTrue(fixture.resource.name in mail.outbox[0].subject)

    def test_mail_is_not_sent_if_there_are_no_project_admin_or_manager(self):
        fixture = fixtures.MarketplaceFixture()
        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid,
            fixture.offering_owner.uuid,
        )
        self.assertEqual(len(mail.outbox), 0)

    @patch("waldur_mastermind.marketplace.resources.tasks.core_utils.broadcast_mail")
    def test_notification_uses_different_templates_for_staff_and_other_users(
        self, mock_broadcast_mail
    ):
        fixture = fixtures.MarketplaceFixture()
        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid, fixture.offering_owner.uuid, False
        )
        mock_broadcast_mail.assert_called()
        self.assertEqual(
            mock_broadcast_mail.call_args[0][1],
            "marketplace_resource_termination_scheduled",
        )

        resources_tasks.notify_about_resource_termination(
            fixture.resource.uuid, fixture.offering_owner.uuid, True
        )
        mock_broadcast_mail.assert_called()
        self.assertEqual(
            mock_broadcast_mail.call_args[0][1],
            "marketplace_resource_termination_scheduled_staff",
        )


class TerminateResource(test.APITestCase):
    def setUp(self):
        fixture = structure_fixtures.UserFixture()
        self.user = fixture.staff
        offering = factories.OfferingFactory()
        self.resource = factories.ResourceFactory(offering=offering)
        factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.TERMINATE,
            state=OrderStates.EXECUTING,
        )

    @patch("waldur_mastermind.marketplace.resources.utils.logger.info")
    def test_not_raise_exception_if_order_has_not_been_created(
        self, mock_logger: mock.Mock
    ):
        resources_tasks.terminate_resource(
            core_utils.serialize_instance(self.resource),
            core_utils.serialize_instance(self.user),
        )
        mock_logger.assert_called_once_with(
            "Terminate order has not been created because other executing orders exist."
        )


class ProjectEndDateTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.project.end_date = datetime.datetime(
            day=1, month=1, year=2020
        ).date()
        self.fixture.project.save()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()
        self.fixture.manager
        self.fixture.owner

    def test_terminate_resources_if_project_end_date_has_been_reached(self):
        with freeze_time("2020-01-02"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
            self.assertTrue(
                models.Order.objects.filter(
                    resource=self.fixture.resource,
                    type=OrderTypes.TERMINATE,
                ).count()
            )
            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            # BASIC_OFFERING skips consumer review but not provider review
            # (order_should_not_be_reviewed_by_provider returns False for it),
            # so the order lands in PENDING_PROVIDER, not EXECUTING.
            self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
            # Nobody requested the project's end date, and the resource was
            # ordered by a person rather than on anybody's behalf, so nobody is
            # named: the order is the robot's.
            self.assertEqual(order.created_by, core_utils.get_system_robot())
            self.assertFalse(order.placed_automatically)

    def test_terminate_resources_if_project_end_date_requested_by_cannot_approve_order(
        self,
    ):
        # Regression: project.end_date_requested_by is a distinct fallback from
        # resource.end_date_requested_by (utils.schedule_resources_termination)
        # and can equally be an ordinary project manager who lacks ORDER.APPROVE.
        # The order still gets created and lands in PENDING_CONSUMER, but
        # terminate_resource force-approves it immediately as the system robot
        # — created_by (the manager, for audit) stays untouched, only who
        # reviewed it changes.
        ProjectRole.MANAGER.add_permission(PermissionEnum.UPDATE_RESOURCE)
        ProjectRole.MANAGER.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        ProjectRole.MANAGER.add_permission(PermissionEnum.APPROVE_PRIVATE_ORDER)

        self.fixture.project.end_date_requested_by = self.fixture.manager
        self.fixture.project.save()

        system_robot = core_utils.get_system_robot()

        with freeze_time("2020-01-02"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        self.assertEqual(order.created_by, self.fixture.manager)
        self.assertEqual(order.consumer_reviewed_by, system_robot)

    def test_notification_about_project_ending(self):
        project_2 = structure_factories.ProjectFactory(
            customer=self.fixture.customer,
            end_date=datetime.datetime(day=1, month=1, year=2020),
        )
        project_2.add_user(self.fixture.manager, ProjectRole.MANAGER)

        with freeze_time("2019-12-25"):
            event_type = "notification_about_project_ending"
            structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
            resources_tasks.notification_about_project_ending()

            self.assertEqual(
                len(mail.outbox), 2
            )  # we only have 2 emails, not 4, because batch sending is used

            subject = "Your 2 projects will be deleted on 01/01/2020."
            self.assertEqual(mail.outbox[0].subject, subject)
            self.assertEqual(mail.outbox[1].subject, subject)

            self.assertEqual(
                {mail.outbox[0].to[0], mail.outbox[1].to[0]},
                {self.fixture.manager.email, self.fixture.owner.email},
            )

            self.assertTrue(self.fixture.project.uuid.hex in mail.outbox[0].body)
            self.assertTrue(project_2.uuid.hex in mail.outbox[0].body)
            self.assertTrue(self.fixture.project.uuid.hex in mail.outbox[1].body)
            self.assertTrue(project_2.uuid.hex in mail.outbox[1].body)

    def test_member_of_other_project_is_excluded(self):
        other_project = structure_factories.ProjectFactory(
            customer=self.fixture.customer
        )
        manager = structure_factories.UserFactory()
        other_project.add_user(manager, ProjectRole.MANAGER)

        with freeze_time("2019-12-25"):
            event_type = "notification_about_project_ending"
            structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
            resources_tasks.notification_about_project_ending()

            self.assertEqual(len(mail.outbox), 2)
            self.assertEqual(
                {mail.outbox[0].to[0], mail.outbox[1].to[0]},
                {self.fixture.manager.email, self.fixture.owner.email},
            )

    @freeze_time("2020-01-02")
    def test_expired_project_is_deleted_if_there_are_no_active_resources(self):
        self.fixture.resource.set_state_terminated()
        self.fixture.resource.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.fixture.project.refresh_from_db()
        self.assertTrue(self.fixture.project.is_removed)

    @freeze_time("2020-01-02")
    def test_expired_project_is_not_deleted_if_there_are_active_resources(self):
        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        self.fixture.project.refresh_from_db()

    @freeze_time("2020-01-02")
    def test_expired_project_is_not_deleted_if_there_are_terminating_resources(self):
        self.fixture.resource.set_state_terminating()
        self.fixture.resource.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        self.fixture.project.refresh_from_db()


class GracePeriodPausingTest(test.APITestCase):
    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        # Project end_date in the past, but grace period extends beyond today
        self.fixture.project.end_date = datetime.date(2020, 1, 1)
        self.fixture.project.grace_period_days = 30
        self.fixture.project.save()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()

    @freeze_time("2020-01-15")
    def test_resource_is_paused_when_project_in_grace_period_and_offering_opts_in(self):
        self.fixture.offering.plugin_options = {"supports_pausing": True}
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.fixture.resource.refresh_from_db()
        self.assertTrue(self.fixture.resource.paused)

    @freeze_time("2020-01-15")
    def test_resource_stays_active_when_offering_opts_out(self):
        self.fixture.offering.plugin_options = {"supports_pausing": False}
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.fixture.resource.refresh_from_db()
        self.assertFalse(self.fixture.resource.paused)

    @freeze_time("2020-01-15")
    def test_already_paused_resource_is_not_saved_again(self):
        self.fixture.offering.plugin_options = {"supports_pausing": True}
        self.fixture.offering.save()
        self.fixture.resource.paused = True
        self.fixture.resource.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.fixture.resource.refresh_from_db()
        self.assertTrue(self.fixture.resource.paused)

    @freeze_time("2020-02-01")
    def test_resources_terminated_after_grace_period_ends(self):
        """After effective_end_date passes, resources are terminated regardless of supports_pausing."""
        self.fixture.offering.plugin_options = {"supports_pausing": True}
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.assertTrue(
            models.Order.objects.filter(
                resource=self.fixture.resource,
                type=OrderTypes.TERMINATE,
            ).exists()
        )


class GracePeriodDisableTest(test.APITestCase):
    """Offerings with plugin_options.disable_grace_period terminate on the
    project end date, ignoring the grace window, and are never paused."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        # end_date in the past; grace period would extend termination to 2020-01-31
        self.fixture.project.end_date = datetime.date(2020, 1, 1)
        self.fixture.project.grace_period_days = 30
        self.fixture.project.save()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()

    @freeze_time("2020-01-15")
    def test_grace_disabled_resource_is_terminated_within_grace_window(self):
        self.fixture.offering.plugin_options = {"disable_grace_period": True}
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.assertTrue(
            models.Order.objects.filter(
                resource=self.fixture.resource,
                type=OrderTypes.TERMINATE,
            ).exists()
        )

    @freeze_time("2020-01-15")
    def test_normal_resource_is_not_terminated_within_grace_window(self):
        # Control: without the flag, the resource survives the grace window.
        self.fixture.offering.plugin_options = {}
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.assertFalse(
            models.Order.objects.filter(
                resource=self.fixture.resource,
                type=OrderTypes.TERMINATE,
            ).exists()
        )

    @freeze_time("2020-01-15")
    def test_grace_disabled_resource_is_terminated_not_grace_paused(self):
        # supports_pausing would normally pause during grace; disable_grace_period
        # takes precedence and the resource is terminated instead. It is still
        # paused first, so it takes no new work while the termination runs.
        self.fixture.offering.plugin_options = {
            "supports_pausing": True,
            "disable_grace_period": True,
        }
        self.fixture.offering.save()

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.fixture.resource.refresh_from_db()
        self.assertTrue(self.fixture.resource.paused)
        self.assertTrue(
            models.Order.objects.filter(
                resource=self.fixture.resource,
                type=OrderTypes.TERMINATE,
            ).exists()
        )


class ProjectEndingOfferingGraceMailTest(test.APITestCase):
    """The project-ending mail names the project date, and lists any resource
    that terminates on a different one."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.project.end_date = datetime.date(2020, 1, 1)
        self.fixture.project.grace_period_days = 30
        self.fixture.project.save()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.end_date = None
        self.fixture.resource.save()
        self.fixture.manager
        self.fixture.owner
        structure_factories.NotificationFactory(
            key="marketplace.notification_about_project_ending"
        )

    def _send(self):
        mail.outbox = []
        with freeze_time("2020-01-24"):
            resources_tasks.notification_about_project_ending()
        self.assertEqual(len(mail.outbox), 2)
        return mail.outbox[0]

    def test_resources_that_follow_the_project_keep_the_deletion_mail(self):
        message = self._send()
        self.assertEqual(message.subject, "Project will be deleted on 31/01/2020.")
        self.assertIn("termination of all resources in the project", message.body)
        self.assertNotIn(self.fixture.offering.name, message.body)
        self.assertIn("\n\nEnd of the project will lead", message.body)
        self.assertNotIn("\n\n\nEnd of the project", message.body)

    def test_a_longer_offering_grace_is_listed_on_its_own_date(self):
        offering = factories.OfferingFactory(plugin_options={"grace_period_days": 40})
        resource = factories.ResourceFactory(
            project=self.fixture.project, offering=offering
        )
        resource.set_state_ok()
        resource.save()

        message = self._send()
        self.assertEqual(message.subject, "Project reaches its end date on 31/01/2020.")
        self.assertIn("1 resource terminates on the project end date", message.body)
        self.assertIn(
            f"1 resource of {offering.name} terminates on 10/02/2020.",
            message.body,
        )
        self.assertNotIn("will be deleted", message.subject)
        self.assertNotIn("termination of all resources", message.body)
        self.assertIn("no resource is left", message.body)

    def test_every_resource_on_another_date_has_no_project_date_line(self):
        self.fixture.offering.plugin_options = {"grace_period_days": 0}
        self.fixture.offering.save()

        message = self._send()
        self.assertEqual(message.subject, "Project reaches its end date on 31/01/2020.")
        self.assertNotIn("on the project end date", message.body)
        self.assertIn(
            f"1 resource of {self.fixture.offering.name} is being terminated (due 01/01/2020).",
            message.body,
        )

    def test_a_child_resource_does_not_change_the_project_mail(self):
        child = factories.OfferingFactory(
            parent=self.fixture.offering, plugin_options={"grace_period_days": 0}
        )
        resource = factories.ResourceFactory(
            project=self.fixture.project, offering=child
        )
        resource.set_state_ok()
        resource.save()

        message = self._send()
        self.assertEqual(message.subject, "Project will be deleted on 31/01/2020.")
        self.assertNotIn(child.name, message.body)

    def test_offerings_with_the_same_name_stay_on_separate_lines(self):
        first = factories.OfferingFactory(
            name="Shared", plugin_options={"grace_period_days": 40}
        )
        second = factories.OfferingFactory(
            name="Shared", plugin_options={"grace_period_days": 50}
        )
        for offering in (first, second):
            resource = factories.ResourceFactory(
                project=self.fixture.project, offering=offering
            )
            resource.set_state_ok()
            resource.save()

        message = self._send()
        self.assertEqual(message.body.count("resource of Shared terminates on"), 2)
        self.assertIn("terminates on 10/02/2020", message.body)
        self.assertIn("terminates on 20/02/2020", message.body)


class ResourceEndingNotificationGraceTest(test.APITestCase):
    """notification_about_resource_ending fires on the resource's effective end
    date, so grace-disabled resources (which terminate on the raw project end
    date, without an own end date) are included when the project has a grace
    window."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()
        self.fixture.manager  # project user who receives the notification
        structure_factories.NotificationFactory(
            key="marketplace.notification_about_resource_ending"
        )

    def _configure(self, project_end_date, grace, plugin_options):
        self.fixture.project.end_date = project_end_date
        self.fixture.project.grace_period_days = grace
        self.fixture.project.save()
        self.fixture.offering.plugin_options = plugin_options
        self.fixture.offering.save()

    def test_grace_disabled_resource_notified_by_raw_project_end_date(self):
        # Project raw end date is 7 days out; grace-disabled → terminates then.
        self._configure(datetime.date(2020, 1, 8), 30, {"disable_grace_period": True})
        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()
        self.assertTrue(mail.outbox)
        self.assertIn(self.fixture.resource.name, mail.outbox[0].subject)

    def test_normal_resource_without_own_end_date_is_not_notified(self):
        # Normal offering with no own end date → the project-ending notice covers
        # it, so notification_about_resource_ending stays silent.
        self._configure(datetime.date(2020, 1, 8), 30, {})
        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()
        self.assertFalse(mail.outbox)

    def test_grace_disabled_without_grace_window_is_not_double_notified(self):
        # grace = 0 → raw == effective → project-ending notice covers it.
        self._configure(datetime.date(2020, 1, 8), 0, {"disable_grace_period": True})
        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()
        self.assertFalse(mail.outbox)

    def test_own_end_date_resource_is_still_notified(self):
        # Regression: the original behaviour (own end date approaching) is kept.
        self._configure(None, 0, {})
        self.fixture.resource.end_date = datetime.date(2020, 1, 8)
        self.fixture.resource.save()
        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()
        self.assertTrue(mail.outbox)
        self.assertIn(self.fixture.resource.name, mail.outbox[0].subject)

    def test_offering_grace_reminds_before_the_shifted_own_end_date(self):
        # Own end date 2020-01-01 plus 10 days: terminates 2020-01-11.
        self._configure(None, 0, {"grace_period_days": 10})
        self.fixture.resource.end_date = datetime.date(2020, 1, 1)
        self.fixture.resource.save()
        with freeze_time("2020-01-04"):
            resources_tasks.notification_about_resource_ending()
        self.assertTrue(mail.outbox)
        self.assertIn(self.fixture.resource.name, mail.outbox[0].subject)

    def test_offering_grace_does_not_remind_on_the_raw_own_end_date(self):
        # 7 days before the raw date, but it terminates 10 days later than that.
        self._configure(None, 0, {"grace_period_days": 10})
        self.fixture.resource.end_date = datetime.date(2020, 1, 8)
        self.fixture.resource.save()
        with freeze_time("2020-01-01"):
            resources_tasks.notification_about_resource_ending()
        self.assertFalse(mail.outbox)

    def test_offering_grace_shorter_than_the_project_reminds_on_its_own_date(self):
        # The project notice announces 2020-01-31; this offering ends 2020-01-11.
        self._configure(datetime.date(2020, 1, 1), 30, {"grace_period_days": 10})
        with freeze_time("2020-01-04"):
            resources_tasks.notification_about_resource_ending()
        self.assertTrue(mail.outbox)
        self.assertIn(self.fixture.resource.name, mail.outbox[0].subject)

    def test_offering_grace_equal_to_the_project_is_not_double_notified(self):
        # Both end on 2020-01-31, which the project-ending notice announces.
        self._configure(datetime.date(2020, 1, 1), 30, {"grace_period_days": 30})
        with freeze_time("2020-01-24"):
            resources_tasks.notification_about_resource_ending()
        self.assertFalse(mail.outbox)


@ddt
class ResourceEndingReminderScheduleTest(test.APITestCase):
    """The reminder email follows the offering's resource_expiration_reminders,
    as the dashboard does (#1020)."""

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.resource.end_date = datetime.date(2020, 4, 1)
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()
        self.fixture.manager
        structure_factories.NotificationFactory(
            key="marketplace.notification_about_resource_ending"
        )

    def _mail_sent_days_before(self, days, plugin_options):
        self.fixture.offering.plugin_options = plugin_options
        self.fixture.offering.save()
        day = datetime.date(2020, 4, 1) - datetime.timedelta(days=days)
        mail.outbox = []
        with freeze_time(day):
            resources_tasks.notification_about_resource_ending()
        return bool(mail.outbox)

    @data(90, 30, 3, 1)
    def test_mail_on_each_day_of_the_offering_schedule(self, days):
        options = {"resource_expiration_reminders": [90, 30, 3, 1]}
        self.assertTrue(self._mail_sent_days_before(days, options))

    def test_day_past_the_calendar_does_not_stop_the_mail(self):
        options = {"resource_expiration_reminders": [3000000, 30]}
        self.assertTrue(self._mail_sent_days_before(30, options))

    @data(30, 7)
    def test_schedule_with_too_many_days_uses_the_default_days(self, days):
        # Stored without the API, e.g. pulled from a remote offering.
        options = {"resource_expiration_reminders": list(range(1, 3651))}
        self.assertEqual(self._mail_sent_days_before(days, options), days == 7)

    def test_schedule_of_only_oversized_days_uses_the_default_days(self):
        options = {"resource_expiration_reminders": [3000000]}
        self.assertTrue(self._mail_sent_days_before(7, options))

    @data(60, 7, 2)
    def test_no_mail_on_days_outside_the_offering_schedule(self, days):
        options = {"resource_expiration_reminders": [90, 30, 3, 1]}
        self.assertFalse(self._mail_sent_days_before(days, options))

    @data((7, True), (1, True), (30, False), (3, False))
    @unpack
    def test_offering_without_schedule_keeps_7_and_1(self, days, expected):
        self.assertEqual(self._mail_sent_days_before(days, {}), expected)

    def _mail_sent_on(self, day):
        mail.outbox = []
        with freeze_time(day):
            resources_tasks.notification_about_resource_ending()
        return bool(mail.outbox)

    def test_another_offerings_schedule_does_not_pull_in_this_resource(self):
        # The resource ends on a day another offering's schedule names, while its
        # project ends inside its grace window. On develop it was never a
        # candidate; the project-ending notice covers it.
        factories.OfferingFactory(
            plugin_options={"resource_expiration_reminders": [30]}
        )
        self.fixture.resource.end_date = datetime.date(2020, 1, 31)
        self.fixture.resource.save()
        self.fixture.project.end_date = datetime.date(2020, 1, 3)
        self.fixture.project.grace_period_days = 5
        self.fixture.project.save()
        self.assertFalse(self._mail_sent_on("2020-01-01"))

    def test_grace_disabled_project_end_is_still_announced_with_a_schedule(self):
        # Own end date on the offering's schedule (30 days), project ending
        # without grace in 7 days: the project-end reminder still goes out.
        self.fixture.offering.plugin_options = {
            "disable_grace_period": True,
            "resource_expiration_reminders": [30, 3],
        }
        self.fixture.offering.save()
        self.fixture.resource.end_date = datetime.date(2020, 1, 31)
        self.fixture.resource.save()
        self.fixture.project.end_date = datetime.date(2020, 1, 8)
        self.fixture.project.grace_period_days = 5
        self.fixture.project.save()
        self.assertTrue(self._mail_sent_on("2020-01-01"))

    @data(0, -2)
    def test_no_mail_on_or_after_the_end_date(self, days):
        options = {"resource_expiration_reminders": [30, 0, -2]}
        self.assertFalse(self._mail_sent_days_before(days, options))
        self.assertTrue(self._mail_sent_days_before(30, options))

    def test_invalid_schedule_falls_back_to_7_and_1(self):
        options = {"resource_expiration_reminders": ["soon"]}
        self.assertTrue(self._mail_sent_days_before(7, options))
        self.assertFalse(self._mail_sent_days_before(30, options))


@ddt
class ResourceEndingEmailRemindersSettingTest(test.APITestCase):
    """Offerings without their own resource_expiration_reminders follow
    RESOURCE_ENDING_EMAIL_REMINDERS."""

    END = datetime.date(2020, 4, 1)

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.fixture.resource.end_date = self.END
        self.fixture.resource.set_state_ok()
        self.fixture.resource.save()
        self.fixture.manager
        structure_factories.NotificationFactory(
            key="marketplace.notification_about_resource_ending"
        )

    def _mail_sent_days_before(self, days, setting, plugin_options=None):
        self.fixture.offering.plugin_options = plugin_options or {}
        self.fixture.offering.save()
        mail.outbox = []
        with override_config(RESOURCE_ENDING_EMAIL_REMINDERS=setting):
            with freeze_time(self.END - datetime.timedelta(days=days)):
                resources_tasks.notification_about_resource_ending()
        return len(mail.outbox)

    @data((60, 1), (30, 1), (45, 0), (7, 0), (1, 0))
    @unpack
    def test_mail_only_on_the_days_of_the_setting(self, days, expected):
        self.assertEqual(self._mail_sent_days_before(days, [60, 30]), expected)

    @data((90, 1), (60, 0), (30, 0), (7, 0))
    @unpack
    def test_offering_schedule_wins_over_the_setting(self, days, expected):
        options = {"resource_expiration_reminders": [90]}
        self.assertEqual(self._mail_sent_days_before(days, [60, 30], options), expected)

    def test_setting_and_offering_schedules_apply_side_by_side(self):
        # Another offering's own schedule leaves this offering on the setting.
        factories.OfferingFactory(
            plugin_options={"resource_expiration_reminders": [90]}
        )
        self.assertEqual(self._mail_sent_days_before(60, [60, 30]), 1)

    def test_offering_schedule_equal_to_the_setting_is_not_mailed_twice(self):
        options = {"resource_expiration_reminders": [60, 30]}
        self.assertEqual(self._mail_sent_days_before(60, [60, 30], options), 1)

    @data((7, 1), (1, 1), (30, 0), (14, 0))
    @unpack
    def test_default_setting_keeps_7_and_1(self, days, expected):
        self.assertEqual(self._mail_sent_days_before(days, [7, 1]), expected)

    def test_not_mailed_until_the_notification_is_switched_on(self):
        # A notification is registered disabled, so neither the default
        # schedule nor a configured one mails anybody until an operator
        # enables this one.
        key = "marketplace.notification_about_resource_ending"
        core_models.Notification.objects.filter(key=key).delete()
        core_models.Notification.objects.create(key=key)
        self.assertEqual(self._mail_sent_days_before(7, [7, 1]), 0)
        self.assertEqual(self._mail_sent_days_before(60, [60, 30]), 0)

    @data(
        [],
        ["soon"],
        [0, -3],
        [3651],
        list(range(1, 12)),
        "60, 30",
        None,
    )
    def test_empty_or_invalid_setting_falls_back_to_7_and_1(self, setting):
        # Stored without validation, e.g. by a deployment settings file.
        self.assertEqual(self._mail_sent_days_before(7, setting), 1)
        self.assertEqual(self._mail_sent_days_before(30, setting), 0)

    @data(
        {"resource_expiration_reminders": []},
        {"resource_expiration_reminders": ["soon"]},
        {"resource_expiration_reminders": [0, -3]},
    )
    def test_offering_with_empty_or_invalid_schedule_follows_the_setting(self, options):
        self.assertEqual(self._mail_sent_days_before(60, [60, 30], options), 1)
        self.assertEqual(self._mail_sent_days_before(7, [60, 30], options), 0)

    def test_days_stored_as_strings_are_read(self):
        self.assertEqual(self._mail_sent_days_before(60, ["60", "30"]), 1)

    def test_change_applies_on_the_next_run(self):
        self.assertEqual(self._mail_sent_days_before(60, [60, 30]), 1)
        self.assertEqual(self._mail_sent_days_before(60, [7, 1]), 0)
        self.assertEqual(self._mail_sent_days_before(60, [60]), 1)

    @data((20, 1), (30, 0), (10, 0))
    @unpack
    def test_grace_period_counts_down_to_termination_with_the_setting(
        self, days, expected
    ):
        # Terminates 10 days after the own end date; the reminder days count
        # down to that date, not to the end date.
        options = {"grace_period_days": 10}
        self.assertEqual(self._mail_sent_days_before(days, [30], options), expected)

    def test_grace_disabled_project_end_keeps_7_and_1(self):
        # Found by its project's raw end date, not its own: not on the setting.
        self.fixture.resource.end_date = None
        self.fixture.resource.save()
        self.fixture.project.end_date = self.END
        self.fixture.project.grace_period_days = 5
        self.fixture.project.save()
        options = {"disable_grace_period": True}
        self.assertEqual(self._mail_sent_days_before(60, [60, 30], options), 0)
        self.assertEqual(self._mail_sent_days_before(7, [60, 30], options), 1)


@ddt
class ResourceExpirationRemindersOptionTest(test.APITestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(state=OfferingStates.DRAFT)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

    def _update(self, reminders):
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_integration"),
            {"plugin_options": {"resource_expiration_reminders": reminders}},
            format="json",
        )
        self.offering.refresh_from_db()
        return response

    def test_schedule_is_saved(self):
        response = self._update([30, 7])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_reminders"], [30, 7]
        )

    def test_schedule_can_be_cleared(self):
        self._update([30, 7])
        response = self._update([])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_reminders"], []
        )

    @data(
        [30, 0],
        [30, -2],
        ["soon"],
        [core_validators.MAX_EXPIRATION_REMINDER_DAYS + 1],
        list(range(core_validators.MAX_EXPIRATION_REMINDERS + 1, 0, -1)),
    )
    def test_invalid_schedule_is_rejected(self, reminders):
        response = self._update(reminders)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("resource_expiration_reminders", self.offering.plugin_options)

    def test_longest_allowed_schedule_is_saved(self):
        reminders = list(range(core_validators.MAX_EXPIRATION_REMINDERS, 0, -1))
        response = self._update(reminders)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_reminders"], reminders
        )

    def test_longest_allowed_day_is_saved(self):
        response = self._update([core_validators.MAX_EXPIRATION_REMINDER_DAYS])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)

    def _store(self, reminders):
        self.offering.plugin_options = {"resource_expiration_reminders": reminders}
        self.offering.save()

    @data([30, 0], ["soon"], 30)
    def test_stored_invalid_schedule_does_not_block_other_options(self, reminders):
        self._store(reminders)
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_integration"),
            {
                "plugin_options": {
                    "resource_expiration_reminders": reminders,
                    "resource_expiration_threshold": 14,
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.offering.refresh_from_db()
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_threshold"], 14
        )

    def test_stored_invalid_schedule_cannot_be_changed_to_another_invalid_one(self):
        self._store([30, 0])
        response = self._update([30, -2])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    @data([30, 0], ["soon"], 30)
    def test_stored_invalid_schedule_does_not_break_export(self, reminders):
        self._store(reminders)
        exported = catalog_serializers.ExportImportOfferingSerializer(
            self.offering
        ).data
        self.assertEqual(
            exported["plugin_options"]["resource_expiration_reminders"], reminders
        )


@ddt
class ResourceExpirationRemindersStaffOnlyTest(test.APITestCase):
    """The schedule decides how often users get mail, so only staff may change
    it. Providers would otherwise be able to mail them daily."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)
        factories.ServiceProviderFactory(customer=self.fixture.customer)
        self.offering = factories.OfferingFactory(customer=self.fixture.customer)

    def _update(self, user, plugin_options):
        self.client.force_authenticate(user)
        response = self.client.post(
            factories.OfferingFactory.get_url(self.offering, "update_integration"),
            {"plugin_options": plugin_options},
            format="json",
        )
        self.offering.refresh_from_db()
        return response

    def _store(self, reminders):
        self.offering.plugin_options = {"resource_expiration_reminders": reminders}
        self.offering.save()

    def test_staff_can_set_schedule(self):
        response = self._update(
            self.fixture.staff, {"resource_expiration_reminders": [30, 7]}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_reminders"], [30, 7]
        )

    def test_owner_cannot_set_schedule(self):
        response = self._update(
            self.fixture.owner, {"resource_expiration_reminders": [3, 2, 1]}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertNotIn("resource_expiration_reminders", self.offering.plugin_options)

    def test_owner_cannot_change_schedule(self):
        self._store([30, 7])
        response = self._update(
            self.fixture.owner, {"resource_expiration_reminders": [30, 7, 1]}
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_reminders"], [30, 7]
        )

    @data([30, 7], [30, 0])
    def test_owner_can_send_the_stored_schedule_with_other_changes(self, reminders):
        # The frontend sends the stored plugin options back with unrelated edits.
        self._store(reminders)
        response = self._update(
            self.fixture.owner,
            {
                "resource_expiration_reminders": reminders,
                "resource_expiration_threshold": 14,
            },
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(
            self.offering.plugin_options["resource_expiration_threshold"], 14
        )

    def test_owner_can_send_an_empty_schedule_when_none_is_set(self):
        response = self._update(
            self.fixture.owner, {"resource_expiration_reminders": []}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)


@override_config(ENABLE_STALE_RESOURCE_NOTIFICATIONS=True)
class NotificationAboutStaleResourceTest(test.APITestCase):
    def setUp(self):
        project_fixture = structure_fixtures.ProjectFixture()
        self.owner = project_fixture.owner
        project = project_fixture.project
        self.resource = factories.ResourceFactory(
            project=project, name="Test resource", state=ResourceStates.OK
        )
        self.resource.offering.type = "Test.Type"
        self.resource.offering.save()
        # Older than the window (this month's invoice and the two before it),
        # so it is judged by the whole of it.
        self._set_created(self.resource, timezone.now() - relativedelta(months=4))

    def _set_created(self, resource, created):
        # ``created`` is set on insert, so it is moved with an update.
        models.Resource.objects.filter(pk=resource.pk).update(created=created)

    def _expect_mail(self):
        event_type = "notification_about_stale_resources"
        structure_factories.NotificationFactory(key=f"marketplace.{event_type}")

    def test_do_not_send_notify_for_resource_created_yesterday(self):
        # A resource ordered yesterday on a zero-priced offering has no priced
        # invoice item, but it has not gone the window without a cost either.

        # Assign
        self._expect_mail()
        self._set_created(self.resource, timezone.now() - relativedelta(days=1))

        # Act
        resources_tasks.notify_about_stale_resource()

        # Assert
        self.assertEqual(len(mail.outbox), 0)

    @freeze_time("2026-11-05 15:00:00")
    def test_do_not_send_notify_for_resource_created_after_window_opened(self):
        # On 5 November the window is the September, October and November
        # invoices; a resource created on 1 September existed for part of it.

        # Assign
        self._expect_mail()
        self._set_created(
            self.resource, timezone.make_aware(datetime.datetime(2026, 9, 1, 0, 0, 1))
        )

        # Act
        resources_tasks.notify_about_stale_resource()

        # Assert
        self.assertEqual(len(mail.outbox), 0)

    @freeze_time("2026-11-05 15:00:00")
    def test_send_notify_for_resource_created_before_window_opened(self):
        # Created on 31 August, it existed for the whole window and had no cost.

        # Assign
        self._expect_mail()
        self._set_created(
            self.resource,
            timezone.make_aware(datetime.datetime(2026, 8, 31, 23, 59, 59)),
        )

        # Act
        resources_tasks.notify_about_stale_resource()

        # Assert
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(self.resource.name in mail.outbox[0].body)

    def test_send_notify_if_stale_resource_exists(self):
        event_type = "notification_about_stale_resources"
        structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
        resources_tasks.notify_about_stale_resource()
        self.assertEqual(len(mail.outbox), 1)
        subject_template_name = "{}/{}_subject.txt".format(
            "marketplace",
            "notification_about_stale_resources",
        )
        subject = core_utils.format_text(subject_template_name, {})
        self.assertEqual(mail.outbox[0].subject, subject)
        self.assertEqual(mail.outbox[0].to[0], self.owner.email)
        self.assertTrue(self.resource.name in mail.outbox[0].body)

    def test_do_not_send_notify_if_stale_resource_does_not_exists(self):
        item = invoices_factories.InvoiceItemFactory(resource=self.resource)
        item.unit_price = 10
        item.quantity = 10
        item.unit = Units.QUANTITY
        item.save()

        self.assertTrue(item.price)
        resources_tasks.notify_about_stale_resource()
        self.assertEqual(len(mail.outbox), 0)

    def test_send_notify_if_related_invoice_item_has_not_price(self):
        item = invoices_factories.InvoiceItemFactory(resource=self.resource)
        event_type = "notification_about_stale_resources"
        structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
        item.unit_price = 0
        item.save()
        self.assertFalse(item.price)
        resources_tasks.notify_about_stale_resource()
        self.assertEqual(len(mail.outbox), 1)

    def test_priced_invoice_item_of_deleted_resource_is_ignored(self):
        # Deleting a resource keeps its invoice items with ``resource`` set to
        # NULL. A priced one must not stop the reminder for everyone else.

        # Assign
        self._expect_mail()
        orphan = invoices_factories.InvoiceItemFactory(
            resource=None, unit_price=10, quantity=10, unit=Units.QUANTITY
        )
        self.assertTrue(orphan.price)

        # Act
        resources_tasks.notify_about_stale_resource()

        # Assert
        self.assertEqual(len(mail.outbox), 1)
        self.assertTrue(self.resource.name in mail.outbox[0].body)

    def test_send_notify_only_for_resources_belonging_to_billable_offerings(self):
        self.resource.offering.billable = False
        self.resource.offering.save()
        resources_tasks.notify_about_stale_resource()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(ENABLE_STALE_RESOURCE_NOTIFICATIONS=False)
    def test_do_not_send_notify_if_configuration_is_false(self):
        resources_tasks.notify_about_stale_resource()
        self.assertEqual(len(mail.outbox), 0)


class ResourceEndDateTest(test.APITestCase):
    def setUp(self):
        # We need create a system robot account because
        # account created in a migration does not exist when test is running
        self.system_robot = structure_factories.UserFactory(
            first_name="System",
            last_name="Robot",
            username="system_robot",
            description="Special user used for performing actions on behalf of Waldur.",
            is_staff=True,
            is_active=True,
        )
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.resource.end_date = datetime.datetime(day=1, month=1, year=2020).date()
        self.resource.set_state_ok()
        self.resource.save()

    def test_terminate_resource_if_its_end_date_has_been_reached(self):
        with freeze_time("2020-01-01"):
            self.assertTrue(self.resource.is_expired)
            resources_tasks.terminate_expired_resources()
            self.resource.refresh_from_db()

            self.assertTrue(
                models.Order.objects.filter(
                    resource=self.fixture.resource,
                    type=OrderTypes.TERMINATE,
                ).count()
            )
            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            # The fixture offering is BASIC_OFFERING, so consumer review is
            # skipped but provider review is not (order_should_not_be_reviewed_
            # by_provider returns False for BASIC_OFFERING) — the order lands
            # in PENDING_PROVIDER, not EXECUTING.
            self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
            # Nobody requested the end date, and the resource was ordered by a
            # person rather than on anybody's behalf, so nobody is named: the
            # order is the robot's.
            self.assertEqual(order.created_by, self.system_robot)
            self.assertFalse(order.placed_automatically)

    def test_terminate_resource_if_end_date_requested_by_is_passed(self):
        with freeze_time("2020-01-01"):
            user = structure_factories.UserFactory(is_staff=True)
            self.resource.end_date_requested_by = user
            self.resource.save()

            self.assertTrue(self.resource.is_expired)
            resources_tasks.terminate_expired_resources()
            self.resource.refresh_from_db()

            self.assertTrue(
                models.Order.objects.filter(
                    resource=self.fixture.resource,
                    type=OrderTypes.TERMINATE,
                ).count()
            )
            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
            self.assertEqual(order.created_by, user)

    def test_terminate_resource_reuses_existing_pending_order_if_end_date_has_been_reached(
        self,
    ):
        # Regression: a project admin can request termination (RESOURCE.TERMINATE)
        # but cannot approve it (no ORDER.APPROVE) — mirrors production
        # PROJECT.ADMIN permissions (docker/rootfs/etc/waldur/permissions.yaml).
        # The order they submit before the resource's end_date must not be
        # cancelled and replaced once the end date is reached — it must be
        # approved in place, preserving who originally requested it.
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_PRIVATE_ORDER)

        with freeze_time("2019-12-01"):
            order = resources_utils.terminate_resource(
                self.resource, self.fixture.admin
            )
            self.assertIsNotNone(order)

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.state, OrderStates.PENDING_CONSUMER)
        order_pk = order.pk

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order.refresh_from_db()
        self.assertEqual(order.pk, order_pk)
        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
        self.assertEqual(order.created_by, self.fixture.admin)
        self.assertEqual(order.consumer_reviewed_by, self.system_robot)

    def test_terminate_resource_if_end_date_requested_by_cannot_approve_order(self):
        # Regression: unlike test_terminate_resource_if_end_date_requested_by_is_passed
        # above, end_date_requested_by here is an ordinary project admin who lacks
        # ORDER.APPROVE. With no pre-existing pending order, the freshly created
        # order still lands in PENDING_CONSUMER, but terminate_resource notices
        # and force-approves it as the system robot in the same run — created_by
        # (the admin, for audit) is untouched, only who reviewed it changes.
        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_PRIVATE_ORDER)

        with freeze_time("2020-01-01"):
            self.resource.end_date_requested_by = self.fixture.admin
            self.resource.save()

            self.assertTrue(self.resource.is_expired)
            resources_tasks.terminate_expired_resources()
            self.resource.refresh_from_db()

            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
            self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)
            self.assertEqual(order.created_by, self.fixture.admin)
            self.assertEqual(order.consumer_reviewed_by, self.system_robot)

    def test_terminate_resource_if_end_date_reached_and_purchase_order_is_required(
        self,
    ):
        # Regression: require_purchase_order_upload used to block the forced
        # approval, so an expired resource was never terminated and kept
        # accruing cost with no way for the user to supply the attachment.
        self.resource.offering.plugin_options = {"require_purchase_order_upload": True}
        self.resource.offering.save()

        ProjectRole.ADMIN.add_permission(PermissionEnum.UPDATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        ProjectRole.ADMIN.add_permission(PermissionEnum.APPROVE_PRIVATE_ORDER)

        with freeze_time("2020-01-01"):
            self.resource.end_date_requested_by = self.fixture.admin
            self.resource.save()

            resources_tasks.terminate_expired_resources()

            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
            self.assertEqual(order.consumer_reviewed_by, self.system_robot)

    def test_each_expired_resource_is_attributed_independently(self):
        # Regression: actor for one resource must not leak into the next
        # iteration of the batch. The first resource has an explicit
        # end_date_requested_by; the second one does not. The second one
        # must be attributed to the system robot, not to the first user.
        end_date = datetime.datetime(day=1, month=1, year=2020).date()
        first_user = structure_factories.UserFactory(is_staff=True)
        self.resource.end_date_requested_by = first_user
        self.resource.save()

        second_resource = factories.ResourceFactory(
            offering=self.resource.offering,
            project=self.resource.project,
            end_date=end_date,
        )
        second_resource.set_state_ok()
        second_resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        first_order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        second_order = models.Order.objects.get(
            resource=second_resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(first_order.created_by, first_user)
        self.assertEqual(second_order.created_by, self.system_robot)

    def test_terminate_resource_when_end_date_requested_by_is_inactive(self):
        # Regression: if the user who requested the end date was later
        # deactivated, the chain must fall through past them. The requester
        # authenticates the internal termination request, and an inactive user
        # is rejected with HTTP 401 "User inactive or deleted.", so the
        # resource would never be terminated.
        with freeze_time("2020-01-01"):
            inactive_user = structure_factories.UserFactory(is_active=False)
            self.resource.end_date_requested_by = inactive_user
            self.resource.save()

            self.assertTrue(self.resource.is_expired)
            resources_tasks.terminate_expired_resources()
            self.resource.refresh_from_db()

            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            self.assertEqual(order.created_by, self.system_robot)

    def test_terminate_resource_when_end_date_requested_by_lost_access(self):
        # Regression: the requester is still active but no longer holds a role
        # that may terminate the resource (removed from the project after
        # ordering it, say). The termination request made as them is refused
        # with HTTP 403 and the resource would never be terminated, so the
        # chain must fall through past them just as for an inactive user.
        with freeze_time("2020-01-01"):
            self.resource.end_date_requested_by = structure_factories.UserFactory()
            self.resource.save()

            resources_tasks.terminate_expired_resources()

            order = models.Order.objects.get(
                resource=self.fixture.resource, type=OrderTypes.TERMINATE
            )
            self.assertEqual(order.created_by, self.system_robot)

    def test_terminate_resource_when_project_end_date_requested_by_lost_access(
        self,
    ):
        self.resource.project.end_date_requested_by = structure_factories.UserFactory()
        self.resource.project.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)

    def _grant_owners_terminate(self):
        CustomerRole.OWNER.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.addCleanup(
            CustomerRole.OWNER.delete_permission, PermissionEnum.TERMINATE_RESOURCE
        )

    def test_terminate_resource_when_end_date_requested_by_is_the_provider(self):
        # Regression: a provider owner who set or approved the end date holds
        # TERMINATE_RESOURCE through offering.customer, but the termination
        # looks the resource up among those they see as a consumer, so ordering
        # it as them is refused with HTTP 404 on every run. The robot takes over.
        self._grant_owners_terminate()
        self.resource.end_date_requested_by = self.fixture.offering_owner
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)
        self.assertFalse(order.placed_automatically)

    def test_terminate_resource_when_project_end_date_requested_by_is_the_provider(
        self,
    ):
        self._grant_owners_terminate()
        self.resource.project.end_date_requested_by = self.fixture.offering_owner
        self.resource.project.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)

    def test_provider_requester_is_skipped_for_the_project_requester(self):
        # The provider on the resource is skipped, not the rest of the chain:
        # the project's requester, who may still terminate it, places the order.
        self._grant_owners_terminate()
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.addCleanup(
            ProjectRole.ADMIN.delete_permission, PermissionEnum.TERMINATE_RESOURCE
        )
        self.resource.end_date_requested_by = self.fixture.offering_owner
        self.resource.save()
        self.resource.project.end_date_requested_by = self.fixture.admin
        self.resource.project.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.fixture.admin)
        self.assertFalse(order.placed_automatically)

    def test_provider_requester_leaves_the_order_to_the_creation_order_author(self):
        # Skipping the provider leads to the automatic termination, which names
        # the contact a call-granted resource's creation order was placed for.
        self._grant_owners_terminate()
        contact = structure_factories.UserFactory()
        self.fixture.order.created_by = contact
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])
        self.resource.end_date_requested_by = self.fixture.offering_owner
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, contact)
        self.assertTrue(order.placed_automatically)

    @override_config(ENFORCE_USER_CONSENT_FOR_OFFERINGS=True)
    def test_requester_refused_by_terms_of_service_leaves_it_to_the_robot(self):
        # A requester who may terminate the resource but is refused by the
        # order's own checks would be refused on every run: the robot orders it.
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.addCleanup(
            ProjectRole.ADMIN.delete_permission, PermissionEnum.TERMINATE_RESOURCE
        )
        offering = self.resource.offering
        offering.plugin_options = {
            **(offering.plugin_options or {}),
            "service_provider_can_create_offering_user": True,
        }
        offering.save()
        models.OfferingTermsOfService.objects.create(
            offering=offering, terms_of_service="ToS", version="1.0", is_active=True
        )
        self.resource.end_date_requested_by = self.fixture.admin
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)

    def test_requester_who_may_still_terminate_stays_the_author(self):
        ProjectRole.ADMIN.add_permission(PermissionEnum.TERMINATE_RESOURCE)
        self.resource.end_date_requested_by = self.fixture.admin
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.fixture.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.fixture.admin)

    def test_author_of_a_creation_order_they_placed_themselves_is_not_named(self):
        # Whoever ordered the resource decided nothing about who its later
        # orders are for, and may have left the project since. Naming them
        # would route the termination ticket and the order mail to them
        # instead of to whoever holds the project now.
        orderer = structure_factories.UserFactory()
        self.fixture.order.created_by = orderer
        self.fixture.order.save(update_fields=["created_by"])

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)
        self.assertFalse(order.placed_automatically)

    def test_creation_order_author_is_used_when_nobody_requested_the_end_date(self):
        # A resource granted by a call has an end date nobody requested: both
        # end_date_requested_by fields are empty, and the termination order
        # would be the robot's, whose ticket falls through to whoever holds the
        # first project role. The creation order carries the contact the call
        # named, and that is who the termination is for too.
        contact = structure_factories.UserFactory()
        self.fixture.order.created_by = contact
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, contact)
        # The contact holds no role on the project -- created_by only names who
        # the order is for -- so the work stays with the robot and the order is
        # placed, not left pending.
        self.assertTrue(order.placed_automatically)
        self.assertEqual(
            orders_utils.get_order_processing_user(order), self.system_robot
        )
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

    def test_order_for_a_named_contact_does_not_ask_the_project_to_approve(self):
        # The contact holds no role to approve with, so without the consumer
        # review recorded up front the order would land in PENDING_CONSUMER and
        # mail every approver on the project about an order the sweep
        # force-approves as the robot moments later.
        contact = structure_factories.UserFactory()
        self.fixture.order.created_by = contact
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        self.assertEqual(order.consumer_reviewed_by, self.system_robot)
        self.assertIsNotNone(order.consumer_reviewed_at)

    def test_requested_termination_is_not_placed_automatically(self):
        # An order somebody asked for stays theirs: it is placed as them and
        # announced to the offering's notification recipients like any other
        # order they place. placed_automatically is for the orders nobody
        # placed, and suppresses that announcement.
        requester = structure_factories.UserFactory(is_staff=True)
        self.resource.end_date_requested_by = requester
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, requester)
        self.assertFalse(order.placed_automatically)

    def test_only_the_creation_order_is_taken_as_the_source_of_the_author(self):
        contact = structure_factories.UserFactory()
        self.fixture.order.created_by = contact
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])
        # An update placed by somebody else in between says nothing about who
        # the resource is for.
        factories.OrderFactory(
            project=self.resource.project,
            offering=self.resource.offering,
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.DONE,
        )

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, contact)

    def test_inactive_creation_order_author_falls_back_to_the_robot(self):
        self.fixture.order.created_by = structure_factories.UserFactory(is_active=False)
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, self.system_robot)
        # Nobody is named, so the order is an ordinary one placed by the robot.
        self.assertFalse(order.placed_automatically)

    def test_end_date_requested_by_wins_over_the_creation_order_author(self):
        self.fixture.order.created_by = structure_factories.UserFactory()
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])
        requester = structure_factories.UserFactory(is_staff=True)
        self.resource.end_date_requested_by = requester
        self.resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, requester)

    def test_explicitly_passed_user_wins_over_the_creation_order_author(self):
        self.fixture.order.created_by = structure_factories.UserFactory()
        self.fixture.order.placed_automatically = True
        self.fixture.order.save(update_fields=["created_by", "placed_automatically"])
        terminating_user = structure_factories.UserFactory(is_staff=True)

        with freeze_time("2020-01-01"):
            resources_utils.schedule_resources_termination(
                [self.resource], user=terminating_user
            )

        order = models.Order.objects.get(
            resource=self.resource, type=OrderTypes.TERMINATE
        )
        self.assertEqual(order.created_by, terminating_user)

    def test_resource_without_a_creation_order_is_still_terminated(self):
        # An imported resource, or one reconciled from a backend orphan, has no
        # creation order to take a name from.
        resource = factories.ResourceFactory(
            offering=self.resource.offering,
            project=self.resource.project,
            end_date=datetime.datetime(day=1, month=1, year=2020).date(),
        )
        resource.set_state_ok()
        resource.save()

        with freeze_time("2020-01-01"):
            resources_tasks.terminate_expired_resources()

        order = models.Order.objects.get(resource=resource, type=OrderTypes.TERMINATE)
        self.assertEqual(order.created_by, self.system_robot)
        self.assertFalse(order.placed_automatically)

    def test_notification_about_resource_ending(self):
        self.fixture.manager
        self.fixture.admin
        self.fixture.member

        with freeze_time("2019-12-25"):
            event_type = "notification_about_resource_ending"
            structure_factories.NotificationFactory(key=f"marketplace.{event_type}")
            resources_tasks.notification_about_resource_ending()

            self.assertEqual(len(mail.outbox), 3)
            subject = "Resource %s will be deleted." % self.resource.name
            self.assertEqual(mail.outbox[0].subject, subject)
            self.assertTrue(self.resource.uuid.hex in mail.outbox[0].body)


@ddt
class UnprovisionedResourceEndDateTest(test.APITestCase):
    """A creation still pending when its end date passes is cancelled.

    The sweeps terminate OK and ERRED resources only, so a CREATING resource
    whose creation was still awaiting approval used to stay pending past its
    end date, keeping the expired project alive for a provider to approve.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.assertEqual(self.resource.state, ResourceStates.CREATING)
        self.project = self.fixture.project
        self.project.end_date = datetime.date(2020, 1, 1)
        self.project.save()

    def create_order(self, state, order_type=OrderTypes.CREATE):
        return factories.OrderFactory(
            resource=self.resource,
            project=self.project,
            offering=self.fixture.offering,
            plan=self.fixture.plan,
            type=order_type,
            state=state,
        )

    @data(
        OrderStates.PENDING_CONSUMER,
        OrderStates.PENDING_PROVIDER,
        OrderStates.PENDING_PROJECT,
        OrderStates.PENDING_START_DATE,
    )
    @freeze_time("2020-01-02")
    def test_pending_creation_is_cancelled_when_project_end_date_has_passed(
        self, state
    ):
        order = self.create_order(state)

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)
        self.assertIn("before the resource was provisioned", order.termination_comment)
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)
        # Nothing exists at the provider, so no terminate order is placed.
        self.assertFalse(
            models.Order.objects.filter(
                resource=self.resource, type=OrderTypes.TERMINATE
            ).exists()
        )

    @freeze_time("2020-01-02")
    def test_pending_restore_is_not_cancelled(self):
        # A restore keeps the end date the resource was terminated for;
        # cancelling it would leave no way to bring the resource back.
        order = self.create_order(
            OrderStates.PENDING_PROVIDER, order_type=OrderTypes.RESTORE
        )

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

    @freeze_time("2020-01-02")
    def test_executing_creation_is_left_to_the_provider(self):
        order = self.create_order(OrderStates.EXECUTING)

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(order.state, OrderStates.EXECUTING)
        self.assertEqual(self.resource.state, ResourceStates.CREATING)

    @freeze_time("2020-01-02")
    def test_pending_creation_is_kept_during_grace_period(self):
        self.fixture.offering.plugin_options = {"grace_period_days": 5}
        self.fixture.offering.save()
        order = self.create_order(OrderStates.PENDING_PROVIDER)

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

        with freeze_time("2020-01-06"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)

    def test_expired_project_is_deleted_once_its_pending_creation_is_cancelled(
        self,
    ):
        self.create_order(OrderStates.PENDING_PROVIDER)

        with freeze_time("2020-01-02"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        with freeze_time("2020-01-03"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        self.project.refresh_from_db()
        self.assertTrue(self.project.is_removed)

    @freeze_time("2020-01-02")
    def test_pending_creation_is_cancelled_when_resource_end_date_has_passed(self):
        self.project.end_date = None
        self.project.save()
        self.resource.end_date = datetime.date(2020, 1, 1)
        self.resource.save()
        order = self.create_order(OrderStates.PENDING_PROVIDER)

        resources_tasks.terminate_expired_resources()

        order.refresh_from_db()
        self.resource.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)
        self.assertIn("before it was provisioned", order.termination_comment)
        self.assertEqual(self.resource.state, ResourceStates.TERMINATED)

    @freeze_time("2019-12-31")
    def test_pending_creation_is_kept_before_end_date(self):
        order = self.create_order(OrderStates.PENDING_PROVIDER)

        resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        resources_tasks.terminate_expired_resources()

        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.PENDING_PROVIDER)

    def test_pending_child_offering_creation_is_cancelled(self):
        # Termination skips child offerings, which go with their parent, but a
        # pending creation does not, and provider approval refuses it: left
        # alone it would hold the expired project open for good.
        child_offering = factories.OfferingFactory(
            customer=self.fixture.customer, parent=self.fixture.offering
        )
        self.resource.offering = child_offering
        self.resource.save()
        order = self.create_order(OrderStates.PENDING_PROVIDER)

        with freeze_time("2020-01-02"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        order.refresh_from_db()
        self.assertEqual(order.state, OrderStates.CANCELED)

        with freeze_time("2020-01-03"):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
        self.project.refresh_from_db()
        self.assertTrue(self.project.is_removed)

    @freeze_time("2020-01-02")
    def test_failure_to_cancel_one_order_does_not_stop_the_sweep(self):
        other_project = structure_factories.ProjectFactory(
            customer=self.fixture.customer, end_date=datetime.date(2020, 1, 1)
        )
        other_resource = factories.ResourceFactory(
            project=other_project,
            offering=self.fixture.offering,
            plan=self.fixture.plan,
            state=ResourceStates.CREATING,
        )
        orders = [
            self.create_order(OrderStates.PENDING_PROVIDER),
            factories.OrderFactory(
                resource=other_resource,
                project=other_project,
                offering=self.fixture.offering,
                plan=self.fixture.plan,
                type=OrderTypes.CREATE,
                state=OrderStates.PENDING_PROVIDER,
            ),
        ]
        real_lock = order_checks.lock_resource_then_order
        calls = []

        def lock_failing_first(order, *args, **kwargs):
            calls.append(order.pk)
            if len(calls) == 1:
                raise IncorrectStateException("The order has changed.")
            return real_lock(order, *args, **kwargs)

        with mock.patch.object(
            order_checks, "lock_resource_then_order", side_effect=lock_failing_first
        ):
            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()

        states = []
        for order in orders:
            order.refresh_from_db()
            states.append(order.state)
        self.assertCountEqual(
            states, [OrderStates.PENDING_PROVIDER, OrderStates.CANCELED]
        )

    def test_creation_past_end_date_is_not_released_by_start_date(self):
        # The start date came after the end date: the order must not be
        # released for provisioning, and the end-date sweep cancels it.
        order = self.create_order(OrderStates.PENDING_START_DATE)
        order.start_date = datetime.date(2020, 1, 2)
        order.save()

        with freeze_time("2020-01-02"):
            orders_tasks.process_pending_start_date_orders()
            order.refresh_from_db()
            self.assertEqual(order.state, OrderStates.PENDING_START_DATE)

            resources_tasks.terminate_resources_if_project_end_date_has_been_reached()
            order.refresh_from_db()
            self.assertEqual(order.state, OrderStates.CANCELED)


class MarkResourcesAsErredAfterTimeoutTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.fixture = OpenStackFixture()
        self.offering = factories.OfferingFactory(
            scope=self.fixture.tenant, type=OPENSTACK_INSTANCE_OFFERING
        )
        self.order = factories.OrderFactory(
            offering=self.offering,
            state=OrderStates.EXECUTING,
        )
        self.resource = factories.ResourceFactory(
            offering=self.offering,
            scope=self.fixture.instance,
            state=ResourceStates.CREATING,
        )
        self.order.resource = self.resource
        self.order.save()

    def test_stale_orders_are_marked_as_failed(self):
        # Arrange
        now = timezone.now()
        with freeze_time(now - datetime.timedelta(hours=3)):
            self.order.modified = timezone.now()
            self.order.save()

        # Act
        resources_tasks.mark_resources_as_erred_after_timeout()

        # Assert
        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.fixture.instance.refresh_from_db()

        self.assertEqual(self.order.state, OrderStates.ERRED)
        self.assertEqual(self.order.error_message, "Execution has timed out.")
        self.assertIsNotNone(self.order.error_updated_at)
        self.assertEqual(self.resource.state, ResourceStates.ERRED)
        self.assertEqual(self.resource.backend_metadata["state"], "ERRED")
        self.assertEqual(self.fixture.instance.state, CoreStates.ERRED)

    def test_recent_orders_are_not_marked_as_failed(self):
        # Arrange
        now = timezone.now()
        with freeze_time(now - datetime.timedelta(hours=1)):
            self.order.modified = timezone.now()
            self.order.save()

        # Act
        resources_tasks.mark_resources_as_erred_after_timeout()

        # Assert
        self.order.refresh_from_db()
        self.resource.refresh_from_db()
        self.fixture.instance.refresh_from_db()

        self.assertEqual(self.order.state, OrderStates.EXECUTING)
        self.assertNotEqual(self.resource.state, ResourceStates.ERRED)
        self.assertNotEqual(self.fixture.instance.state, CoreStates.ERRED)


class RemoveDeletedRobotAccountsTest(test.APITestCase):
    """
    Test daily task that removes deleted robot accounts from the database.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource
        self.robot_account = models.RobotAccount.objects.create(
            username="test-robot",
            state=RobotAccountStates.OK,
            resource=self.resource,
        )

    def test_remove_deleted_robot_accounts(self):
        """
        Test that robot accounts with state DELETED are removed from the database.
        """
        # Set robot account to DELETED state
        self.robot_account.state = RobotAccountStates.DELETED
        self.robot_account.save()

        # Call task to remove deleted robot accounts
        accounts_tasks.remove_deleted_robot_accounts()

        # Assert that robot account is removed from the database
        with self.assertRaises(models.RobotAccount.DoesNotExist):
            self.robot_account.refresh_from_db()

        self.assertIsNone(
            models.RobotAccount.objects.filter(
                uuid=self.robot_account.uuid.hex
            ).first(),
            f"Robot account {self.robot_account.uuid.hex} should not exist",
        )

    def test_do_not_remove_active_robot_accounts(self):
        """
        Test that robot accounts with other states, for example REQUESTED, are not removed from the database.
        """
        # Set robot account to OK state
        self.robot_account.state = RobotAccountStates.REQUESTED
        self.robot_account.save()

        # Call task to remove deleted robot accounts
        accounts_tasks.remove_deleted_robot_accounts()

        # Assert that robot account is not removed from the database
        self.robot_account.refresh_from_db()
        self.assertEqual(
            self.robot_account.state,
            RobotAccountStates.REQUESTED,
            f"Robot account {self.robot_account.uuid.hex} should not be removed from the database",
        )


class UpdateResourceScopeAvailabilityTest(test.APITestCase):
    def setUp(self):
        self.fixture = OpenStackFixture()
        self.instance = self.fixture.instance
        self.offering = factories.OfferingFactory(
            type=OPENSTACK_INSTANCE_OFFERING, state=OfferingStates.ACTIVE
        )
        self.resource = factories.ResourceFactory(
            scope=self.instance, offering=self.offering
        )

    def test_update_scope_availability_when_offering_becomes_unavailable(self):
        self.instance.can_be_managed = True
        self.instance.save()
        resources_tasks.update_resource_scope_availability(
            self.offering.uuid.hex, can_be_managed=False
        )
        self.instance.refresh_from_db()
        self.assertFalse(self.instance.can_be_managed)

    def test_update_scope_availability_when_offering_becomes_available(self):
        self.instance.can_be_managed = False
        self.instance.save()
        resources_tasks.update_resource_scope_availability(
            self.offering.uuid.hex, can_be_managed=True
        )
        self.instance.refresh_from_db()
        self.assertTrue(self.instance.can_be_managed)


class ResetStuckUpdatingResourcesTest(test.APITestCase):
    """
    Test task that resets marketplace resources stuck in UPDATING state.

    This task handles the case where a resource remains in UPDATING state even
    though its related UPDATE order has been successfully completed.
    """

    def setUp(self):
        self.fixture = fixtures.MarketplaceFixture()
        self.resource = self.fixture.resource

    def test_reset_stuck_resource_with_completed_update_order(self):
        """
        Test that a resource stuck in UPDATING state is reset to OK
        when its UPDATE order is completed (DONE).
        """
        # Set resource to UPDATING state
        self.resource.set_state_updating()
        self.resource.save()

        # Create a completed UPDATE order for the resource
        factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.DONE,
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is now OK
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)

    def test_do_not_reset_resource_with_executing_update_order(self):
        """
        Test that a resource in UPDATING state is NOT reset if its
        UPDATE order is still executing.
        """
        # Set resource to UPDATING state
        self.resource.set_state_updating()
        self.resource.save()

        # Create an executing UPDATE order for the resource
        factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is still UPDATING
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.UPDATING)

    def test_do_not_reset_resource_with_erred_update_order(self):
        """
        Test that a resource in UPDATING state is NOT reset if its
        UPDATE order has failed (ERRED).
        """
        # Set resource to UPDATING state
        self.resource.set_state_updating()
        self.resource.save()

        # Create a failed UPDATE order for the resource
        factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.ERRED,
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is still UPDATING
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.UPDATING)

    def test_do_not_reset_ok_resource(self):
        """
        Test that a resource already in OK state is not affected by the task.
        """
        # Set resource to OK state
        self.resource.set_state_ok()
        self.resource.save()

        # Create a completed UPDATE order for the resource
        factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.DONE,
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is still OK
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)

    def test_reset_only_latest_order_matters(self):
        """
        Test that only the latest UPDATE order state is considered.
        If the latest order is completed but there's an older executing order,
        the resource should still be reset.
        """
        # Set resource to UPDATING state
        self.resource.set_state_updating()
        self.resource.save()

        # Create an older executing UPDATE order
        older_order = factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.EXECUTING,
        )

        # Create a newer completed UPDATE order
        newer_order = factories.OrderFactory(
            resource=self.resource,
            type=OrderTypes.UPDATE,
            state=OrderStates.DONE,
        )

        # Ensure newer order is actually newer
        older_order.created = timezone.now() - datetime.timedelta(hours=1)
        older_order.save()
        newer_order.created = timezone.now()
        newer_order.save()

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is now OK (based on latest order)
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)

    def test_reset_stuck_resource_without_order_after_timeout(self):
        """
        Test that a resource stuck in UPDATING without any orders is reset
        after the timeout period (1 hour).
        """
        # Set resource to UPDATING state without any order (simulating backend sync operation)
        # Use update() to bypass auto_now on the modified field
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.UPDATING,
            modified=timezone.now() - datetime.timedelta(hours=2),
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is now OK
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.OK)

    def test_do_not_reset_recently_stuck_resource_without_order(self):
        """
        Test that a resource stuck in UPDATING without any orders is NOT reset
        if it hasn't been stuck long enough (less than 1 hour).
        """
        # Set resource to UPDATING state without any order
        # Use update() to bypass auto_now on the modified field
        models.Resource.objects.filter(pk=self.resource.pk).update(
            state=ResourceStates.UPDATING,
            modified=timezone.now() - datetime.timedelta(minutes=30),
        )

        # Run the recovery task
        resources_tasks.reset_stuck_updating_resources()

        # Verify the resource state is still UPDATING
        self.resource.refresh_from_db()
        self.assertEqual(self.resource.state, ResourceStates.UPDATING)


class MarketplaceAwareServiceListPullTaskTest(test.APITestCase):
    """The marketplace-aware ServiceListPullTask must skip ServiceSettings
    that no live offering references — otherwise stale settings (e.g. an
    old DigitalOcean credential left after the offering was deleted) keep
    generating periodic remote-API errors."""

    def setUp(self):
        registered_type = next(iter(SupportedServices.get_choices()))[0]
        common = dict(state=CoreStates.OK, is_active=True, type=registered_type)
        self.referenced = structure_factories.ServiceSettingsFactory(**common)
        self.orphan = structure_factories.ServiceSettingsFactory(**common)
        self.archived_only = structure_factories.ServiceSettingsFactory(**common)
        factories.OfferingFactory(scope=self.referenced, state=OfferingStates.ACTIVE)
        factories.OfferingFactory(
            scope=self.archived_only, state=OfferingStates.ARCHIVED
        )

    def test_only_settings_with_live_offering_are_pulled(self):
        result = list(tasks.ServiceResourcesListPullTask().get_pulled_objects())
        self.assertIn(self.referenced, result)
        self.assertNotIn(self.orphan, result)
        self.assertNotIn(self.archived_only, result)

    def test_paused_offering_keeps_settings_in_queryset(self):
        factories.OfferingFactory(scope=self.orphan, state=OfferingStates.PAUSED)
        result = list(tasks.ServicePropertiesListPullTask().get_pulled_objects())
        self.assertIn(self.orphan, result)


@override_settings(TELEMETRY_ENABLED=True)
@override_config(
    TELEMETRY_URL="https://telemetry.example.com/",
    TELEMETRY_VERSION=1,
    TELEMETRY_DEPLOYMENT_ID="",
)
@patch("waldur_mastermind.marketplace.tasks.requests.post")
class SendMetricsTest(test.APITestCase):
    def setUp(self):
        core_models.Feature.objects.filter(key__endswith=".send_metrics").delete()

    def _set_feature(self, key, value):
        core_models.Feature.objects.update_or_create(key=key, defaults={"value": value})

    def test_metrics_are_sent_when_feature_is_enabled(self, post):
        post.return_value.status_code = 200
        self._set_feature("deployment.send_metrics", True)

        tasks.send_metrics()

        post.assert_called_once()
        self.assertEqual(
            post.call_args.args[0], "https://telemetry.example.com/v1/metrics/"
        )

    def test_deployment_id_is_random_and_stable(self, post):
        post.return_value.status_code = 200
        self._set_feature("deployment.send_metrics", True)

        tasks.send_metrics()
        tasks.send_metrics()

        first, second = (c.kwargs["json"]["deployment_id"] for c in post.call_args_list)
        self.assertEqual(first, second)
        self.assertEqual(first, config.TELEMETRY_DEPLOYMENT_ID)
        self.assertEqual(len(first), 32)

    def test_metrics_are_not_sent_when_feature_is_disabled(self, post):
        self._set_feature("deployment.send_metrics", False)

        tasks.send_metrics()

        post.assert_not_called()

    def test_metrics_are_sent_by_default(self, post):
        post.return_value.status_code = 200

        tasks.send_metrics()

        post.assert_called_once()

    def test_legacy_feature_key_is_ignored(self, post):
        post.return_value.status_code = 200
        self._set_feature("telemetry.send_metrics", False)

        tasks.send_metrics()

        post.assert_called_once()

    @override_config(TELEMETRY_URL="")
    def test_metrics_are_not_sent_without_telemetry_url(self, post):
        self._set_feature("deployment.send_metrics", True)

        tasks.send_metrics()

        post.assert_not_called()

    @override_settings(TELEMETRY_ENABLED=False)
    def test_deploy_time_kill_switch_overrides_feature(self, post):
        self._set_feature("deployment.send_metrics", True)

        tasks.send_metrics()

        post.assert_not_called()
