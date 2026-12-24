import contextlib
from unittest import mock

from django.core import mail
from django.test import TestCase, override_settings
from django.utils import timezone
from freezegun import freeze_time
from rest_framework import test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.core.tests.helpers import present
from waldur_core.logging.models import NotificationDelivery
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures
from waldur_mastermind.invoices import models, tasks
from waldur_mastermind.invoices.enums import PaymentTypes
from waldur_mastermind.invoices.tests import factories

INVOICE_SETTINGS = {
    "ISSUER_DETAILS": {},
    "PAYMENT_INTERVAL": 30,
    "INVOICE_REPORTING": {"ENABLE": False, "EMAIL": "", "CSV_PARAMS": {}},
    "SEND_CUSTOMER_INVOICES": False,
    "INVOICE_FINALIZATION_GRACE_PERIOD_HOURS": 0,
}
GRACE_SETTINGS = {**INVOICE_SETTINGS, "INVOICE_FINALIZATION_GRACE_PERIOD_HOURS": 24}


@contextlib.contextmanager
def inline_tasks():
    """Run the sending tasks inline, as a worker would, and skip the PDF."""
    with (
        mock.patch.object(
            tasks.send_new_invoices_notification,
            "delay",
            side_effect=tasks.send_new_invoices_notification,
        ),
        mock.patch.object(
            tasks.send_invoice_notification,
            "delay",
            side_effect=tasks.send_invoice_notification,
        ),
        mock.patch.object(tasks.utils, "create_invoice_pdf", return_value=b"%PDF-"),
    ):
        yield


