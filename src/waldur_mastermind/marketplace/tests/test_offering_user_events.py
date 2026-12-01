"""Tests for User attribute update events published via STOMP."""

import datetime
import json
from unittest import mock

from django.db import transaction
from django.test import TestCase

from waldur_core.logging import enums as logging_enums
from waldur_core.logging import models as logging_models
from waldur_core.logging.tests import factories as logging_factories
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.site_agent.handlers import (
    _build_filtered_user_attributes,
    _serialize_user_field,
)
from waldur_mastermind.marketplace.site_agent.utils import prepare_messages
from waldur_mastermind.marketplace.tests.factories import (
    OfferingFactory,
    OfferingUserFactory,
)


class TestSerializeUserField(TestCase):
    def test_handles_none(self):
        self.assertIsNone(_serialize_user_field(None))

    def test_handles_date(self):
        d = datetime.date(1990, 5, 15)
        self.assertEqual(_serialize_user_field(d), "1990-05-15")

    def test_handles_datetime(self):
        dt = datetime.datetime(2024, 1, 1, 12, 0, 0, tzinfo=datetime.UTC)
        self.assertEqual(_serialize_user_field(dt), "2024-01-01T12:00:00+00:00")

    def test_handles_string(self):
        self.assertEqual(_serialize_user_field("hello"), "hello")

    def test_handles_json_list(self):
        val = ["urn:assurance:IAP/low", "urn:assurance:IAP/medium"]
        self.assertEqual(_serialize_user_field(val), val)


