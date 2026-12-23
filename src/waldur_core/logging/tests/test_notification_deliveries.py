"""The per-recipient record of notifications (waldur/waldur-mastermind#1645):
what ``broadcast_mail`` writes, the signed-in user's list, and its retention."""

import datetime
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from io import StringIO
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import utils
from waldur_core.core.metadata import WaldurCore
from waldur_core.core.models import Notification, User
from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.logging import serializers, tasks
from waldur_core.logging.models import EmailLog, NotificationDelivery
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.tests.test_pat_list_filtering import (
    _auth_header,
    _create_pat,
)
from waldur_core.structure.models import Customer
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

Status = NotificationDelivery.Status

RENDERED = ("Your order", "Order text", "<p>Order html</p>")

MY_NOTIFICATIONS = "/api/my-notifications/"
DELIVERIES = "/api/notification-deliveries/"


def deliver(recipients, **kwargs):
    return utils.broadcast_mail(
        "app",
        "event",
        {},
        recipients,
        rendered=kwargs.pop("rendered", RENDERED),
        **kwargs,
    )


class BroadcastMailRecordTest(test.APITestCase):
    def setUp(self):
        self.notification = Notification.objects.create(key="app.event", enabled=True)
        self.alice = structure_factories.UserFactory(email="alice@example.com")
        self.bob = structure_factories.UserFactory(email="bob@example.com")
        mail.outbox = []

    def test_a_user_recipient_gets_a_sent_row_with_user_key_content_and_log(self):
        project = structure_fixtures.ProjectFixture().project

        sent = deliver([self.alice], scope=project)

        # Callers compare the result with addresses, so users come back as one.
        self.assertEqual(sent, ["alice@example.com"])
        self.assertEqual(mail.outbox[0].to, ["alice@example.com"])
        row = NotificationDelivery.objects.get()
        self.assertEqual(row.user, self.alice)
        self.assertEqual(row.email, "alice@example.com")
        self.assertEqual(row.notification_key, "app.event")
        self.assertEqual(row.status, Status.SENT)
        self.assertEqual(
            (row.subject, row.body_text, row.body_html),
            ("Your order", "Order text", "<p>Order html</p>"),
        )
        self.assertEqual(row.scope, project)
        self.assertEqual(row.email_log, EmailLog.objects.get())
        self.assertEqual(row.message_id, mail.outbox[0].message()["Message-ID"])
        self.assertIsNone(row.seen_at)

    def test_each_user_gets_a_row_of_their_own_and_copy(self):
        deliver([self.alice, self.bob])

        self.assertEqual(
            [message.to for message in mail.outbox],
            [["alice@example.com"], ["bob@example.com"]],
        )
        rows = NotificationDelivery.objects.order_by("id")
        self.assertEqual([row.user for row in rows], [self.alice, self.bob])
        self.assertNotEqual(rows[0].message_id, rows[1].message_id)
        self.assertNotEqual(rows[0].email_log, rows[1].email_log)

    def test_a_bare_address_gets_a_row_with_no_user(self):
        deliver(["someone@example.com"])

        row = NotificationDelivery.objects.get()
        self.assertIsNone(row.user)
        self.assertEqual(row.email, "someone@example.com")
        self.assertEqual(row.status, Status.SENT)

    def test_a_user_without_an_email_is_skipped(self):
        self.bob.email = ""
        self.bob.save()

        sent = deliver([self.alice, self.bob])

        self.assertEqual(sent, ["alice@example.com"])
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(
            list(NotificationDelivery.objects.values_list("user", flat=True)),
            [self.alice.id],
        )

    def test_a_record_that_cannot_be_written_costs_no_mail(self):
        with (
            mock.patch.object(
                utils, "_record_deliveries", side_effect=RuntimeError("db")
            ),
            self.assertLogs("waldur_core.core.utils", level="ERROR"),
        ):
            sent = deliver([self.alice, self.bob])

        self.assertEqual(sent, ["alice@example.com", "bob@example.com"])
        self.assertEqual(len(mail.outbox), 2)
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_a_failed_send_gets_a_failed_row_and_the_rest_still_go(self):
        real_send_mail = utils.send_mail

        def send_mail(subject, body, to, **kwargs):
            if to == ["alice@example.com"]:
                raise OSError("refused")
            return real_send_mail(subject, body, to, **kwargs)

        with (
            mock.patch.object(utils, "send_mail", side_effect=send_mail),
            self.assertLogs("waldur_core.core.utils", level="ERROR"),
        ):
            sent = deliver([self.alice, self.bob])

        self.assertEqual(sent, ["bob@example.com"])
        failed = NotificationDelivery.objects.get(user=self.alice)
        self.assertEqual(failed.status, Status.FAILED)
        self.assertIsNone(failed.email_log)
        self.assertEqual(failed.message_id, "")
        self.assertEqual(failed.subject, "Your order")
        self.assertEqual(
            NotificationDelivery.objects.get(user=self.bob).status, Status.SENT
        )

    def test_an_unreachable_mail_server_records_everyone_as_failed(self):
        connection = mock.Mock()
        connection.open.side_effect = OSError("relay down")

        with (
            mock.patch.object(utils, "get_connection", return_value=connection),
            self.assertRaises(OSError),
        ):
            deliver([self.alice, self.bob])

        self.assertEqual(
            sorted(NotificationDelivery.objects.values_list("status", flat=True)),
            [Status.FAILED, Status.FAILED],
        )

    def test_a_disabled_notification_is_rendered_once_recorded_and_not_sent(self):
        self.notification.enabled = False
        self.notification.save()

        with mock.patch.object(
            utils, "render_mail", return_value=RENDERED
        ) as render_mail:
            sent = utils.broadcast_mail(
                "app", "event", {}, [self.alice, self.bob, "c@example.com"]
            )

        self.assertEqual(sent, [])
        self.assertEqual(mail.outbox, [])
        self.assertFalse(EmailLog.objects.exists())
        render_mail.assert_called_once()
        rows = NotificationDelivery.objects.order_by("id")
        self.assertEqual([row.status for row in rows], [Status.DISABLED] * 3)
        self.assertEqual([row.user for row in rows], [self.alice, self.bob, None])
        self.assertEqual(rows[0].subject, "Your order")

    def test_a_disabled_notification_that_cannot_render_records_nothing(self):
        self.notification.enabled = False
        self.notification.save()

        with (
            mock.patch.object(utils, "render_mail", side_effect=ValueError("bad")),
            self.assertLogs("waldur_core.core.utils", level="WARNING"),
        ):
            self.assertEqual(utils.broadcast_mail("app", "event", {}, [self.alice]), [])

        self.assertFalse(NotificationDelivery.objects.exists())

    def test_an_unregistered_notification_is_neither_rendered_nor_recorded(self):
        with (
            mock.patch.object(utils, "render_mail") as render_mail,
            self.assertLogs("waldur_core.core.utils", level="WARNING"),
        ):
            utils.broadcast_mail("app", "unknown", {}, [self.alice])

        render_mail.assert_not_called()
        self.assertFalse(NotificationDelivery.objects.exists())

    def test_a_single_message_records_everyone_in_to_and_cc_against_one_log(self):
        sent = deliver(
            [self.alice, "x@example.com"],
            cc=[self.bob, "ALICE@example.com"],
        )

        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["alice@example.com", "x@example.com"])
        self.assertEqual(mail.outbox[0].cc, ["bob@example.com"])
        self.assertEqual(
            sent, ["alice@example.com", "x@example.com", "bob@example.com"]
        )
        rows = NotificationDelivery.objects.order_by("id")
        self.assertEqual([row.user for row in rows], [self.alice, None, self.bob])
        log = EmailLog.objects.get()
        self.assertEqual({row.email_log for row in rows}, {log})
        self.assertEqual({row.status for row in rows}, {Status.SENT})

    def test_a_failed_single_message_records_everyone_as_failed(self):
        with (
            mock.patch.object(utils, "send_mail", side_effect=OSError("down")),
            self.assertLogs("waldur_core.core.utils", level="ERROR"),
        ):
            sent = deliver([self.alice, self.bob], single_message=True)

        self.assertEqual(sent, [])
        self.assertEqual(
            list(NotificationDelivery.objects.values_list("status", flat=True)),
            [Status.FAILED, Status.FAILED],
        )

    def test_a_secret_is_not_kept_in_any_body_or_the_subject(self):
        link = "https://portal.example.com/invitation/0123456789abcdef/?a=1&b=2"
        rendered = (
            f"Join at {link}",
            f"Open {link} to accept.",
            '<a href="https://portal.example.com/invitation/0123456789abcdef/'
            '?a=1&amp;b=2">accept</a>',
        )

        with mock.patch.object(utils, "notification_secrets", return_value=[link]):
            deliver([self.alice], rendered=rendered)

        # The mail itself still carries the link.
        self.assertIn(link, mail.outbox[0].body)
        row = NotificationDelivery.objects.get()
        for stored in (row.subject, row.body_text, row.body_html):
            self.assertNotIn("0123456789abcdef", stored)
            self.assertIn(utils.REDACTED, stored)


