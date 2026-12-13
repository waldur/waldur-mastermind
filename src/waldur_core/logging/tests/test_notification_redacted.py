"""Records marked where a secret was removed from the stored copy
(waldur/waldur-mastermind#1656)."""

import importlib
from datetime import timedelta
from unittest import mock

from django.core import mail
from django.db import connection
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils
from waldur_core.core.models import Notification, User
from waldur_core.logging.models import EmailLog, NotificationDelivery
from waldur_core.structure.tests import factories as structure_factories

MY_NOTIFICATIONS = "/api/my-notifications/"
DELIVERIES = "/api/notification-deliveries/"
ADDRESS = "alice@example.com"
LINK = "https://portal.example.com/invitation/0123456789abcdef/?a=1&b=2"

backfill_migration = importlib.import_module(
    "waldur_core.logging.migrations.0040_backfill_notificationdelivery_redacted"
)


def deliver(recipients, rendered, secrets):
    with mock.patch.object(utils, "notification_secrets", return_value=secrets):
        utils.broadcast_mail("app", "event", {}, recipients, rendered=rendered)


class RecordedFlagTest(test.APITestCase):
    def setUp(self):
        Notification.objects.create(key="app.event", enabled=True)
        self.alice = structure_factories.UserFactory(email=ADDRESS)
        self.bob = structure_factories.UserFactory(email="bob@example.com")
        mail.outbox = []

    def flags(self):
        return list(
            NotificationDelivery.objects.order_by("id").values_list(
                "redacted", flat=True
            )
        )

    def test_a_secret_the_mail_prints_marks_every_row_of_the_call(self):
        deliver(
            [self.alice, self.bob],
            ("Your invitation", f"Open {LINK} to accept.", "<p>Accept</p>"),
            [LINK],
        )

        self.assertEqual(self.flags(), [True, True])

    def test_a_secret_printed_only_in_the_html_marks_the_row(self):
        # In HTML the link's "&" is written "&amp;".
        html = '<a href="https://portal.example.com/invitation/0123456789abcdef/?a=1&amp;b=2">x</a>'
        deliver([self.alice], ("Your invitation", "Open the portal.", html), [LINK])

        self.assertEqual(self.flags(), [True])

    def test_a_secret_printed_only_in_the_subject_marks_the_row(self):
        code = "ABCD-1234-EFGH"
        deliver([self.alice], (f"Code {code}", "Text", "<p>Html</p>"), [code])

        self.assertEqual(self.flags(), [True])

    def test_a_secret_the_mail_does_not_print_leaves_it_unmarked(self):
        deliver(
            [self.alice],
            ("Your invitation", "Open the portal to accept.", "<p>Accept</p>"),
            [LINK],
        )

        self.assertEqual(self.flags(), [False])

    def test_a_notification_without_secrets_is_unmarked(self):
        deliver(
            [self.alice],
            ("Your order", f"Order text {LINK}", "<p>Order html</p>"),
            [],
        )

        self.assertEqual(self.flags(), [False])

    def test_cutting_a_long_subject_alone_is_no_redaction(self):
        # Called directly: the email log does not take a subject this long.
        for subject, redacted in (
            ("x" * 300, False),
            ("x" * 300 + LINK, True),
        ):
            NotificationDelivery.objects.all().delete()
            utils._record_deliveries(
                "app.event",
                [self.alice],
                NotificationDelivery.Status.SENT,
                (subject, "Text", "<p>Html</p>"),
                [LINK],
            )

            row = NotificationDelivery.objects.get()
            self.assertEqual(len(row.subject), 255)
            self.assertIs(row.redacted, redacted)


class ExposedFlagTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        self.marked = NotificationDelivery.objects.create(
            user=self.user,
            email=ADDRESS,
            notification_key="users.invitation_created",
            body_text=f"Open {utils.REDACTED}",
            status=NotificationDelivery.Status.SENT,
            redacted=True,
        )
        self.plain = NotificationDelivery.objects.create(
            user=self.user,
            email=ADDRESS,
            notification_key="app.event",
            status=NotificationDelivery.Status.SENT,
        )

    def flags(self, url, user):
        self.client.force_authenticate(user)
        response = self.client.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {row["uuid"]: row["redacted"] for row in response.data}

    def test_the_user_sees_it(self):
        self.assertEqual(
            self.flags(MY_NOTIFICATIONS, self.user),
            {self.marked.uuid.hex: True, self.plain.uuid.hex: False},
        )
        self.client.force_authenticate(self.user)
        response = self.client.get(f"{MY_NOTIFICATIONS}{self.marked.uuid.hex}/")
        self.assertIs(response.data["redacted"], True)

    def test_staff_see_it(self):
        staff = structure_factories.UserFactory(is_staff=True)
        self.assertEqual(
            self.flags(DELIVERIES, staff),
            {self.marked.uuid.hex: True, self.plain.uuid.hex: False},
        )


@override_config(NOTIFICATIONS_MATCH_BY_ADDRESS=True)
class MatchedFlagTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=self.user.pk).update(
            date_joined=timezone.now() - timedelta(days=30)
        )
        self.user.refresh_from_db()
        self.client.force_authenticate(self.user)

    def flags(self):
        response = self.client.get(MY_NOTIFICATIONS)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return {
            row["uuid"]: (row["source"], row["matched_by_address"], row["redacted"])
            for row in response.data
        }

    def test_a_matched_log_row_shows_whether_its_body_has_the_marker(self):
        plain = EmailLog.objects.create(
            subject="Old mail", body="Body", emails=[ADDRESS]
        )
        marked = EmailLog.objects.create(
            subject="Old mail", body=f"Code {utils.REDACTED}", emails=[ADDRESS]
        )
        # Rows showing the marker are not matched while their flag is
        # current; one whose flag says otherwise is listed, and marked.
        EmailLog.objects.filter(pk=marked.pk).update(may_carry_secret=False)
        record = NotificationDelivery.objects.create(
            email=ADDRESS,
            notification_key="app.event",
            status=NotificationDelivery.Status.SENT,
        )

        self.assertEqual(
            self.flags(),
            {
                plain.uuid.hex: ("email_log", True, False),
                marked.uuid.hex: ("email_log", True, True),
                record.uuid.hex: ("record", True, False),
            },
        )
        response = self.client.get(f"{MY_NOTIFICATIONS}{marked.uuid.hex}/")
        self.assertIs(response.data["redacted"], True)


class BackfillTest(test.APITestCase):
    def make(self, **kwargs):
        return NotificationDelivery.objects.create(
            email=ADDRESS,
            notification_key="app.event",
            status=NotificationDelivery.Status.SENT,
            **kwargs,
        )

    def test_rows_showing_the_marker_are_marked(self):
        rows = [
            self.make(subject=f"Code {utils.REDACTED}"),
            self.make(body_text=f"Open {utils.REDACTED}"),
            self.make(body_html=f"<a>{utils.REDACTED}</a>"),
            self.make(body_text="Nothing removed here"),
            # Only the marker itself counts, as written.
            self.make(body_text="[Removed] or removed]"),
            self.make(body_text="Open the portal", redacted=True),
        ]

        backfill_migration.backfill(connection, batch_size=2)

        self.assertEqual(
            [NotificationDelivery.objects.get(pk=row.pk).redacted for row in rows],
            [True, True, True, False, False, True],
        )

    def test_an_empty_table_is_left_alone(self):
        backfill_migration.backfill(connection)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_the_marker_is_the_one_redaction_writes(self):
        self.assertEqual(backfill_migration.REDACTED, utils.REDACTED)