class TestBuildFilteredUserAttributes(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = self.fixture.user
        self.user.first_name = "Alice"
        self.user.last_name = "Smith"
        self.user.email = "alice@example.com"
        self.user.phone_number = "+123456"
        self.user.save()

    def test_filters_by_exposed_attributes(self):
        attrs = _build_filtered_user_attributes(self.user, {"full_name", "email"})
        self.assertIn("first_name", attrs)
        self.assertIn("last_name", attrs)
        self.assertIn("email", attrs)
        self.assertNotIn("phone_number", attrs)

    def test_skips_empty_values(self):
        self.user.organization = ""
        self.user.save()
        attrs = _build_filtered_user_attributes(self.user, {"organization"})
        self.assertNotIn("organization", attrs)

    def test_skips_none_values(self):
        self.user.birth_date = None
        self.user.save()
        attrs = _build_filtered_user_attributes(self.user, {"birth_date"})
        self.assertNotIn("birth_date", attrs)

    def test_skips_empty_list(self):
        self.user.nationalities = []
        self.user.save()
        attrs = _build_filtered_user_attributes(self.user, {"nationalities"})
        self.assertNotIn("nationalities", attrs)

    def test_serializes_date_fields(self):
        self.user.birth_date = datetime.date(1990, 5, 15)
        self.user.save()
        attrs = _build_filtered_user_attributes(self.user, {"birth_date"})
        self.assertEqual(attrs["birth_date"], "1990-05-15")

    def test_passes_through_json_fields(self):
        self.user.nationalities = ["FI", "DE"]
        self.user.save()
        attrs = _build_filtered_user_attributes(self.user, {"nationalities"})
        self.assertEqual(attrs["nationalities"], ["FI", "DE"])


def _setup_event_subscription(user, offering):
    """Create event subscription and queue required for messages to be sent."""
    event_subscription = logging_factories.EventSubscriptionFactory(
        user=user,
        observable_objects=[
            {"object_type": logging_enums.ObservableObjectType.OFFERING_USER.value}
        ],
    )
    logging_factories.EventSubscriptionQueueFactory(
        event_subscription=event_subscription,
        offering_uuid=offering.uuid,
        object_type=logging_enums.ObservableObjectType.OFFERING_USER.value,
    )
    return event_subscription


class TestUserAttributeUpdateMessage(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = OfferingFactory(customer=self.fixture.customer)
        self.user = self.fixture.user
        self.user.first_name = "Alice"
        self.user.last_name = "Smith"
        self.user.email = "alice@example.com"
        self.user.save()

        self.offering_user = OfferingUserFactory(
            offering=self.offering,
            user=self.user,
            username="test-user",
        )
        models.OfferingUserAttributeConfig.objects.create(
            offering=self.offering,
            expose_full_name=True,
            expose_email=True,
        )
        _setup_event_subscription(self.fixture.staff, self.offering)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_user_attribute_change_sends_event(self, mock_publish):
        self.user.first_name = "Bob"
        self.user.save()

        mock_publish.assert_called_once()
        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "attribute_update")
        self.assertEqual(payload["offering_user_uuid"], self.offering_user.uuid.hex)
        self.assertEqual(payload["user_uuid"], self.user.uuid.hex)
        self.assertEqual(payload["username"], "test-user")
        self.assertIn("first_name", payload["changed_attributes"])
        self.assertEqual(payload["attributes"]["first_name"], "Bob")
        # last_name is exposed via full_name gate and non-empty
        self.assertIn("last_name", payload["attributes"])

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_user_attribute_change_filters_by_config(self, mock_publish):
        """Offering with expose_full_name=False: changing first_name sends no event."""
        config = models.OfferingUserAttributeConfig.objects.get(offering=self.offering)
        config.expose_full_name = False
        config.save()

        self.user.first_name = "Bob"
        self.user.save()

        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_user_attribute_change_fans_out_per_offering(self, mock_publish):
        """User in 2 offerings with different configs gets different payloads.

        This is also the regression test for send_user_attribute_update_message
        registering one transaction.on_commit(functools.partial(...)) per
        offering inside its loop: each callback must publish that offering's
        own messages, not whichever offering the loop last landed on. partial()
        binds `messages` at call time, so this can't actually go wrong now --
        but the only way to prove that (and catch a future regression to a
        `lambda: ...` closure, which *would* go wrong once callbacks run after
        the loop has finished) is to run the callbacks after the loop, the way
        production does. So, unlike the rest of this file, this test overrides
        transaction.on_commit to genuinely defer and batch the callbacks
        instead of relying on the suite's autouse _immediate_on_commit
        fixture, which executes each callback inline, inside its own loop
        iteration, where a late-binding bug could never surface either way.
        """
        offering2 = OfferingFactory(customer=self.fixture.customer)
        OfferingUserFactory(
            offering=offering2,
            user=self.user,
            username="test-user-2",
        )
        models.OfferingUserAttributeConfig.objects.create(
            offering=offering2,
            expose_full_name=False,
            expose_email=True,
        )
        _setup_event_subscription(self.fixture.staff, offering2)

        callbacks = []
        with mock.patch.object(transaction, "on_commit", side_effect=callbacks.append):
            self.user.first_name = "Bob"
            self.user.email = "bob@example.com"
            self.user.save()

        # Not published yet — only registered as commit callbacks.
        mock_publish.assert_not_called()
        self.assertEqual(len(callbacks), 2)

        for callback in callbacks:
            callback()

        # Should be called twice: once per offering
        self.assertEqual(mock_publish.call_count, 2)

        payloads = []
        for call in mock_publish.call_args_list:
            message = call[0][0][0]
            payloads.append(json.loads(message["payload"]))

        # Find payloads by offering_user_uuid
        payload_by_ou = {p["offering_user_uuid"]: p for p in payloads}

        # Offering 1: expose_full_name=True, expose_email=True
        p1 = payload_by_ou[self.offering_user.uuid.hex]
        self.assertIn("first_name", p1["changed_attributes"])
        self.assertIn("email", p1["changed_attributes"])
        self.assertIn("first_name", p1["attributes"])

        # Offering 2: expose_full_name=False, expose_email=True
        ou2 = models.OfferingUser.objects.get(offering=offering2, user=self.user)
        p2 = payload_by_ou[ou2.uuid.hex]
        self.assertIn("email", p2["changed_attributes"])
        self.assertNotIn("first_name", p2["changed_attributes"])
        self.assertNotIn("first_name", p2["attributes"])

    def _account_status_payloads(self, mock_publish):
        payloads = [
            json.loads(message["payload"])
            for call in mock_publish.call_args_list
            for message in call[0][0]
        ]
        return [p for p in payloads if p.get("action") == "account_status_update"]

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_deactivating_the_account_sends_its_status(self, mock_publish):
        """Sent even when the offering exposes no attributes: status is not personal data."""
        config = models.OfferingUserAttributeConfig.objects.get(offering=self.offering)
        config.expose_username = False
        config.expose_full_name = False
        config.expose_email = False
        config.save()

        self.user.is_active = False
        self.user.save()

        [payload] = self._account_status_payloads(mock_publish)
        self.assertEqual(payload["offering_user_uuid"], self.offering_user.uuid.hex)
        self.assertEqual(payload["user_uuid"], self.user.uuid.hex)
        self.assertEqual(payload["username"], "test-user")
        self.assertFalse(payload["user_is_active"])
        self.assertNotIn("attributes", payload)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_unrelated_user_change_sends_no_account_status(self, mock_publish):
        self.user.first_name = "Bob"
        self.user.save()

        self.assertEqual(self._account_status_payloads(mock_publish), [])

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_user_attribute_change_skips_non_profile_fields(self, mock_publish):
        self.user.is_staff = True
        self.user.save()

        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_user_create_does_not_trigger_attribute_event(self, mock_publish):
        """The handler should skip when created=True (new user)."""
        from waldur_core.structure.tests.factories import UserFactory

        UserFactory(first_name="NewUser")

        # The create handler is for OfferingUser, not User.
        # The attribute update handler should not fire for new users.
        # Note: mock_publish may be called for other signals, but not
        # for attribute_update action from our handler.
        for call in mock_publish.call_args_list:
            message = call[0][0][0]
            payload = json.loads(message["payload"])
            self.assertNotEqual(payload.get("action"), "attribute_update")


class TestOfferingUserCreateIncludesAttributes(TestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = OfferingFactory(customer=self.fixture.customer)
        self.user = self.fixture.user
        self.user.first_name = "Alice"
        self.user.last_name = "Smith"
        self.user.email = "alice@example.com"
        self.user.save()

        models.OfferingUserAttributeConfig.objects.create(
            offering=self.offering,
            expose_full_name=True,
            expose_email=True,
        )
        _setup_event_subscription(self.fixture.staff, self.offering)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_offering_user_create_includes_attributes(self, mock_publish):
        offering_user = OfferingUserFactory(
            offering=self.offering,
            user=self.user,
            username="new-user",
        )

        mock_publish.assert_called_once()
        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "create")
        self.assertEqual(payload["offering_user_uuid"], offering_user.uuid.hex)
        self.assertIn("attributes", payload)
        self.assertEqual(payload["attributes"]["first_name"], "Alice")
        self.assertEqual(payload["attributes"]["last_name"], "Smith")
        self.assertEqual(payload["attributes"]["email"], "alice@example.com")

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_offering_user_create_filters_attributes_by_config(self, mock_publish):
        """Create event should only include attributes allowed by config."""
        config = models.OfferingUserAttributeConfig.objects.get(offering=self.offering)
        config.expose_full_name = False
        config.save()

        # Refresh offering to clear cached reverse relation
        self.offering.refresh_from_db()

        OfferingUserFactory(
            offering=self.offering,
            user=self.user,
            username="new-user",
        )

        mock_publish.assert_called_once()
        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "create")
        self.assertIn("attributes", payload)
        self.assertNotIn("first_name", payload["attributes"])
        self.assertNotIn("last_name", payload["attributes"])
        self.assertIn("email", payload["attributes"])


