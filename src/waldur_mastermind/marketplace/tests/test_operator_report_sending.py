from datetime import UTC, datetime, timedelta
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from freezegun import freeze_time

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.structure.digest_tasks import send_operator_report
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.tests import factories

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
MONDAY = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
LAST_WEEK = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)


@override_config(
    OPERATOR_REPORT_EMAILS="finance@example.com, purchasing@example.com",
    OPERATOR_REPORT_DAY_OF_WEEK="monday",
    OPERATOR_REPORT_MAX_EMAIL_SIZE_MB=10,
)
class SendOperatorReportTest(TestCase):
    def setUp(self):
        cache.clear()
        Notification.objects.create(key="structure.operator_report", enabled=True)
        self.offering = factories.OfferingFactory(
            plugin_options={"include_purchase_orders_in_operator_report": True}
        )

    def make_order(self, created=LAST_WEEK):
        order = factories.OrderFactory(
            offering=self.offering,
            state=OrderStates.DONE,
            attachment=SimpleUploadedFile(
                "po.pdf", PDF, content_type="application/pdf"
            ),
        )
        models.Order.objects.filter(pk=order.pk).update(
            created=created, approved_at=created
        )
        return order

    @freeze_time(MONDAY)
    def test_single_mail_when_attachments_fit(self):
        orders = [self.make_order() for _ in range(3)]

        send_operator_report()

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.to, ["finance@example.com", "purchasing@example.com"])
        self.assertIn("2026-11-23", message.subject)
        self.assertIn("2026-11-29", message.subject)
        self.assertEqual(len(message.attachments), 3)
        for order in orders:
            self.assertIn(order.uuid.hex, message.body)

    @freeze_time(MONDAY + timedelta(days=1))
    def test_report_sent_on_configured_day_only(self):
        self.make_order()

        send_operator_report()

        self.assertEqual(len(mail.outbox), 0)

    @freeze_time(MONDAY)
    def test_second_run_same_day_sends_nothing(self):
        self.make_order()

        send_operator_report()
        send_operator_report()

        self.assertEqual(len(mail.outbox), 1)

    @freeze_time(MONDAY + timedelta(days=2))
    def test_force_resends_given_week(self):
        order = self.make_order()

        send_operator_report(period_end="2026-11-30", force=True)

        self.assertEqual(len(mail.outbox), 1)
        self.assertIn(order.uuid.hex, mail.outbox[0].body)

    @freeze_time(MONDAY)
    def test_empty_report_not_sent(self):
        self.make_order(created=MONDAY - timedelta(days=30))

        send_operator_report()

        self.assertEqual(len(mail.outbox), 0)

    @freeze_time(MONDAY)
    @override_config(OPERATOR_REPORT_EMAILS="")
    def test_no_recipients_no_send(self):
        self.make_order()

        send_operator_report()

        self.assertEqual(len(mail.outbox), 0)

    @freeze_time(MONDAY)
    def test_collection_error_does_not_use_up_the_day(self):
        self.make_order()
        with (
            mock.patch(
                "waldur_core.structure.operator_report.collect_sections",
                side_effect=RuntimeError("db hiccup"),
            ),
            self.assertRaises(RuntimeError),
        ):
            send_operator_report()

        send_operator_report()

        self.assertEqual(len(mail.outbox), 1)

    @freeze_time(MONDAY)
    def test_disabled_notification_does_not_use_up_the_day(self):
        self.make_order()
        Notification.objects.filter(key="structure.operator_report").update(
            enabled=False
        )
        send_operator_report()
        Notification.objects.filter(key="structure.operator_report").update(
            enabled=True
        )

        send_operator_report()

        self.assertEqual(len(mail.outbox), 1)
