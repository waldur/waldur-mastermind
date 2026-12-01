from datetime import UTC, datetime, timedelta

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from waldur_core.structure.operator_report import report_period
from waldur_mastermind.marketplace import models
from waldur_mastermind.marketplace.enums import OrderStates
from waldur_mastermind.marketplace.operator_report import PurchaseOrdersSection
from waldur_mastermind.marketplace.tests import factories

PDF = b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
NOW = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)
START, END = report_period(NOW)
INSIDE = START + timedelta(days=2)
NO_LIMIT = 10 * 1024 * 1024


def pdf(name="po.pdf", content=PDF):
    return SimpleUploadedFile(name, content, content_type="application/pdf")


class PurchaseOrdersSectionTest(TestCase):
    def setUp(self):
        self.offering = factories.OfferingFactory(
            plugin_options={"include_purchase_orders_in_operator_report": True}
        )

    def make_order(
        self, approved=INSIDE, state=OrderStates.DONE, attachment=True, **kw
    ):
        created = kw.pop("created", approved or INSIDE)
        order = factories.OrderFactory(
            offering=kw.pop("offering", self.offering),
            state=state,
            attachment=pdf() if attachment else None,
            **kw,
        )
        models.Order.objects.filter(pk=order.pk).update(
            created=created, approved_at=approved
        )
        order.refresh_from_db()
        return order

    def collect(self, max_bytes=NO_LIMIT):
        return PurchaseOrdersSection().get_section_data(START, END, max_bytes)

    def test_no_orders_gives_no_section(self):
        self.assertIsNone(self.collect())

    def test_selection_rules(self):
        included = self.make_order()
        erred = self.make_order(state=OrderStates.ERRED)
        excluded = [
            self.make_order(
                offering=factories.OfferingFactory(
                    plugin_options={"include_purchase_orders_in_operator_report": False}
                )
            ),
            self.make_order(attachment=False),
            self.make_order(state=OrderStates.REJECTED),
            self.make_order(state=OrderStates.CANCELED),
            self.make_order(approved=START - timedelta(seconds=1)),
            # Its purchase order can still be replaced, so it waits for approval.
            self.make_order(approved=None, state=OrderStates.PENDING_PROVIDER),
        ]

        data = self.collect()

        self.assertIn(included.uuid.hex, data.text)
        self.assertIn(erred.uuid.hex, data.text)
        self.assertIn("erred", data.text)
        for order in excluded:
            self.assertNotIn(order.uuid.hex, data.text)
        self.assertEqual(len(data.attachments), 2)

    def test_period_is_half_open(self):
        at_start = self.make_order(approved=START)
        at_end = self.make_order(approved=END)

        data = self.collect()

        self.assertIn(at_start.uuid.hex, data.text)
        self.assertNotIn(at_end.uuid.hex, data.text)

    def test_order_created_earlier_is_reported_in_its_approval_week(self):
        # A purchase order uploaded after the order was placed is still final
        # by approval, so nothing uploaded before approval is missed.
        order = self.make_order(created=START - timedelta(days=20))

        data = self.collect()

        self.assertIn(order.uuid.hex, data.text)
        self.assertEqual(len(data.attachments), 1)

    def test_attachment_bytes_and_filename(self):
        order = self.make_order()

        attachment = self.collect().attachments[0]

        self.assertEqual(attachment.content, PDF)
        self.assertEqual(attachment.mimetype, "application/pdf")
        self.assertEqual(
            attachment.filename,
            f"{INSIDE:%Y-%m-%d}_{order.project.slug}_{order.uuid.hex[:8]}.pdf",
        )

    def test_row_carries_order_details(self):
        order = self.make_order(created=INSIDE - timedelta(days=1))

        data = self.collect()

        for value in (
            order.project.customer.name,
            order.project.name,
            order.offering.name,
            order.plan.name,
            order.created_by.full_name,
            order.created_by.email,
            f"{INSIDE - timedelta(days=1):%Y-%m-%d}",
            f"{INSIDE:%Y-%m-%d}",
        ):
            self.assertIn(value, data.text)
            self.assertIn(value, data.html)

    def test_cost_is_shown_with_two_decimals(self):
        order = self.make_order()
        models.Order.objects.filter(pk=order.pk).update(cost="12.5")

        data = self.collect()

        for body in (data.text, data.html):
            self.assertIn("12.50", body)
            self.assertNotIn("12.5000", body)

    def test_oversized_po_is_listed_not_attached(self):
        order = self.make_order()

        data = self.collect(max_bytes=len(PDF) - 1)

        self.assertEqual(data.attachments, [])
        self.assertIn(order.uuid.hex, data.text)
        self.assertIn("too large to attach", data.text)

    def test_po_missing_from_storage_is_listed_not_attached_empty(self):
        present = self.make_order()
        missing = self.make_order()
        missing.attachment.storage.delete(missing.attachment.name)

        with self.assertLogs(
            "waldur_mastermind.marketplace.operator_report", "WARNING"
        ):
            data = self.collect()

        self.assertEqual(len(data.attachments), 1)
        self.assertEqual(data.attachments[0].content, PDF)
        self.assertIn(present.uuid.hex, data.text)
        self.assertIn(missing.uuid.hex, data.text)
        self.assertIn("Purchase order file is missing", data.text)
        self.assertIn("Purchase order file is missing", data.html)