class TestIdentityManagerReceivesOfferingUserEvents(TestCase):
    """Identity managers receive OFFERING_USER events for users whose
    active_isds overlap with the manager's managed_isds, even when the
    manager has no direct offering access."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        # Offering owned by a customer the identity manager is NOT part of
        self.offering = OfferingFactory(customer=self.fixture.customer)

        # The offering user's linked user has active_isds
        self.target_user = structure_factories.UserFactory(
            active_isds=["isd:efp", "isd:puhuri"],
        )
        self.offering_user = OfferingUserFactory(
            offering=self.offering,
            user=self.target_user,
            username="test-user",
        )

        # Identity manager with matching managed_isds but no offering access
        self.identity_manager = structure_factories.UserFactory(
            is_identity_manager=True,
            managed_isds=["isd:efp"],
        )
        _setup_event_subscription(self.identity_manager, self.offering)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_identity_manager_receives_offering_user_update(self, mock_publish):
        """Username update on offering user triggers event to identity manager."""
        self.offering_user.username = "new-username"
        self.offering_user.save()

        mock_publish.assert_called_once()
        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "update")
        self.assertEqual(payload["username"], "new-username")
        self.assertEqual(payload["user_uuid"], self.target_user.uuid.hex)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_identity_manager_receives_offering_user_create(self, mock_publish):
        """New offering user triggers create event to identity manager."""
        target_user2 = structure_factories.UserFactory(
            active_isds=["isd:efp"],
        )
        offering_user2 = OfferingUserFactory(
            offering=self.offering,
            user=target_user2,
            username="user-2",
        )

        mock_publish.assert_called_once()
        message = mock_publish.call_args[0][0][0]
        payload = json.loads(message["payload"])

        self.assertEqual(payload["action"], "create")
        self.assertEqual(payload["offering_user_uuid"], offering_user2.uuid.hex)

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_identity_manager_skipped_when_isds_dont_overlap(self, mock_publish):
        """No event when linked user's active_isds don't match managed_isds."""
        non_matching_user = structure_factories.UserFactory(
            active_isds=["isd:fenix"],
        )
        OfferingUserFactory(
            offering=self.offering,
            user=non_matching_user,
            username="fenix-user",
        )

        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_non_identity_manager_without_access_skipped(self, mock_publish):
        """Regular user without offering access does not receive events."""
        # Replace subscription with a regular user (not identity manager)
        regular_user = structure_factories.UserFactory()
        # Clear existing subscriptions and create one for the regular user
        logging_models.EventSubscription.objects.filter(
            user=self.identity_manager
        ).delete()
        _setup_event_subscription(regular_user, self.offering)

        self.offering_user.username = "changed"
        self.offering_user.save()

        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_identity_manager_without_managed_isds_skipped(self, mock_publish):
        """Identity manager with empty managed_isds does not receive events."""
        self.identity_manager.managed_isds = []
        self.identity_manager.save()

        self.offering_user.username = "changed"
        self.offering_user.save()

        mock_publish.assert_not_called()

    @mock.patch("waldur_core.logging.tasks.publish_messages.delay")
    def test_identity_manager_bypass_does_not_affect_order_events(self, mock_publish):
        """ORDER events are not delivered to identity managers without access."""
        # Replace the OFFERING_USER subscription with an ORDER subscription
        logging_models.EventSubscription.objects.filter(
            user=self.identity_manager
        ).delete()
        order_sub = logging_factories.EventSubscriptionFactory(
            user=self.identity_manager,
            observable_objects=[
                {"object_type": logging_enums.ObservableObjectType.ORDER.value}
            ],
        )
        logging_factories.EventSubscriptionQueueFactory(
            event_subscription=order_sub,
            offering_uuid=self.offering.uuid,
            object_type=logging_enums.ObservableObjectType.ORDER.value,
        )

        messages = prepare_messages(
            self.offering,
            {"order_uuid": "fake-uuid", "order_state": "done"},
            logging_enums.ObservableObjectType.ORDER,
        )

        self.assertEqual(messages, [])
