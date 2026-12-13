from decimal import Decimal
from unittest import mock

from django.core import mail
from rest_framework import status, test

from waldur_core.core.utils import get_system_robot
from waldur_core.logging.models import NotificationDelivery
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole, ProjectRole
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.enums import BillingTypes, OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.tests import factories
from waldur_mastermind.marketplace.tests import fixtures as marketplace_fixtures


class NewOrderNotificationTest(test.APITestCase):
    """Recipients configured on the offering are notified about a new order."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.order = self.fixture.order
        self.notification = structure_factories.NotificationFactory(
            key="marketplace.notify_about_new_order"
        )

    def set_options(self, **options):
        self.offering.secret_options.update(options)
        self.offering.save(update_fields=["secret_options"])

    def test_explicit_addresses_are_notified(self):
        self.set_options(
            order_notification_emails=["ops@example.com", "billing@example.com"]
        )

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 2)
        self.assertEqual(
            sorted(message.to[0] for message in mail.outbox),
            ["billing@example.com", "ops@example.com"],
        )

    def test_organization_role_is_resolved_on_provider_customer(self):
        owner = self.fixture.offering_owner
        self.set_options(order_notification_roles=[RoleEnum.CUSTOMER_OWNER])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [owner.email])

    def test_offering_role_is_resolved_on_offering(self):
        manager = self.fixture.offering_manager
        self.set_options(order_notification_roles=[RoleEnum.OFFERING_MANAGER])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [manager.email])

    def test_user_with_disabled_notifications_is_skipped(self):
        owner = self.fixture.offering_owner
        owner.notifications_enabled = False
        owner.save(update_fields=["notifications_enabled"])
        self.set_options(
            order_notification_emails=["ops@example.com"],
            order_notification_roles=[RoleEnum.CUSTOMER_OWNER],
        )

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])

    def test_option_holding_a_bare_string_is_ignored(self):
        """secret_options is hand-editable as raw JSON in the Django admin, where
        a string would otherwise fan out into one recipient per character."""
        self.set_options(order_notification_emails="ops@example.com")

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 0)

    def test_non_string_members_of_an_option_are_ignored(self):
        self.set_options(order_notification_emails=["ops@example.com", None, 42])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["ops@example.com"])

    def test_order_type_is_named_in_the_subject(self):
        self.order.type = OrderTypes.TERMINATE
        self.order.save(update_fields=["type"])
        self.set_options(order_notification_emails=["ops@example.com"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("new terminate order", mail.outbox[0].subject)

    def test_order_without_creator_is_rendered_without_a_blank_name(self):
        self.order.created_by = None
        self.order.save(update_fields=["created_by"])
        self.set_options(order_notification_emails=["ops@example.com"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("placed by a user", mail.outbox[0].subject)

    def test_no_mail_is_sent_when_no_recipient_is_configured(self):
        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 0)

    def test_no_mail_is_sent_when_notification_is_disabled(self):
        self.notification.enabled = False
        self.notification.save(update_fields=["enabled"])
        self.set_options(order_notification_emails=["ops@example.com"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 0)

    def test_no_mail_is_sent_when_notification_key_is_absent(self):
        self.notification.delete()
        self.set_options(order_notification_emails=["ops@example.com"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 0)


class NewOrderNotificationContentTest(test.APITestCase):
    """The mail spells out what was ordered, so the recipient needs no UI to read it."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        self.offering.options = factories.OFFERING_OPTIONS
        self.offering.secret_options["order_notification_emails"] = ["ops@example.com"]
        self.offering.save(update_fields=["options", "secret_options"])
        self.order = self.fixture.order
        structure_factories.NotificationFactory(
            key="marketplace.notify_about_new_order"
        )

    def send(self, attributes=None, limits=None):
        self.order.attributes = attributes or {}
        self.order.limits = limits or {}
        self.order.save(update_fields=["attributes", "limits"])
        orders_tasks.notify_about_new_order(self.order.uuid.hex)
        self.assertEqual(len(mail.outbox), 1)
        return mail.outbox[0]

    def add_limit_component(self, **kwargs):
        return factories.OfferingComponentFactory(
            offering=self.offering,
            billing_type=BillingTypes.LIMIT,
            **kwargs,
        )

    def test_attributes_are_listed_under_their_form_labels(self):
        message = self.send(attributes={"storage": 100, "ram": 8})

        self.assertIn("Requested configuration:", message.body)
        self.assertIn("* Max storage, GB: 100", message.body)
        self.assertIn("* Max RAM, GB: 8", message.body)

    def test_attribute_without_a_declared_option_falls_back_to_its_key(self):
        message = self.send(attributes={"undeclared": "value"})

        self.assertIn("* undeclared: value", message.body)

    def test_secret_attributes_are_left_out(self):
        with mock.patch(
            "waldur_mastermind.marketplace.plugins.manager.get_secret_attributes",
            return_value=["password"],
        ):
            message = self.send(attributes={"storage": 100, "password": "hunter2"})

        self.assertIn("* Max storage, GB: 100", message.body)
        self.assertNotIn("hunter2", message.body)

    def test_limits_are_listed_with_the_component_name_and_unit(self):
        self.add_limit_component(type="cores", name="Cores", measured_unit="hours")
        message = self.send(limits={"cores": 10})

        self.assertIn("Requested limits:", message.body)
        self.assertIn("* Cores: 10 hours", message.body)

    def test_limit_of_an_unknown_component_falls_back_to_its_key(self):
        message = self.send(limits={"gpu": 4})

        self.assertIn("* gpu: 4", message.body)

    def test_order_without_attributes_and_limits_has_no_section_headers(self):
        message = self.send()

        self.assertNotIn("Requested configuration:", message.body)
        self.assertNotIn("Requested limits:", message.body)

    def test_html_alternative_lists_the_same_values(self):
        self.add_limit_component(type="cores", name="Cores", measured_unit="hours")
        message = self.send(attributes={"storage": 100}, limits={"cores": 10})
        html_message = message.alternatives[0][0]

        self.assertIn("<li>Max storage, GB: 100</li>", html_message)
        self.assertIn("<li>Cores: 10 hours</li>", html_message)

    def test_html_alternative_escapes_attribute_values(self):
        message = self.send(attributes={"undeclared": "<script>alert(1)</script>"})
        html_message = message.alternatives[0][0]

        self.assertNotIn("<script>", html_message)
        self.assertIn("&lt;script&gt;", html_message)


