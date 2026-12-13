from django.core import mail
from freezegun import freeze_time
from rest_framework import test

from waldur_core.core.tests.helpers import recorded_recipients, recorded_scopes
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.marketplace.enums import (
    BOOKING_OFFERING,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.tests import factories as marketplace_factories

from .. import tasks, utils


class NotificationsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.offering = marketplace_factories.OfferingFactory(type=BOOKING_OFFERING)
        self.order = self.book()
        self.resource = self.order.resource

    def book(self, **kwargs):
        order = marketplace_factories.OrderFactory(
            offering=self.offering,
            attributes={
                "schedules": [
                    {
                        "start": "2019-01-03T00:00:00.000000Z",
                        "end": "2019-01-05T23:59:59.000000Z",
                    },
                ],
                "name": "booking",
            },
            state=OrderStates.EXECUTING,
            **kwargs,
        )

        orders_utils.process_order(order, self.fixture.staff)

        order.resource.state = ResourceStates.OK
        order.resource.save()
        return order

    @freeze_time("2019-01-02")
    def test_the_booker_is_recorded_with_the_resource(self):
        # waldur/waldur-mastermind#1654
        structure_factories.NotificationFactory(key="booking.notification")

        tasks.send_notifications_about_upcoming_bookings()

        booker = self.order.created_by
        self.assertEqual(
            recorded_recipients("booking.notification"), {(booker, booker.email)}
        )
        self.assertEqual(recorded_scopes("booking.notification"), {self.resource})

    @freeze_time("2019-01-02")
    def test_a_booker_without_mail_does_not_stop_the_others(self):
        structure_factories.NotificationFactory(key="booking.notification")
        self.book(created_by=structure_factories.UserFactory())
        # The booker reached first has no mail; the next one still gets theirs.
        first, second = (
            info["user"] for info in utils.get_info_about_upcoming_bookings()
        )
        first.notifications_enabled = False
        first.save()
        other = second

        tasks.send_notifications_about_upcoming_bookings()

        self.assertEqual([message.to for message in mail.outbox], [[other.email]])
        self.assertEqual(
            recorded_recipients("booking.notification"), {(other, other.email)}
        )

    @freeze_time("2019-01-02")
    def test_send_notification_message_one_day_before_event(self):
        event_type = "notification"
        structure_factories.NotificationFactory(key=f"booking.{event_type}")
        tasks.send_notifications_about_upcoming_bookings()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.order.created_by.email])
        self.assertEqual(mail.outbox[0].subject, "Reminder about upcoming booking.")
        self.assertTrue("booking" in mail.outbox[0].body)

    @freeze_time("2019-01-01")
    def test_not_send_notification_message_more_one_day_before_event(self):
        tasks.send_notifications_about_upcoming_bookings()
        self.assertEqual(len(mail.outbox), 0)