class MyNotificationsTest(test.APITestCase):
    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = self.fixture.admin
        self.other = structure_factories.UserFactory()

    def make(self, user, **kwargs):
        defaults = {
            "email": user.email if user else "x@example.com",
            "notification_key": "app.event",
            "subject": "Subject",
            "body_text": "Text",
            "body_html": "<p>Html</p>",
            "status": Status.SENT,
        }
        defaults.update(kwargs)
        return NotificationDelivery.objects.create(user=user, **defaults)

    def test_the_list_shows_only_the_callers_own_rows_newest_first(self):
        older = self.make(self.user)
        newer = self.make(self.user)
        self.make(self.other)
        self.make(None)

        self.client.force_authenticate(self.user)
        response = self.client.get(MY_NOTIFICATIONS)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            [row["uuid"] for row in response.data], [newer.uuid.hex, older.uuid.hex]
        )

    def test_anonymous_callers_are_refused(self):
        response = self.client.get(MY_NOTIFICATIONS)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_filters(self):
        seen = self.make(self.user, seen_at=timezone.now(), notification_key="a.b")
        unseen = self.make(self.user, status=Status.DISABLED)
        old = self.make(self.user)
        NotificationDelivery.objects.filter(pk=old.pk).update(
            created=timezone.now() - datetime.timedelta(days=10)
        )
        self.client.force_authenticate(self.user)

        def uuids(**params):
            response = self.client.get(MY_NOTIFICATIONS, params)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            return {row["uuid"] for row in response.data}

        self.assertEqual(uuids(notification_key="a.b"), {seen.uuid.hex})
        self.assertEqual(uuids(status="disabled"), {unseen.uuid.hex})
        self.assertEqual(uuids(unseen="true"), {unseen.uuid.hex, old.uuid.hex})
        self.assertEqual(uuids(unseen="false"), {seen.uuid.hex})
        cutoff = int((timezone.now() - datetime.timedelta(days=1)).timestamp())
        self.assertEqual(uuids(created_from=cutoff), {seen.uuid.hex, unseen.uuid.hex})
        self.assertEqual(uuids(created_to=cutoff), {old.uuid.hex})

    def test_the_html_body_is_sanitised_on_output(self):
        self.make(
            self.user,
            body_html='<p onclick="x()">Hi</p><script>alert(1)</script>'
            '<a href="javascript:alert(1)">x</a>',
        )
        self.client.force_authenticate(self.user)

        body = self.client.get(MY_NOTIFICATIONS).data[0]["body_html"]

        self.assertIn("Hi", body)
        self.assertNotIn("script", body)
        self.assertNotIn("onclick", body)
        self.assertNotIn("javascript", body)

    def test_the_scope_is_shown_only_where_the_caller_may_see_it(self):
        owner = self.fixture.owner
        visible = self.make(owner, scope=self.fixture.customer)
        hidden = self.make(owner, scope=structure_factories.CustomerFactory())
        self.client.force_authenticate(owner)

        rows = {row["uuid"]: row for row in self.client.get(MY_NOTIFICATIONS).data}

        self.assertEqual(rows[visible.uuid.hex]["scope_type"], "structure.customer")
        self.assertEqual(
            rows[visible.uuid.hex]["scope_uuid"], self.fixture.customer.uuid.hex
        )
        self.assertIsNone(rows[hidden.uuid.hex]["scope_type"])
        self.assertIsNone(rows[hidden.uuid.hex]["scope_uuid"])

    def test_a_project_scope_is_shown_only_to_who_may_see_the_project(self):
        visible = self.make(self.user, scope=self.fixture.project)
        foreign = self.make(self.user, scope=structure_factories.ProjectFactory())

        self.client.force_authenticate(self.user)
        rows = {row["uuid"]: row for row in self.client.get(MY_NOTIFICATIONS).data}
        self.assertEqual(rows[visible.uuid.hex]["scope_type"], "structure.project")
        self.assertEqual(
            rows[visible.uuid.hex]["scope_uuid"], self.fixture.project.uuid.hex
        )
        self.assertIsNone(rows[foreign.uuid.hex]["scope_type"])
        self.assertIsNone(rows[foreign.uuid.hex]["scope_uuid"])

    def test_a_scope_of_a_model_not_listed_is_never_shown(self):
        # The account is the caller's own, but its model is not one whose
        # rule has been checked for notification scopes.
        row = self.make(self.user, scope=self.user)
        self.client.force_authenticate(self.user)

        [data] = self.client.get(MY_NOTIFICATIONS).data

        self.assertEqual(data["uuid"], row.uuid.hex)
        self.assertIsNone(data["scope_type"])
        self.assertIsNone(data["scope_uuid"])

    def test_a_failing_rule_hides_its_scopes_not_the_list(self):
        owner = self.fixture.owner
        self.make(owner, scope=self.fixture.customer)
        self.client.force_authenticate(owner)

        with mock.patch.object(
            Customer, "get_permitted_objects", side_effect=RuntimeError
        ):
            response = self.client.get(MY_NOTIFICATIONS)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(response.data[0]["scope_uuid"])

    def test_one_record_resolves_its_scope_once(self):
        owner = self.fixture.owner
        row = self.make(owner, scope=self.fixture.customer)
        self.client.force_authenticate(owner)

        with mock.patch.object(
            serializers, "visible_scopes", wraps=serializers.visible_scopes
        ) as resolve:
            data = self.client.get(f"{MY_NOTIFICATIONS}{row.uuid.hex}/").data

        self.assertEqual(data["scope_uuid"], self.fixture.customer.uuid.hex)
        self.assertEqual(resolve.call_count, 1)

    def test_mark_seen_sets_seen_at_once(self):
        row = self.make(self.user)
        self.client.force_authenticate(self.user)
        url = f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/"

        response = self.client.post(url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        row.refresh_from_db()
        first = row.seen_at
        self.assertIsNotNone(first)
        self.assertEqual(response.data["seen_at"], first)

        self.client.post(url)
        row.refresh_from_db()
        self.assertEqual(row.seen_at, first)

    def test_another_users_row_is_not_found(self):
        row = self.make(self.other)
        self.client.force_authenticate(self.user)

        for response in (
            self.client.get(f"{MY_NOTIFICATIONS}{row.uuid.hex}/"),
            self.client.post(f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/"),
        ):
            self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        row.refresh_from_db()
        self.assertIsNone(row.seen_at)

    def test_mark_all_seen_marks_every_own_row_and_the_visit(self):
        mine = [self.make(self.user), self.make(self.user)]
        theirs = self.make(self.other)
        self.client.force_authenticate(self.user)

        response = self.client.post(f"{MY_NOTIFICATIONS}mark_all_seen/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"unseen": 0, "new_since_last_visit": 0})
        for row in mine:
            row.refresh_from_db()
            self.assertIsNotNone(row.seen_at)
        theirs.refresh_from_db()
        self.assertIsNone(theirs.seen_at)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.notifications_seen_at)

    def test_visit_marks_the_list_visited_and_leaves_rows_unseen(self):
        row = self.make(self.user)
        self.client.force_authenticate(self.user)

        response = self.client.post(f"{MY_NOTIFICATIONS}visit/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"unseen": 1, "new_since_last_visit": 0})
        row.refresh_from_db()
        self.assertIsNone(row.seen_at)
        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.notifications_seen_at)

    def test_summary_counts_unseen_and_new_since_the_last_visit(self):
        self.make(self.user, seen_at=timezone.now())
        self.make(self.user)
        self.make(self.other)
        User.objects.filter(pk=self.user.pk).update(
            notifications_seen_at=timezone.now()
        )
        self.make(self.user)
        self.user.refresh_from_db()
        self.client.force_authenticate(self.user)

        response = self.client.get(f"{MY_NOTIFICATIONS}summary/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"unseen": 2, "new_since_last_visit": 1})

    def test_summary_without_a_visit_counts_every_row_as_new(self):
        self.make(self.user, seen_at=timezone.now())
        self.make(self.user)
        self.client.force_authenticate(self.user)

        response = self.client.get(f"{MY_NOTIFICATIONS}summary/")

        self.assertEqual(response.data, {"unseen": 1, "new_since_last_visit": 2})

    def test_summary_costs_the_same_queries_whatever_the_row_count(self):
        self.client.force_authenticate(self.user)
        url = f"{MY_NOTIFICATIONS}summary/"
        self.make(self.user)
        self.client.get(url)  # warm caches

        with CaptureQueriesContext(connection) as few:
            self.client.get(url)
        for _ in range(25):
            self.make(self.user)
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(url)

        self.assertEqual(response.data["unseen"], 26)
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))
        counts = [
            query["sql"]
            for query in many.captured_queries
            if "logging_notificationdelivery" in query["sql"]
        ]
        self.assertEqual(len(counts), 2)

    def test_the_list_costs_the_same_queries_whatever_the_row_count(self):
        self.client.force_authenticate(self.user)
        self.make(self.user, scope=self.fixture.project)
        self.client.get(MY_NOTIFICATIONS)  # warm caches

        with CaptureQueriesContext(connection) as few:
            self.client.get(MY_NOTIFICATIONS)
        for _ in range(8):
            self.make(self.user, scope=self.fixture.project)
        with CaptureQueriesContext(connection) as many:
            self.client.get(MY_NOTIFICATIONS)

        self.assertEqual(len(few.captured_queries), len(many.captured_queries))


@override_config(PAT_ENABLED=True)
class BoundTokenTest(test.APITestCase):
    """The records are read through the user, so a token bound to some
    organizations or projects is refused them."""

    def setUp(self):
        self.fixture = structure_fixtures.ProjectFixture()
        self.user = self.fixture.admin
        self.user.can_use_personal_access_tokens = True
        self.user.save(update_fields=["can_use_personal_access_tokens"])
        NotificationDelivery.objects.create(
            user=self.user,
            email=self.user.email,
            notification_key="app.event",
            status=Status.SENT,
        )

    def authenticate(self, bindings):
        pat = _create_pat(self.user, [PermissionEnum.LIST_PROJECTS.value], bindings)
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

    def test_a_bound_token_is_refused(self):
        self.authenticate([self.fixture.customer])

        for method, url in (
            ("get", MY_NOTIFICATIONS),
            ("get", f"{MY_NOTIFICATIONS}summary/"),
            ("post", f"{MY_NOTIFICATIONS}mark_all_seen/"),
        ):
            with self.subTest(url=url):
                response = getattr(self.client, method)(url)
                self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_a_token_without_bindings_reads_them(self):
        self.authenticate([])

        response = self.client.get(MY_NOTIFICATIONS)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)


class NotificationDeliveriesForStaffTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        self.other = structure_factories.UserFactory()
        self.row = NotificationDelivery.objects.create(
            user=self.user,
            email=self.user.email,
            notification_key="app.event",
            status=Status.FAILED,
        )
        NotificationDelivery.objects.create(
            user=self.other,
            email=self.other.email,
            notification_key="app.event",
            status=Status.SENT,
        )

    def test_staff_and_support_read_any_users_rows(self):
        for reader in (
            structure_factories.UserFactory(is_staff=True),
            structure_factories.UserFactory(is_support=True),
        ):
            self.client.force_authenticate(reader)
            response = self.client.get(DELIVERIES, {"user_uuid": self.user.uuid.hex})
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(
                [row["uuid"] for row in response.data], [self.row.uuid.hex]
            )
            self.assertEqual(response.data[0]["user_uuid"], self.user.uuid)
            self.assertEqual(response.data[0]["status"], "failed")

    def test_nobody_else_reads_them(self):
        self.client.force_authenticate(self.user)
        response = self.client.get(DELIVERIES)
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_the_rows_cannot_be_changed_there(self):
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))
        response = self.client.delete(f"{DELIVERIES}{self.row.uuid.hex}/")
        self.assertEqual(response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED)


class NotificationRetentionTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()

    def make(self, age_days, user=None):
        row = NotificationDelivery.objects.create(
            user=user or self.user,
            email="x@example.com",
            notification_key="app.event",
            status=Status.SENT,
        )
        NotificationDelivery.objects.filter(pk=row.pk).update(
            created=timezone.now() - datetime.timedelta(days=age_days)
        )
        return row

    def test_the_default_is_a_year(self):
        self.assertEqual(WaldurCore().NOTIFICATION_DELIVERY_RETENTION_DAYS, 365)
        self.assertEqual(
            settings.WALDUR_CORE["NOTIFICATION_DELIVERY_RETENTION_DAYS"], 365
        )

    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=30)
    def test_rows_older_than_the_period_are_deleted_in_batches(self):
        for _ in range(5):
            self.make(age_days=31)
        kept = self.make(age_days=29)

        deleted = tasks.delete_expired_notification_deliveries(batch_size=2)

        self.assertEqual(deleted, 5)
        self.assertEqual(list(NotificationDelivery.objects.all()), [kept])

    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=0)
    def test_zero_keeps_every_row(self):
        self.make(age_days=3650)

        self.assertEqual(tasks.delete_expired_notification_deliveries(), 0)
        self.assertEqual(NotificationDelivery.objects.count(), 1)

    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=10**6)
    def test_a_period_past_year_one_deletes_nothing(self):
        self.make(age_days=3650)

        with self.assertLogs(tasks.logger, "WARNING"):
            self.assertEqual(tasks.delete_expired_notification_deliveries(), 0)
        self.assertEqual(NotificationDelivery.objects.count(), 1)

    def test_a_deleted_users_rows_go_with_them(self):
        self.make(age_days=0)
        address_only = NotificationDelivery.objects.create(
            email="x@example.com", notification_key="app.event", status=Status.SENT
        )

        self.user.delete()

        self.assertEqual(list(NotificationDelivery.objects.all()), [address_only])

    def test_the_setting_is_neither_editable_at_runtime_nor_public(self):
        self.assertNotIn(
            "NOTIFICATION_DELIVERY_RETENTION_DAYS", settings.CONSTANCE_CONFIG
        )
        response = self.client.get("/api/configuration/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertNotIn(
            "NOTIFICATION_DELIVERY_RETENTION_DAYS",
            response.data.get("WALDUR_CORE", {}),
        )


