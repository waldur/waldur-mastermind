from django.core import mail
from django.test import TestCase

from waldur_core.core import utils
from waldur_core.core.models import Notification

FILES = [
    ("a.pdf", b"%PDF-a", "application/pdf"),
    ("b.pdf", b"%PDF-b", "application/pdf"),
]


class MailAttachmentsTest(TestCase):
    def test_send_mail_attaches_every_file(self):
        utils.send_mail("Subject", "Body", to=["ops@example.com"], attachments=FILES)

        self.assertEqual(mail.outbox[0].attachments, FILES)

    def test_build_email_matches_what_send_mail_sends(self):
        built = utils.build_email(
            "Subject", "Body", to=["ops@example.com"], attachments=FILES
        )
        utils.send_mail("Subject", "Body", to=["ops@example.com"], attachments=FILES)

        self.assertEqual(built.attachments, mail.outbox[0].attachments)
        self.assertEqual(built.body, mail.outbox[0].body)

    def test_broadcast_mail_single_message_forwards_attachments(self):
        Notification.objects.create(key="structure.operator_report", enabled=True)

        sent = utils.broadcast_mail(
            "structure",
            "operator_report",
            {},
            ["a@example.com", "b@example.com"],
            single_message=True,
            rendered=("Subject", "Body", "<p>Body</p>"),
            attachments=FILES,
        )

        self.assertEqual(sent, ["a@example.com", "b@example.com"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].attachments, FILES)