@mock.patch("waldur_mastermind.marketplace.orders.tasks.notify_about_new_order.delay")
class NewOrderNotificationTriggerTest(test.APITestCase):
    """The notification is scheduled once the consumer side has cleared the
    order: on creation if it needs no consumer review, on consumer approval
    otherwise."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.offering = self.fixture.offering
        CustomerRole.OWNER.add_permission(PermissionEnum.APPROVE_ORDER)
        CustomerRole.OWNER.add_permission(PermissionEnum.REJECT_ORDER)

    def set_options(self, **options):
        self.offering.secret_options.update(options)
        self.offering.save(update_fields=["secret_options"])

    def create_order(self, state, **kwargs):
        kwargs.setdefault("created_by", self.fixture.manager)
        with self.captureOnCommitCallbacks(execute=True):
            return factories.OrderFactory(
                project=self.fixture.project,
                offering=self.offering,
                plan=self.fixture.plan,
                state=state,
                **kwargs,
            )

    def review_by_consumer(self, order, action):
        self.client.force_authenticate(self.fixture.owner)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(factories.OrderFactory.get_url(order, action))
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        order.refresh_from_db()

    def test_auto_approved_order_is_notified(self, mock_delay):
        """An order which never enters an approval state produces no approval
        mail, but must still notify."""
        self.set_options(order_notification_emails=["ops@example.com"])

        order = self.create_order(OrderStates.EXECUTING)

        mock_delay.assert_called_once_with(order.uuid)

    def test_pending_provider_order_is_notified_on_creation(self, mock_delay):
        self.set_options(order_notification_roles=[RoleEnum.CUSTOMER_OWNER])

        order = self.create_order(OrderStates.PENDING_PROVIDER)

        mock_delay.assert_called_once_with(order.uuid)

    def test_order_cleared_by_consumer_on_creation_is_notified_once(self, mock_delay):
        """Staff orders skip consumer review: the order is created in
        pending-consumer and moved on by the creation handler."""
        self.set_options(order_notification_emails=["ops@example.com"])

        order = self.create_order(
            OrderStates.PENDING_CONSUMER, created_by=self.fixture.staff
        )

        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        mock_delay.assert_called_once_with(order.uuid)

    def test_order_awaiting_consumer_approval_is_not_notified(self, mock_delay):
        """The recipients act on the order, so they must not hear about one the
        consumer side may still reject."""
        self.set_options(order_notification_emails=["ops@example.com"])

        order = self.create_order(OrderStates.PENDING_CONSUMER)

        self.assertEqual(order.state, OrderStates.PENDING_CONSUMER)
        mock_delay.assert_not_called()

    def test_order_is_notified_once_approved_by_consumer(self, mock_delay):
        self.set_options(order_notification_emails=["ops@example.com"])
        order = self.create_order(OrderStates.PENDING_CONSUMER)

        self.review_by_consumer(order, "approve_by_consumer")

        self.assertNotEqual(order.state, OrderStates.PENDING_CONSUMER)
        mock_delay.assert_called_once_with(order.uuid)

    def test_order_rejected_by_consumer_is_not_notified(self, mock_delay):
        self.set_options(order_notification_emails=["ops@example.com"])
        order = self.create_order(OrderStates.PENDING_CONSUMER)

        self.review_by_consumer(order, "reject_by_consumer")

        self.assertEqual(order.state, OrderStates.REJECTED)
        mock_delay.assert_not_called()

    def test_order_approved_by_project_rule_is_notified(self, mock_delay):
        self.set_options(order_notification_emails=["ops@example.com"])
        order = self.create_order(OrderStates.PENDING_CONSUMER)
        mock_delay.assert_not_called()
        models.ProjectOrderAutoApproval.objects.create(
            project=self.fixture.project,
            monthly_cost_limit=Decimal("1000000"),
            enabled=True,
            created_by=self.fixture.owner,
        )

        with self.captureOnCommitCallbacks(execute=True):
            approved = orders_services.try_apply_auto_approval(order.pk)

        self.assertTrue(approved)
        mock_delay.assert_called_once_with(order.uuid)

    def test_approval_is_not_notified_when_no_option_is_set(self, mock_delay):
        order = self.create_order(OrderStates.PENDING_CONSUMER)

        self.review_by_consumer(order, "approve_by_consumer")

        mock_delay.assert_not_called()

    def test_task_is_not_scheduled_when_no_option_is_set(self, mock_delay):
        self.create_order(OrderStates.EXECUTING)

        mock_delay.assert_not_called()

    def test_task_is_not_scheduled_for_an_order_created_in_a_terminal_state(
        self, mock_delay
    ):
        """Reconciliation sweeps and import commands write orders directly in a
        terminal state as audit records. Nobody placed those."""
        self.set_options(order_notification_emails=["ops@example.com"])

        self.create_order(OrderStates.DONE)

        mock_delay.assert_not_called()

    def test_task_is_not_scheduled_for_a_robot_order(self, mock_delay):
        """The cost-policy sweep terminates over-budget resources one order per
        resource, in a non-terminal state, on behalf of the system robot."""
        self.set_options(order_notification_emails=["ops@example.com"])

        self.create_order(OrderStates.EXECUTING, created_by=get_system_robot())

        mock_delay.assert_not_called()

    def test_task_is_not_scheduled_for_an_order_without_a_creator(self, mock_delay):
        self.set_options(order_notification_emails=["ops@example.com"])

        self.create_order(OrderStates.EXECUTING, created_by=None)

        mock_delay.assert_not_called()

    def test_task_is_not_scheduled_on_order_update(self, mock_delay):
        self.set_options(order_notification_emails=["ops@example.com"])
        order = self.create_order(OrderStates.EXECUTING)
        mock_delay.reset_mock()

        with self.captureOnCommitCallbacks(execute=True):
            order.state = OrderStates.DONE
            order.save(update_fields=["state"])

        mock_delay.assert_not_called()


class OrderNotificationOptionsUpdateTest(test.APITestCase):
    """The options are editable by anyone who can already edit the offering."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        CustomerRole.OWNER.add_permission(PermissionEnum.UPDATE_OFFERING_INTEGRATION)

    def test_offering_owner_can_set_both_options(self):
        self.client.force_authenticate(self.fixture.offering_owner)
        url = factories.OfferingFactory.get_url(
            self.fixture.offering, "update_integration"
        )

        response = self.client.post(
            url,
            {
                "secret_options": {
                    "order_notification_emails": ["ops@example.com"],
                    "order_notification_roles": [RoleEnum.CUSTOMER_OWNER],
                }
            },
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.fixture.offering.refresh_from_db()
        self.assertEqual(
            self.fixture.offering.secret_options["order_notification_emails"],
            ["ops@example.com"],
        )
        self.assertEqual(
            self.fixture.offering.secret_options["order_notification_roles"],
            [RoleEnum.CUSTOMER_OWNER],
        )

    def test_options_are_not_exposed_to_marketplace_consumers(self):
        """The addresses are provider-internal contact details, and the public
        offering endpoint is readable by every authenticated user."""
        offering = self.fixture.offering
        offering.state = offering.States.ACTIVE
        offering.shared = True
        offering.secret_options["order_notification_emails"] = ["ops@example.com"]
        offering.save()
        self.client.force_authenticate(structure_factories.UserFactory())

        response = self.client.get(
            factories.OfferingFactory.get_public_url(offering),
            {"field": ["secret_options", "plugin_options"]},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn("secret_options", response.data)
        self.assertNotIn(
            "order_notification_emails", response.data.get("plugin_options", {})
        )


class OrderNotificationOptionsValidationTest(test.APITestCase):
    def test_valid_organization_role_is_accepted(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_roles": [CustomerRole.OWNER.name]}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_valid_offering_role_is_accepted(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_roles": [OfferingRole.MANAGER.name]}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_project_role_is_rejected(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_roles": [ProjectRole.MANAGER.name]}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("order_notification_roles", serializer.errors)

    def test_unknown_role_is_rejected(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_roles": ["NONEXISTENT.ROLE"]}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("order_notification_roles", serializer.errors)

    def test_more_than_ten_roles_are_rejected(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={
                "order_notification_roles": [
                    CustomerRole.OWNER.name
                    for _ in range(catalog_serializers.MAX_ORDER_NOTIFICATION_ROLES + 1)
                ]
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("order_notification_roles", serializer.errors)

    def test_valid_addresses_are_accepted(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_emails": ["ops@example.com"]}
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_malformed_address_is_rejected(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={"order_notification_emails": ["not-an-address"]}
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("order_notification_emails", serializer.errors)

    def test_more_than_ten_addresses_are_rejected(self):
        serializer = catalog_serializers.MergedSecretOptionsSerializer(
            data={
                "order_notification_emails": [
                    f"ops{index}@example.com"
                    for index in range(
                        catalog_serializers.MAX_ORDER_NOTIFICATION_EMAILS + 1
                    )
                ]
            }
        )
        self.assertFalse(serializer.is_valid())
        self.assertIn("order_notification_emails", serializer.errors)


class OrderNotificationRecordTest(test.APITestCase):
    """Order mails are recorded per user, about the order
    (waldur/waldur-mastermind#1645)."""

    def setUp(self):
        self.fixture = marketplace_fixtures.MarketplaceFixture()
        self.order = self.fixture.order

    def test_the_rejected_order_mail_records_its_author_and_the_order(self):
        structure_factories.NotificationFactory(
            key="marketplace.notification_to_user_that_order_been_rejected"
        )

        orders_tasks.notify_user_that_order_been_rejected(self.order.uuid.hex)

        row = NotificationDelivery.objects.get()
        self.assertEqual(row.user, self.order.created_by)
        self.assertEqual(row.scope, self.order)
        self.assertEqual(row.status, NotificationDelivery.Status.SENT)

    def test_configured_addresses_stay_addresses_and_role_holders_are_users(self):
        structure_factories.NotificationFactory(
            key="marketplace.notify_about_new_order"
        )
        owner = self.fixture.offering_owner
        self.fixture.offering.secret_options.update(
            order_notification_emails=["ops@example.com", owner.email],
            order_notification_roles=[RoleEnum.CUSTOMER_OWNER],
        )
        self.fixture.offering.save(update_fields=["secret_options"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(
            sorted(message.to[0] for message in mail.outbox),
            sorted(["ops@example.com", owner.email]),
        )
        self.assertEqual(
            {(row.user, row.email) for row in NotificationDelivery.objects.all()},
            {(owner, owner.email), (None, "ops@example.com")},
        )

    def test_accounts_sharing_an_address_get_the_new_order_mail_once(self):
        structure_factories.NotificationFactory(
            key="marketplace.notify_about_new_order"
        )
        owner = self.fixture.offering_owner
        twin = structure_factories.UserFactory(email=owner.email.upper())
        self.fixture.offering.customer.add_user(twin, CustomerRole.OWNER)
        self.fixture.offering.secret_options.update(
            order_notification_roles=[RoleEnum.CUSTOMER_OWNER],
        )
        self.fixture.offering.save(update_fields=["secret_options"])

        orders_tasks.notify_about_new_order(self.order.uuid.hex)

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(NotificationDelivery.objects.count(), 1)
