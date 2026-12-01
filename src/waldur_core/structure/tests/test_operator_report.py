from datetime import UTC, datetime
from unittest import mock

from django.core import mail
from django.test import TestCase

from waldur_core.core import utils
from waldur_core.core.models import Notification
from waldur_core.structure import operator_report
from waldur_core.structure.operator_report import (
    BaseOperatorReportSection,
    OperatorReportSectionData,
)


def make_section(key, order, data):
    class Section(BaseOperatorReportSection):
        section_key = key
        section_title = key.title()

        def get_section_data(self, period_start, period_end, max_attachment_bytes):
            return data

    Section.order = order
    return Section


def section_data(key, text):
    return OperatorReportSectionData(
        key=key,
        title=key.title(),
        text=text,
        html=f"<p>{text}</p>",
        attachments=[],
    )


@mock.patch.dict(operator_report._sections, clear=True)
class OperatorReportRegistryTest(TestCase):
    def test_report_period_is_previous_seven_days(self):
        now = datetime(2026, 11, 30, 10, 0, tzinfo=UTC)

        start, end = operator_report.report_period(now)

        self.assertEqual(start, datetime(2026, 11, 23, tzinfo=UTC))
        self.assertEqual(end, datetime(2026, 11, 30, tzinfo=UTC))

    def test_sections_sorted_by_order(self):
        operator_report.register_section(make_section("late", 50, None))
        operator_report.register_section(make_section("early", 10, None))

        keys = [s.section_key for s in operator_report.get_sections()]

        self.assertEqual(keys, ["early", "late"])

    def test_section_without_data_is_omitted(self):
        operator_report.register_section(make_section("empty", 10, None))
        operator_report.register_section(
            make_section("full", 20, section_data("full", "hello"))
        )
        start, end = operator_report.report_period(datetime(2026, 11, 30, tzinfo=UTC))

        collected = operator_report.collect_sections(start, end, 10 * 1024 * 1024)

        self.assertEqual([d.key for d in collected], ["full"])

    def test_build_report_includes_period_and_each_section_body(self):
        start, end = operator_report.report_period(datetime(2026, 11, 30, tzinfo=UTC))

        subject, text, html = operator_report.build_report(
            start,
            end,
            [section_data("alpha", "first body"), section_data("beta", "second")],
        )

        self.assertIn("2026-11-23", subject)
        self.assertIn("2026-11-29", subject)
        for body in (text, html):
            self.assertIn("Alpha", body)
            self.assertIn("first body", body)
            self.assertIn("Beta", body)
            self.assertIn("second", body)


def attachment(name, size):
    return operator_report.ReportAttachment(
        filename=name,
        content=bytes(size),
        mimetype="application/pdf",
        row_label=f"row {name}",
    )


@mock.patch.dict(operator_report._sections, clear=True)
class OperatorReportSendingTest(TestCase):
    def setUp(self):
        Notification.objects.create(key="structure.operator_report", enabled=True)
        self.start, self.end = operator_report.report_period(
            datetime(2026, 11, 30, tzinfo=UTC)
        )

    def send(self, attachments, max_bytes):
        data = section_data("alpha", "body")
        data.attachments = attachments
        return operator_report.send_report(
            ["finance@example.com"], self.start, self.end, [data], max_bytes
        )

    def test_single_mail_when_attachments_fit(self):
        sent = self.send([attachment("a.pdf", 1000), attachment("b.pdf", 1000)], 10**6)

        self.assertEqual(sent, 1)
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(len(mail.outbox[0].attachments), 2)
        self.assertNotIn("(1/", mail.outbox[0].subject)

    def test_splits_into_numbered_mails_under_cap(self):
        cap = 1024 * 1024
        files = [attachment(f"{i}.pdf", 300 * 1024) for i in range(5)]

        sent = self.send(files, cap)

        self.assertEqual(sent, 3)
        self.assertEqual(len(mail.outbox), 3)
        for i, message in enumerate(mail.outbox, start=1):
            self.assertTrue(message.subject.endswith(f"({i}/3)"), message.subject)
            self.assertLessEqual(operator_report.wire_size(message), cap)
        self.assertEqual(sum(len(m.attachments) for m in mail.outbox), 5)
        # Mail 1 has the report itself; follow-ups name only their own files.
        self.assertIn("body", mail.outbox[0].body)
        second = mail.outbox[1]
        for name, _, _ in second.attachments:
            self.assertIn(name, second.body)
        self.assertNotIn(mail.outbox[0].attachments[0][0], second.body)

    def test_packing_terminates_with_oversized(self):
        # A file that cannot fit even alone still goes out, in a mail of its
        # own, rather than looping or being dropped silently.
        cap = 200 * 1024
        files = [attachment("small.pdf", 1000), attachment("huge.pdf", 300 * 1024)]

        sent = self.send(files, cap)

        self.assertEqual(sent, 2)
        self.assertEqual([len(m.attachments) for m in mail.outbox], [1, 1])

    def test_failed_mail_is_logged(self):
        with (
            mock.patch(
                "waldur_core.core.utils.send_mail", side_effect=OSError("smtp down")
            ),
            self.assertLogs("waldur_core.structure.operator_report", "WARNING") as logs,
        ):
            sent = self.send([attachment("a.pdf", 1000)], 10**6)

        self.assertEqual(sent, 0)
        self.assertIn("2026-11-23", logs.output[0])
        self.assertIn("1/1", logs.output[0])

    def test_size_is_measured_as_sent_with_crlf(self):
        # SMTP carries CRLF line endings, which make a base64-heavy mail about
        # 1.3% larger than its LF form: a cap set just above the LF size must
        # still hold for what goes over the wire.
        files = [attachment(f"{i}.pdf", 100 * 1024) for i in range(3)]
        data = section_data("alpha", "body")
        data.attachments = files
        report = operator_report.build_report(self.start, self.end, [data])
        lf_size = len(
            utils.build_email(
                f"{report[0]} (99/99)",
                report[1],
                to=["finance@example.com"],
                html_message=report[2],
                attachments=[(a.filename, a.content, a.mimetype) for a in files],
            )
            .message()
            .as_bytes()
        )

        self.send(files, lf_size + 100)

        for message in mail.outbox:
            self.assertLessEqual(operator_report.wire_size(message), lf_size + 100)
