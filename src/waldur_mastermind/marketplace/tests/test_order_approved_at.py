from datetime import UTC, datetime, timedelta

from django.test import TestCase
from freezegun import freeze_time

from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.tests import factories

APPROVED = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


class OrderApprovedAtTest(TestCase):
    def test_pending_order_is_not_approved(self):
        order = factories.OrderFactory(state=OrderStates.PENDING_CONSUMER)

        self.assertIsNone(order.approved_at)

    def test_stamped_when_order_starts_executing(self):
        order = factories.OrderFactory(state=OrderStates.PENDING_PROVIDER)

        with freeze_time(APPROVED):
            order.set_state_executing()
            order.save(update_fields=["state"])

        order.refresh_from_db()
        self.assertEqual(order.approved_at, APPROVED)

    def test_stamped_when_order_waits_for_start_date(self):
        # The purchase order can no longer change here, so the order counts
        # as approved before it executes.
        order = factories.OrderFactory(state=OrderStates.PENDING_PROVIDER)

        with freeze_time(APPROVED):
            order.state = OrderStates.PENDING_START_DATE
            order.save(update_fields=["state"])

        order.refresh_from_db()
        self.assertEqual(order.approved_at, APPROVED)

    def test_order_placed_without_review_is_stamped_on_create(self):
        with freeze_time(APPROVED):
            order = factories.OrderFactory(state=OrderStates.EXECUTING)

        self.assertEqual(order.approved_at, APPROVED)

    def test_retry_of_erred_order_keeps_first_approval(self):
        with freeze_time(APPROVED):
            order = factories.OrderFactory(state=OrderStates.EXECUTING)
        order.set_state_erred()
        order.save()

        with freeze_time(APPROVED + timedelta(days=10)):
            order.set_state_executing()
            order.save()

        order.refresh_from_db()
        self.assertEqual(order.approved_at, APPROVED)

    def test_order_erred_while_pending_is_not_approved(self):
        order = factories.OrderFactory(state=OrderStates.PENDING_CONSUMER)

        order.set_state_erred()
        order.save()

        self.assertIsNone(order.approved_at)

    def test_order_approved_before_the_field_existed_is_not_stamped_later(self):
        # Otherwise every old order that is saved again would turn up in the
        # next operator report.
        order = factories.OrderFactory(state=OrderStates.DONE)
        models.Order.objects.filter(pk=order.pk).update(approved_at=None)
        order.refresh_from_db()

        order.output = "updated"
        order.save()

        order.refresh_from_db()
        self.assertIsNone(order.approved_at)