@override_settings(WALDUR_INVOICES=INVOICE_SETTINGS)
class AutomaticSendingTest(TestCase):
    def setUp(self):
        structure_factories.NotificationFactory(key="invoices.notification")
        self.fixture = structure_fixtures.CustomerFixture()
        self.customer = self.fixture.customer
        self.owner = self.fixture.owner

    def create_invoice(self, customer=None, unit_price=10):
        customer = customer or self.customer
        invoice = factories.InvoiceFactory(customer=customer, invoice_date=None)
        factories.InvoiceItemFactory(
            invoice=invoice,
            project=structure_factories.ProjectFactory(customer=customer),
            unit_price=unit_price,
            quantity=1,
        )
        return invoice

    def finalize(self, date="2020-02-01"):
        with freeze_time(date), inline_tasks():
            tasks.create_monthly_invoices()

    @override_config(SEND_INVOICES_ON_FINALIZATION=False)
    def test_nothing_is_sent_when_disabled(self):
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_finalized_invoice_is_sent_once_and_marked(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()
        self.finalize()

        invoice.refresh_from_db()
        self.assertEqual(invoice.state, models.Invoice.States.CREATED)
        self.assertIsNotNone(invoice.notification_sent_at)
        self.assertEqual(
            [address for m in mail.outbox for address in m.to], [self.owner.email]
        )

        with freeze_time("2020-02-01 05:00"), inline_tasks():
            tasks.send_new_invoices_notification()
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_current_month_pending_invoice_is_not_sent(self):
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()

        current = models.Invoice.objects.get(customer=self.customer, year=2020, month=2)
        self.assertEqual(current.state, models.Invoice.States.PENDING)
        self.assertIsNone(current.notification_sent_at)
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=False)
    @override_settings(
        WALDUR_INVOICES={**INVOICE_SETTINGS, "SEND_CUSTOMER_INVOICES": True}
    )
    def test_deployment_setting_still_enables_sending(self):
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    @override_settings(WALDUR_INVOICES=GRACE_SETTINGS)
    def test_sent_after_grace_period_finalization(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()
        self.finalize("2020-02-01")
        self.assertEqual(len(mail.outbox), 0)

        with freeze_time("2020-02-02 01:00"), inline_tasks():
            tasks.finalize_previous_invoices()

        invoice.refresh_from_db()
        self.assertEqual(invoice.state, models.Invoice.States.CREATED)
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_the_hourly_run_records_nothing_while_the_mail_is_switched_off(self):
        # The run repeats until each invoice is sent, which a switched-off
        # mail never is: each run would record every owner again.
        Notification.objects.filter(key="invoices.notification").update(enabled=False)
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()

        for hour in ("2020-02-02 01:30", "2020-02-02 02:30"):
            with freeze_time(hour), inline_tasks():
                tasks.send_new_invoices_notification()

        self.assertEqual(len(mail.outbox), 0)
        self.assertFalse(NotificationDelivery.objects.exists())

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_zero_total_invoice_is_not_sent(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice(unit_price=0)
        self.finalize()

        invoice.refresh_from_db()
        self.assertEqual(len(mail.outbox), 0)
        self.assertIsNone(invoice.notification_sent_at)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_archived_customer_is_skipped(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()
        self.finalize()
        mail.outbox.clear()
        models.Invoice.objects.filter(pk=invoice.pk).update(notification_sent_at=None)
        self.customer.archived = True
        self.customer.save()

        with freeze_time("2020-02-01 05:00"), inline_tasks():
            tasks.send_new_invoices_notification()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_fixed_price_customer_is_skipped(self):
        factories.PaymentProfileFactory(
            organization=self.customer,
            payment_type=PaymentTypes.FIXED_PRICE,
            is_active=True,
        )
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_customer_without_recipients_is_not_marked_sent(self):
        customer = structure_factories.CustomerFactory()
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice(customer=customer)
        self.finalize()

        invoice.refresh_from_db()
        self.assertEqual(invoice.state, models.Invoice.States.CREATED)
        self.assertIsNone(invoice.notification_sent_at)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_invoice_finalized_in_an_earlier_month_is_not_sent(self):
        # Enabling the setting must not email the history of unsent invoices.
        with freeze_time("2020-01-10"):
            self.create_invoice()
        with override_config(SEND_INVOICES_ON_FINALIZATION=False):
            self.finalize("2020-02-01")

        with freeze_time("2020-03-15"), inline_tasks():
            tasks.send_new_invoices_notification()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(SEND_INVOICES_ON_FINALIZATION=False)
    def test_task_does_nothing_when_disabled(self):
        with freeze_time("2020-01-10"):
            self.create_invoice()
        self.finalize()
        with freeze_time("2020-02-01 05:00"), inline_tasks():
            tasks.send_new_invoices_notification()
        self.assertEqual(len(mail.outbox), 0)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_unaccepted_send_is_not_recorded_and_is_retried(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()

        # The notification is switched off, or every recipient was refused.
        with mock.patch.object(tasks.core_utils, "broadcast_mail", return_value=[]):
            self.finalize()
        invoice.refresh_from_db()
        self.assertIsNone(invoice.notification_sent_at)

        with freeze_time("2020-02-03 00:30"), inline_tasks():
            tasks.send_new_invoices_notification()
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.notification_sent_at)
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    @override_settings(WALDUR_INVOICES=GRACE_SETTINGS)
    def test_invoice_stuck_in_finalization_does_not_hold_back_the_others(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()
            stuck = self.create_invoice(
                customer=structure_fixtures.CustomerFixture().customer
            )
        self.finalize("2020-02-01")

        original = tasks.process_invoice_credits

        def fail_for_stuck(inv):
            if inv.pk == stuck.pk:
                raise RuntimeError("cannot finalize")
            return original(inv)

        with (
            freeze_time("2020-02-02 01:00"),
            inline_tasks(),
            mock.patch.object(
                tasks, "process_invoice_credits", side_effect=fail_for_stuck
            ),
        ):
            tasks.finalize_previous_invoices()
        self.assertEqual(len(mail.outbox), 0)

        # The hourly run sends what did finalize.
        with freeze_time("2020-02-02 01:30"), inline_tasks():
            tasks.send_new_invoices_notification()
        invoice.refresh_from_db()
        self.assertIsNotNone(invoice.notification_sent_at)
        self.assertEqual(len(mail.outbox), 1)

    @override_config(SEND_INVOICES_ON_FINALIZATION=True)
    def test_failed_send_is_retried(self):
        with freeze_time("2020-01-10"):
            invoice = self.create_invoice()

        with (
            mock.patch.object(
                tasks.core_utils, "broadcast_mail", side_effect=RuntimeError
            ),
            self.assertRaises(RuntimeError),
        ):
            self.finalize()

        invoice.refresh_from_db()
        self.assertEqual(invoice.state, models.Invoice.States.CREATED)
        self.assertIsNone(invoice.notification_sent_at)

        with freeze_time("2020-02-03 00:30"), inline_tasks():
            tasks.send_new_invoices_notification()
        self.assertEqual(len(mail.outbox), 1)


@override_settings(WALDUR_INVOICES=INVOICE_SETTINGS)
class ManualSendingTest(TestCase):
    def setUp(self):
        structure_factories.NotificationFactory(key="invoices.notification")
        self.fixture = structure_fixtures.CustomerFixture()
        self.fixture.owner
        self.invoice = factories.InvoiceFactory(
            customer=self.fixture.customer, state=models.Invoice.States.CREATED
        )

    def test_manual_send_records_time_and_can_resend(self):
        with mock.patch.object(tasks.utils, "create_invoice_pdf", return_value=b""):
            tasks.send_invoice_notification(self.invoice.uuid.hex)
            self.invoice.refresh_from_db()
            first = self.invoice.notification_sent_at
            self.assertIsNotNone(first)
            self.assertLessEqual(present(first), timezone.now())

            tasks.send_invoice_notification(self.invoice.uuid.hex)
        self.assertEqual(len(mail.outbox), 2)


@override_settings(WALDUR_INVOICES=INVOICE_SETTINGS)
class InvoiceNotificationRecordTest(test.APITestCase):
    """Invoice mails are recorded per owner, about the invoice; configured
    invoice addresses stay addresses (waldur/waldur-mastermind#1645)."""

    def setUp(self):
        structure_factories.NotificationFactory(key="invoices.notification")
        self.fixture = structure_fixtures.CustomerFixture()
        self.customer = self.fixture.customer
        self.owner = self.fixture.owner
        self.invoice = factories.InvoiceFactory(customer=self.customer)

    def send(self):
        with mock.patch.object(
            tasks.utils, "create_invoice_pdf", return_value=b"%PDF-"
        ):
            tasks.send_invoice_notification(self.invoice.uuid.hex)

    def test_the_owners_are_recorded_as_users(self):
        self.send()

        row = NotificationDelivery.objects.get()
        self.assertEqual(row.user, self.owner)
        self.assertEqual(row.scope, self.invoice)
        self.assertEqual(row.notification_key, "invoices.notification")

    def test_configured_invoice_addresses_are_recorded_without_a_user(self):
        self.customer.invoice_emails = "billing@example.com"
        self.customer.save()

        self.send()

        self.assertEqual(mail.outbox[0].to, ["billing@example.com"])
        row = NotificationDelivery.objects.get()
        self.assertIsNone(row.user)
        self.assertEqual(row.email, "billing@example.com")
