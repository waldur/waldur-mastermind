"""The chat digest mail: its registration and its templates."""

import re

from django.core import mail
from django.test import TestCase

from waldur_core.core import utils as core_utils
from waldur_core.core.models import Notification
from waldur_core.core.tests.helpers import html_body
from waldur_core.structure.tests import factories as structure_factories

KEY = "matrix_chat.chat_digest"
FOOTER = "Messages are end-to-end encrypted, so this email can't show them."
SETTINGS_LINK = "https://portal.example.com/chat/notifications/"
UNSUBSCRIBE_LINK = "https://portal.example.com/chat-email/unsubscribe/token-1/"
ROOM_LINKS = (
    "https://portal.example.com/projects/aaa/communication/",
    "https://portal.example.com/projects/bbb/communication/",
)
# Stands in for message text a careless caller might hand the template.
MESSAGE_TEXT = "the launch codes are 0000"


class ChatDigestMailTest(TestCase):
    def setUp(self):
        Notification.objects.create(key=KEY, enabled=True)
        self.user = structure_factories.UserFactory(first_name="Bob", last_name="Brown")

    def context(self, **overrides):
        context = {
            "user": self.user,
            "site_name": "Waldur",
            "subject_kind": "summary",
            "subject_sender": "Alice Smith",
            "subject_project": "Project X",
            "room_count": 2,
            "rooms": [
                {
                    "project_name": "Project X",
                    "customer_name": "Org One",
                    "link": ROOM_LINKS[0],
                    "unread_count": 7,
                    "senders": ["Alice Smith", "Carol White", "Dan Green"],
                    "other_senders": 2,
                    "mention_count": 1,
                    "is_new_chat": False,
                    "text": MESSAGE_TEXT,
                },
                {
                    "project_name": "Project Y",
                    "customer_name": "Org Two",
                    "link": ROOM_LINKS[1],
                    "unread_count": 0,
                    "senders": [],
                    "other_senders": 0,
                    "mention_count": 0,
                    "is_new_chat": True,
                    "text": MESSAGE_TEXT,
                },
            ],
            "settings_link": SETTINGS_LINK,
            "unsubscribe_link": UNSUBSCRIBE_LINK,
        }
        context.update(overrides)
        return context

    def send(self, **overrides):
        """Render through broadcast_mail, the path Task 5's sender takes."""
        mail.outbox.clear()
        core_utils.broadcast_mail(
            "matrix_chat", "chat_digest", self.context(**overrides), [self.user.email]
        )
        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        html = html_body(message)
        return message.subject, message.body, html

    def test_digest_is_registered(self):
        self.assertIn(KEY, core_utils.get_valid_notification_keys())
        self.assertEqual(
            core_utils.find_template_from_registry(
                "matrix_chat", "chat_digest", "subject.txt"
            ),
            "matrix_chat/chat_digest_subject.txt",
        )

    def test_subject_variants(self):
        expected = {
            "mention": "Alice Smith mentioned you in Project X",
            "room_mention": "Alice Smith notified everyone in Project X",
            "new_chat": "You were added to the team chat of Project X",
            "unread": "Unread chat messages in Project X",
        }
        for kind, subject in expected.items():
            with self.subTest(kind=kind):
                rendered, _, _ = self.send(subject_kind=kind, room_count=1)
                self.assertEqual(rendered, subject)

        rendered, _, _ = self.send(subject_kind="summary", room_count=3)
        self.assertEqual(rendered, "You have chat messages in 3 projects")
        self.assertNotIn("\n", rendered)

    def test_message_has_footer_and_links_and_no_text(self):
        _, text, html = self.send()

        for body in (text, html):
            with self.subTest(body=body[:20]):
                self.assertIn(FOOTER, body)
                self.assertIn(SETTINGS_LINK, body)
                self.assertIn(UNSUBSCRIBE_LINK, body)
                for link in ROOM_LINKS:
                    self.assertIn(link, body)
                for name in ("Project X", "Org One", "Project Y", "Org Two"):
                    self.assertIn(name, body)
                self.assertIn("Alice Smith, Carol White, Dan Green", body)
                self.assertNotIn(MESSAGE_TEXT, body)

        # One line per room in the plain text body.
        room_lines = [line for line in text.splitlines() if "/communication/" in line]
        self.assertEqual(len(room_lines), 2)
        self.assertIn("Project X", room_lines[0])
        self.assertIn("7", room_lines[0])
        self.assertIn(ROOM_LINKS[0], room_lines[0])

        # No tracking pixels, and every link points where it says it does.
        self.assertNotIn("<img", html)
        hrefs = set(re.findall(r'href="([^"]*)"', html))
        self.assertEqual(hrefs, {*ROOM_LINKS, SETTINGS_LINK, UNSUBSCRIBE_LINK})

        # A context without an unsubscribe link gets no line for it: a line
        # pointing nowhere would be worse than none.
        _, text, html = self.send(unsubscribe_link="")
        self.assertNotIn("nsubscribe", text)
        self.assertNotIn("nsubscribe", html)
        self.assertIn(SETTINGS_LINK, text)

    def test_names_are_escaped_in_the_html(self):
        # Customer, project and user names are set by people who can't write
        # markup into another user's mail.
        evil = "<img src=x onerror=alert(1)>"
        self.user.first_name = evil
        self.user.save()
        rooms = self.context()["rooms"]
        rooms[0].update(project_name=evil, customer_name=evil, senders=[evil, "B&B"])

        _, _, html = self.send(rooms=rooms)

        self.assertNotIn("<img", html)
        self.assertIn("&lt;img", html)
        self.assertNotIn("&amp;lt;", html)