class NotificationRetentionScheduleTest(SimpleTestCase):
    def test_task_is_scheduled_and_listed_by_print_scheduled_jobs(self):
        entry = settings.CELERY_BEAT_SCHEDULE["delete-expired-notification-deliveries"]
        self.assertEqual(
            entry["task"],
            "waldur_core.logging.delete_expired_notification_deliveries",
        )

        out = StringIO()
        call_command("print_scheduled_jobs", stdout=out)

        self.assertIn(
            "waldur_core.logging.delete_expired_notification_deliveries",
            out.getvalue(),
        )


CONTAINER_SETTINGS = (
    Path(__file__).resolve().parents[4] / "docker/rootfs/etc/waldur/settings.py"
)

PROBE = textwrap.dedent(
    """
    import runpy, sys
    settings = runpy.run_path(sys.argv[1])
    print(settings["WALDUR_CORE"]["NOTIFICATION_DELIVERY_RETENTION_DAYS"])
    """
)

ENV_VAR = "WALDUR_NOTIFICATION_DELIVERY_RETENTION_DAYS"


@unittest.skipUnless(CONTAINER_SETTINGS.exists(), "container settings not available")
class ContainerNotificationRetentionSettingTest(SimpleTestCase):
    """The image reads the period from WALDUR_NOTIFICATION_DELIVERY_RETENTION_DAYS."""

    def compose(self, value):
        environ = {**os.environ, "GLOBAL_SECRET_KEY": "test"}
        environ.pop(ENV_VAR, None)
        if value is not None:
            environ[ENV_VAR] = value
        with tempfile.TemporaryDirectory() as conf_dir:
            environ["WALDUR_BASE_CONFIG_DIR"] = conf_dir
            return subprocess.run(
                [sys.executable, "-c", PROBE, str(CONTAINER_SETTINGS)],
                env=environ,
                capture_output=True,
                text=True,
                timeout=300,
            )

    def retention_days(self, value):
        result = self.compose(value)
        self.assertEqual(result.returncode, 0, result.stderr)
        return int(result.stdout.strip().splitlines()[-1])

    def test_unset_keeps_the_default(self):
        self.assertEqual(self.retention_days(None), 365)

    def test_the_environment_variable_sets_the_period(self):
        self.assertEqual(self.retention_days("90"), 90)
        self.assertEqual(self.retention_days("0"), 0)

    def test_a_bad_value_stops_startup(self):
        for value in ("a year", "36501"):
            result = self.compose(value)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(ENV_VAR, result.stderr)
