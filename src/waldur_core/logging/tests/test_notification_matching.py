"""Notifications matched to a user by address (waldur/waldur-mastermind#1646):
the deployment setting, the date the address was taken, and the matched rows
in ``/api/my-notifications/``."""

import importlib
from datetime import timedelta
from unittest import mock

import reversion
from django.apps import apps
from django.db import connection
from django.db.models.signals import pre_save
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status, test
from reversion.models import Version

from waldur_core.configuration import config, registry
from waldur_core.configuration.models import Setting, Source
from waldur_core.configuration.testing import override_config
from waldur_core.configuration.tests.utils import logged_setting_changes
from waldur_core.core import hooks as core_hooks
from waldur_core.core import utils as core_utils
from waldur_core.core.enums import ReauthenticationAction
from waldur_core.core.models import ChangeEmailRequest, User
from waldur_core.core.tests.helpers import (
    override_waldur_core_settings,
    present,
    reauthenticated,
    versions_of,
)
from waldur_core.logging.models import (
    EmailLog,
    MatchedNotificationSeen,
    NotificationDelivery,
)
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.tests.test_pat_list_filtering import (
    _auth_header,
    _create_pat,
)
from waldur_core.structure.tests import factories as structure_factories
from waldur_core.structure.tests import fixtures as structure_fixtures

MY_NOTIFICATIONS = "/api/my-notifications/"
OVERRIDE_SETTINGS = "/api/override-settings/"
KEY = "NOTIFICATIONS_MATCH_BY_ADDRESS"
ADDRESS = "alice@example.com"

MATCHING_ON = override_config(NOTIFICATIONS_MATCH_BY_ADDRESS=True)

redact_migration = importlib.import_module(
    "waldur_core.logging.migrations.0034_redact_email_log_secrets"
)
backfill_migration = importlib.import_module(
    "waldur_core.logging.migrations.0037_backfill_emaillog_matching_columns"
)
email_changed_at_migration = importlib.import_module(
    "waldur_core.core.migrations.0066_backfill_email_changed_at"
)


class FakeSchemaEditor:
    connection = connection


def user_url(user, action=None):
    return structure_factories.UserFactory.get_url(user, action)


def ago(**kwargs):
    return timezone.now() - timedelta(**kwargs)


def make_delivery(email=ADDRESS, user=None, **kwargs):
    defaults = {
        "notification_key": "app.event",
        "subject": "Subject",
        "body_text": "Text",
        "body_html": "<p>Html</p>",
        "status": NotificationDelivery.Status.SENT,
    }
    defaults.update(kwargs)
    created = defaults.pop("created", None)
    row = NotificationDelivery.objects.create(user=user, email=email, **defaults)
    if created is not None:
        NotificationDelivery.objects.filter(pk=row.pk).update(created=created)
        row.refresh_from_db()
    return row


def make_log(emails=(ADDRESS,), subject="Old mail", body="Body", sent_at=None):
    log = EmailLog.objects.create(subject=subject, body=body, emails=list(emails))
    if sent_at is not None:
        EmailLog.objects.filter(pk=log.pk).update(sent_at=sent_at)
        log.refresh_from_db()
    return log


def make_seen(user, **target):
    return MatchedNotificationSeen.objects.create(
        user=user, seen_at=timezone.now(), **target
    )


def listed_uuids(client):
    response = client.get(MY_NOTIFICATIONS)
    assert response.status_code == status.HTTP_200_OK, response.data
    return [row["uuid"] for row in response.data]


class MatchingSettingTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(
            email=ADDRESS, agreement_date=timezone.now()
        )
        User.objects.filter(pk=self.user.pk).update(date_joined=ago(days=30))
        self.user.refresh_from_db()
        self.staff = structure_factories.UserFactory(is_staff=True)

    def write_setting(self, value):
        self.client.force_authenticate(self.staff)
        response = self.client.post(OVERRIDE_SETTINGS, {KEY: value}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.client.force_authenticate(self.user)

    def test_it_is_off_by_default_and_a_notifications_setting(self):
        self.assertIs(registry.default(KEY), False)
        self.assertIs(config.NOTIFICATIONS_MATCH_BY_ADDRESS, False)
        self.assertIn(KEY, registry.fieldsets()["Notifications"])

    def test_with_it_off_no_row_by_address_appears_and_nothing_is_merged(self):
        own = make_delivery(user=self.user)
        make_delivery()
        make_log()
        self.client.force_authenticate(self.user)

        with CaptureQueriesContext(connection) as queries:
            uuids = listed_uuids(self.client)

        self.assertEqual(uuids, [own.uuid.hex])
        self.assertFalse(
            any("UNION" in query["sql"] for query in queries.captured_queries)
        )
        self.assertFalse(
            any(
                "logging_emaillog" in query["sql"] for query in queries.captured_queries
            )
        )
        self.assertEqual(
            self.client.get(f"{MY_NOTIFICATIONS}summary/").data,
            {"unseen": 1, "new_since_last_visit": 1},
        )

    def test_the_user_has_no_switch(self):
        make_log()
        self.client.force_authenticate(self.user)

        me = self.client.get("/api/users/me/")
        response = self.client.patch(
            user_url(self.user), {"notifications_match_by_address": True}
        )

        self.assertEqual(me.status_code, status.HTTP_200_OK)
        self.assertNotIn("notifications_match_by_address", me.data)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn("notifications_match_by_address", response.data)
        self.assertEqual(listed_uuids(self.client), [])

        with MATCHING_ON:
            self.client.patch(
                user_url(self.user), {"notifications_match_by_address": False}
            )
            self.assertEqual(len(listed_uuids(self.client)), 1)

    def test_turning_it_on_through_the_api_shows_the_rows(self):
        log = make_log()

        self.write_setting(True)

        self.assertEqual(listed_uuids(self.client), [log.uuid.hex])

    def test_a_change_is_logged_with_the_staff_user(self):
        with logged_setting_changes() as records:
            self.write_setting(True)

        [record] = [record for record in records if record.setting_key == KEY]
        self.assertEqual(record.setting_source, Source.API)
        self.assertEqual(record.user_uuid, self.staff.uuid.hex)

    def test_turning_it_off_deletes_every_read_state(self):
        self.write_setting(True)
        log = make_log()
        record = make_delivery()
        for row in (log, record):
            response = self.client.post(f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
        other = structure_factories.UserFactory(email="bob@example.com")
        make_seen(other, email_log=make_log(emails=["bob@example.com"]))
        self.assertEqual(MatchedNotificationSeen.objects.count(), 3)

        self.write_setting(True)
        self.assertEqual(MatchedNotificationSeen.objects.count(), 3)

        self.write_setting(False)
        self.assertFalse(MatchedNotificationSeen.objects.exists())

        self.write_setting(True)
        self.assertEqual(
            {
                row["uuid"]: row["seen_at"]
                for row in self.client.get(MY_NOTIFICATIONS).data
            },
            {log.uuid.hex: None, record.uuid.hex: None},
        )

    def test_a_write_from_the_deployment_turning_it_off_deletes_read_state(self):
        Setting.objects.set(KEY, True, source=Source.DEPLOYMENT)
        make_seen(self.user, email_log=make_log())

        Setting.objects.set(KEY, False, source=Source.DEPLOYMENT)

        self.assertFalse(MatchedNotificationSeen.objects.exists())

    def test_an_override_ending_deletes_read_state(self):
        with MATCHING_ON:
            make_seen(self.user, email_log=make_log())
            with override_config(NOTIFICATIONS_MATCH_BY_ADDRESS=True):
                pass
            # Still on: the outer override.
            self.assertTrue(MatchedNotificationSeen.objects.exists())

        self.assertFalse(MatchedNotificationSeen.objects.exists())


@MATCHING_ON
class EmailChangeTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(
            email=ADDRESS, agreement_date=timezone.now()
        )
        make_seen(self.user, email_log=make_log())

    def assert_dated_now(self, user):
        user.refresh_from_db()
        self.assertIsNotNone(user.email_changed_at)
        self.assertGreater(user.email_changed_at, ago(minutes=1))
        self.assertFalse(MatchedNotificationSeen.objects.filter(user=user).exists())

    def test_confirming_a_change_dates_it_and_forgets_reads(self):
        # confirm_email saves with update_fields that leave the date out.
        request = ChangeEmailRequest.objects.create(
            user=self.user, email="new@example.com"
        )
        self.client.force_authenticate(self.user)

        response = self.client.post(
            structure_factories.UserFactory.get_list_url("confirm_email"),
            {"code": request.uuid.hex},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assert_dated_now(self.user)

    def test_staff_editing_the_email_dates_it(self):
        staff = structure_factories.UserFactory(is_staff=True)
        self.client.force_authenticate(staff)

        response = self.client.patch(
            user_url(self.user),
            {"email": "staff-set@example.com"},
            **reauthenticated(staff, ReauthenticationAction.CHANGE_EMAIL),
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_dated_now(self.user)

    def test_any_save_that_changes_the_email_dates_it(self):
        self.user.email = "synced@example.com"
        self.user.save(update_fields=["email"])

        self.assert_dated_now(self.user)

    def test_a_change_of_case_alone_is_no_change(self):
        self.user.email = ADDRESS.upper()
        self.user.save()

        self.user.refresh_from_db()
        self.assertIsNone(self.user.email_changed_at)
        self.assertTrue(MatchedNotificationSeen.objects.exists())

    def test_another_account_taking_the_address_dates_the_holder(self):
        other = structure_factories.UserFactory(email="bob@example.com")

        other.email = ADDRESS.upper()
        other.save()

        self.assert_dated_now(self.user)

    def test_a_new_account_with_the_address_dates_the_holder(self):
        structure_factories.UserFactory(email=ADDRESS)

        self.assert_dated_now(self.user)

    def test_another_account_leaving_the_address_dates_the_holder(self):
        # Got the address without a save, so nothing dated the holder then.
        other = structure_factories.UserFactory(email="bob@example.com")
        User.objects.filter(pk=other.pk).update(email=ADDRESS)
        other.refresh_from_db()

        other.email = "bob@example.com"
        other.save()

        self.assert_dated_now(self.user)

    def test_an_inactive_holder_is_dated_too(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        structure_factories.UserFactory(email=ADDRESS)

        self.assert_dated_now(self.user)


class SecretMarkersTest(test.APITestCase):
    def test_the_link_paths_are_those_the_log_was_cleaned_of(self):
        self.assertEqual(
            set(core_utils.SECRET_LINK_PATHS), set(redact_migration.SECRET_PATHS)
        )
        self.assertEqual(
            set(core_utils.SECRET_MARKERS) - {core_utils.REDACTED},
            set(redact_migration.MARKERS),
        )


@MATCHING_ON
class MatchedNotificationsTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=self.user.pk).update(date_joined=ago(days=30))
        self.user.refresh_from_db()
        self.client.force_authenticate(self.user)

    def listed(self, **params):
        response = self.client.get(MY_NOTIFICATIONS, params)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response

    def uuids(self, **params):
        return [row["uuid"] for row in self.listed(**params).data]

    def test_with_the_setting_off_no_row_by_address_appears(self):
        record = make_delivery()
        log = make_log()

        with override_config(NOTIFICATIONS_MATCH_BY_ADDRESS=False):
            self.assertEqual(self.uuids(), [])
            self.assertEqual(
                self.client.get(f"{MY_NOTIFICATIONS}summary/").data,
                {"unseen": 0, "new_since_last_visit": 0},
            )
            for row in (record, log):
                for response in (
                    self.client.get(f"{MY_NOTIFICATIONS}{row.uuid.hex}/"),
                    self.client.post(f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/"),
                ):
                    self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
            self.client.post(f"{MY_NOTIFICATIONS}mark_all_seen/")
        self.assertFalse(MatchedNotificationSeen.objects.exists())

    def test_rows_sent_to_the_address_since_it_was_taken_appear_marked(self):
        own = make_delivery(user=self.user, created=ago(days=3))
        record = make_delivery(email=ADDRESS.upper(), created=ago(days=2))
        log = make_log(sent_at=ago(days=1))

        rows = self.listed().data

        self.assertEqual(
            [row["uuid"] for row in rows],
            [log.uuid.hex, record.uuid.hex, own.uuid.hex],
        )
        self.assertEqual(
            [(row["source"], row["matched_by_address"]) for row in rows],
            [("email_log", True), ("record", True), ("record", False)],
        )
        self.assertEqual(rows[0]["subject"], "Old mail")
        self.assertEqual(rows[0]["body_text"], "Body")
        self.assertEqual(rows[0]["notification_key"], "")
        self.assertIsNone(rows[0]["seen_at"])

    def test_rows_sent_before_the_user_joined_do_not_appear(self):
        make_delivery(created=ago(days=31))
        make_log(sent_at=ago(days=31))

        self.assertEqual(self.uuids(), [])

    def test_rows_sent_before_the_address_was_taken_do_not_appear(self):
        make_delivery(created=ago(days=10))
        make_log(sent_at=ago(days=10))
        recent = make_delivery(created=ago(days=1))
        User.objects.filter(pk=self.user.pk).update(email_changed_at=ago(days=5))
        self.user.refresh_from_db()

        self.assertEqual(self.uuids(), [recent.uuid.hex])

    def test_an_address_two_accounts_have_matches_nothing_for_either(self):
        make_delivery()
        make_log()
        # Without a save, which would date this user.
        twin = structure_factories.UserFactory(email="twin@example.com")
        User.objects.filter(pk=twin.pk).update(
            email=ADDRESS.upper(), email_changed_for=ADDRESS
        )
        twin.refresh_from_db()

        for user in (self.user, twin):
            self.client.force_authenticate(user)
            self.assertEqual(self.uuids(), [])
            self.assertEqual(
                self.client.get(f"{MY_NOTIFICATIONS}summary/").data["unseen"], 0
            )

    def test_an_inactive_account_with_the_address_matches_nothing(self):
        make_log()
        twin = structure_factories.UserFactory(email="twin@example.com")
        User.objects.filter(pk=twin.pk).update(email=ADDRESS, is_active=False)

        self.assertEqual(self.uuids(), [])

    def test_an_address_with_spaces_around_it_matches_nothing(self):
        # Another account's " alice@" leaving would not date this one, which
        # compares as stored.
        make_log()
        make_delivery()
        User.objects.filter(pk=self.user.pk).update(
            email=f" {ADDRESS} ", email_changed_for=ADDRESS
        )
        self.user.refresh_from_db()

        self.assertEqual(self.uuids(), [])

    def test_another_users_records_never_match(self):
        other = structure_factories.UserFactory(email="bob@example.com")
        make_delivery(email=ADDRESS, user=other)

        self.assertEqual(self.uuids(), [])

    def test_a_sensitive_notification_never_matches(self):
        make_delivery(notification_key="users.invitation_created")
        plain = make_delivery(notification_key="app.event")
        registry_ = {
            "users": [{"path": "invitation_created", "sensitive": True}],
            "app": [{"path": "event", "sensitive": False}],
        }

        with mock.patch.object(core_hooks, "get_notifications", return_value=registry_):
            self.assertEqual(self.uuids(), [plain.uuid.hex])

    def test_a_log_row_with_a_removed_or_secret_bearing_part_never_matches(self):
        make_log(body=f"Your link: {core_utils.REDACTED}")
        make_log(subject=f"Code {core_utils.REDACTED}")
        make_log(body="Open https://portal.example.com/invitation/abc/")
        make_log(body="Your password is hunter22")
        plain = make_log(body="Your order is done")

        self.assertEqual(self.uuids(), [plain.uuid.hex])

    def test_a_record_the_mailbox_never_received_never_matches(self):
        for status_ in (
            NotificationDelivery.Status.FAILED,
            NotificationDelivery.Status.DISABLED,
            NotificationDelivery.Status.OPTED_OUT,
        ):
            make_delivery(status=status_, subject=f"Not sent: {status_}")
        sent = make_delivery()

        self.assertEqual(self.uuids(), [sent.uuid.hex])
        self.assertEqual(self.uuids(status="failed"), [])

    def test_a_log_row_with_records_is_listed_through_them(self):
        log = make_log()
        record = make_delivery(email_log=log)

        self.assertEqual(self.uuids(), [record.uuid.hex])

    def test_other_recipients_are_never_shown(self):
        make_log(emails=["carol@example.com", ADDRESS.upper(), "dave@example.com"])

        response = self.listed()

        [row] = response.data
        self.assertEqual(row["email"], ADDRESS)
        self.assertNotIn("carol@", str(response.data))
        self.assertNotIn("dave@", str(response.data))
        detail = self.client.get(row["url"])
        self.assertEqual(detail.status_code, status.HTTP_200_OK)
        self.assertNotIn("carol@", str(detail.data))

    def test_a_log_row_to_someone_else_does_not_match(self):
        make_log(emails=["xalice@example.com", "alice@example.co"])

        self.assertEqual(self.uuids(), [])

    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=7)
    def test_log_rows_older_than_the_retention_period_do_not_appear(self):
        make_log(sent_at=ago(days=8))
        recent = make_log(sent_at=ago(days=6))

        self.assertEqual(self.uuids(), [recent.uuid.hex])

    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=0)
    def test_no_retention_period_keeps_every_log_row_since_joining(self):
        old = make_log(sent_at=ago(days=29))

        self.assertEqual(self.uuids(), [old.uuid.hex])

    def test_pagination_runs_across_both_sources(self):
        rows = []
        for days in range(6, 0, -1):
            if days % 2:
                rows.append(make_log(sent_at=ago(days=days)))
            else:
                rows.append(make_delivery(created=ago(days=days)))
        newest_first = [row.uuid.hex for row in reversed(rows)]

        first = self.listed(page_size=4)
        second = self.listed(page_size=4, page=2)

        self.assertEqual(first["X-Result-Count"], "6")
        self.assertEqual(
            [row["uuid"] for row in first.data + second.data], newest_first
        )

    def test_filters_apply_to_matched_rows(self):
        record = make_delivery(notification_key="app.other", created=ago(days=2))
        log = make_log(sent_at=ago(days=1))
        failed = make_delivery(
            user=self.user, status=NotificationDelivery.Status.FAILED
        )
        make_seen(self.user, delivery=record)
        cutoff = int(ago(hours=36).timestamp())

        self.assertEqual(self.uuids(notification_key="app.other"), [record.uuid.hex])
        self.assertEqual(
            set(self.uuids(status="sent")), {record.uuid.hex, log.uuid.hex}
        )
        self.assertEqual(self.uuids(status="failed"), [failed.uuid.hex])
        self.assertEqual(self.uuids(unseen="false"), [record.uuid.hex])
        self.assertEqual(
            set(self.uuids(unseen="true")), {log.uuid.hex, failed.uuid.hex}
        )
        self.assertEqual(
            set(self.uuids(created_from=cutoff)), {log.uuid.hex, failed.uuid.hex}
        )
        self.assertEqual(self.uuids(created_to=cutoff), [record.uuid.hex])

    def test_mark_seen_keeps_the_first_opening_on_the_join_table(self):
        record = make_delivery()
        log = make_log()

        for row, field in ((record, "delivery"), (log, "email_log")):
            url = f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/"
            response = self.client.post(url)
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            seen = MatchedNotificationSeen.objects.get(user=self.user, **{field: row})
            self.assertEqual(response.data["seen_at"], seen.seen_at)
            self.assertTrue(response.data["matched_by_address"])
            self.client.post(url)
            self.assertEqual(
                MatchedNotificationSeen.objects.get(pk=seen.pk).seen_at, seen.seen_at
            )
        record.refresh_from_db()
        self.assertIsNone(record.seen_at)
        self.assertEqual(
            {row["uuid"]: row["seen_at"] is not None for row in self.listed().data},
            {record.uuid.hex: True, log.uuid.hex: True},
        )

    def test_summary_mark_all_seen_and_visit_count_matched_rows(self):
        make_delivery(user=self.user)
        make_delivery()
        make_log()
        summary = f"{MY_NOTIFICATIONS}summary/"

        self.assertEqual(
            self.client.get(summary).data, {"unseen": 3, "new_since_last_visit": 3}
        )
        self.assertEqual(
            self.client.post(f"{MY_NOTIFICATIONS}visit/").data,
            {"unseen": 3, "new_since_last_visit": 0},
        )
        make_log()
        self.assertEqual(
            self.client.get(summary).data, {"unseen": 4, "new_since_last_visit": 1}
        )
        response = self.client.post(f"{MY_NOTIFICATIONS}mark_all_seen/")
        self.assertEqual(response.data, {"unseen": 0, "new_since_last_visit": 0})
        self.assertEqual(MatchedNotificationSeen.objects.count(), 3)

    def test_another_user_cannot_read_or_mark_matched_rows(self):
        record = make_delivery()
        log = make_log()
        other = structure_factories.UserFactory(email="bob@example.com")
        self.client.force_authenticate(other)

        for row in (record, log):
            for response in (
                self.client.get(f"{MY_NOTIFICATIONS}{row.uuid.hex}/"),
                self.client.post(f"{MY_NOTIFICATIONS}{row.uuid.hex}/mark_seen/"),
            ):
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(self.uuids(), [])
        self.assertFalse(MatchedNotificationSeen.objects.exists())

    def test_a_malformed_uuid_is_not_found(self):
        response = self.client.get(f"{MY_NOTIFICATIONS}not-a-uuid/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_the_list_and_summary_cost_the_same_queries_whatever_the_row_count(self):
        def add_rows():
            make_delivery(user=self.user)
            make_delivery()
            make_log()

        add_rows()
        for url in (MY_NOTIFICATIONS, f"{MY_NOTIFICATIONS}summary/"):
            with self.subTest(url=url):
                self.client.get(url)  # warm caches
                with CaptureQueriesContext(connection) as few:
                    self.client.get(url)
                for _ in range(5):
                    add_rows()
                with CaptureQueriesContext(connection) as many:
                    self.client.get(url)
                self.assertEqual(len(few.captured_queries), len(many.captured_queries))


@override_config(PAT_ENABLED=True, NOTIFICATIONS_MATCH_BY_ADDRESS=True)
class MatchedBoundTokenTest(test.APITestCase):
    def test_a_bound_token_is_refused_with_matching_on(self):
        fixture = structure_fixtures.ProjectFixture()
        user = fixture.admin
        User.objects.filter(pk=user.pk).update(email=ADDRESS)
        user.can_use_personal_access_tokens = True
        user.save(update_fields=["can_use_personal_access_tokens"])
        make_log()
        pat = _create_pat(
            user, [PermissionEnum.LIST_PROJECTS.value], [fixture.customer]
        )
        self.client.credentials(HTTP_AUTHORIZATION=_auth_header(pat))

        response = self.client.get(MY_NOTIFICATIONS)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


@MATCHING_ON
class UnicodeAddressTest(test.APITestCase):
    """The Kelvin sign U+212A lower-cases to "k" in Python and the database,
    so "Kate@" and "kate@" are two mailboxes that case folding joins."""

    KELVIN = "Kate@example.com"

    def test_an_address_outside_ascii_matches_nothing(self):
        structure_factories.UserFactory(email="kate@example.com")
        attacker = structure_factories.UserFactory(email=self.KELVIN)
        make_log(emails=["kate@example.com"], subject="Mail for Kate")
        make_log(emails=[self.KELVIN], subject="Mail to the Kelvin address")
        self.client.force_authenticate(attacker)

        self.assertEqual(listed_uuids(self.client), [])

    def test_mail_to_a_folded_twin_does_not_match_an_ascii_address(self):
        user = structure_factories.UserFactory(email="kate@example.com")
        make_log(emails=[self.KELVIN], subject="Mail for the other Kate")
        make_delivery(email=self.KELVIN)
        self.client.force_authenticate(user)

        self.assertEqual(listed_uuids(self.client), [])


@MATCHING_ON
class DeletedAccountTest(test.APITestCase):
    def test_a_deleted_accounts_mail_never_matches_another_holder(self):
        # The deleted account's records go with it, so its mail is sent to
        # the address alone afterwards.
        victim = structure_factories.UserFactory(email=ADDRESS)
        other = structure_factories.UserFactory(email=ADDRESS.upper())
        log = make_log(subject="Mail for the deleted account")
        make_delivery(user=victim, email=ADDRESS, email_log=log)
        # An account from before user history was recorded.
        Version.objects.all().get_for_model(User).filter(
            object_id=str(victim.pk)
        ).delete()
        User.objects.filter(pk=other.pk).update(email_changed_at=None)

        victim.delete()

        other.refresh_from_db()
        self.assertGreater(other.email_changed_at, log.sent_at)
        self.client.force_authenticate(other)
        self.assertEqual(listed_uuids(self.client), [])


@MATCHING_ON
class SharedAddressHistoryTest(test.APITestCase):
    def test_mail_to_an_account_that_held_the_address_never_matches_after_pruning(
        self,
    ):
        # Nothing matches while another account holds the address; that
        # account's history is pruned after it leaves, so only the date the
        # holder got when it left keeps the mail apart.
        holder = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=holder.pk).update(email_changed_at=ago(days=30))
        visitor = structure_factories.UserFactory(email="bob@example.com")
        visitor.email = ADDRESS.upper()
        visitor.save()
        log = make_log(subject="Support mail for the visitor")
        visitor.email = "bob@example.com"
        visitor.save()
        Version.objects.all().get_for_model(User).filter(
            object_id=str(visitor.pk)
        ).delete()

        holder.refresh_from_db()
        self.assertGreater(holder.email_changed_at, log.sent_at)
        self.client.force_authenticate(holder)
        self.assertEqual(listed_uuids(self.client), [])

    def test_an_address_another_account_had_before_the_migration_is_dated_by_it(
        self,
    ):
        # Before the handlers dated anyone: another account had the address
        # in its recorded history, and mail was sent to it then.
        holder = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=holder.pk).update(date_joined=ago(days=60))
        visitor = structure_factories.UserFactory(email="bob@example.com")
        visitor.email = ADDRESS.upper()
        visitor.save()
        make_log(subject="Support mail for the visitor", sent_at=ago(days=10))
        visitor.email = "bob@example.com"
        visitor.save()
        User.all_objects.update(email_changed_at=None)

        email_changed_at_migration.backfill_email_changed_at(apps, FakeSchemaEditor())
        later = make_log(subject="Mail for the holder")

        holder.refresh_from_db()
        self.assertGreater(holder.email_changed_at, ago(minutes=1))
        self.client.force_authenticate(holder)
        self.assertEqual(listed_uuids(self.client), [later.uuid.hex])


@MATCHING_ON
class OutOfBandEmailChangeTest(test.APITestCase):
    """A write of the email that skips the save handlers -- a queryset
    update, or a process on older code during a rolling deploy -- does not
    date it."""

    def setUp(self):
        previous = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=previous.pk).update(date_joined=ago(days=60))
        self.old_log = make_log(sent_at=ago(days=10), subject="For the previous")
        self.old_record = make_delivery(created=ago(days=10))
        previous.email = "elsewhere@example.com"
        previous.save()
        self.user = structure_factories.UserFactory(email="mine@example.com")
        User.objects.filter(pk=self.user.pk).update(date_joined=ago(days=30))

    def take_out_of_band(self, user, email=ADDRESS):
        User.objects.filter(pk=user.pk).update(email=email)
        user.refresh_from_db()

    def test_an_address_taken_without_a_save_matches_nothing(self):
        self.take_out_of_band(self.user)
        self.client.force_authenticate(self.user)

        self.assertEqual(listed_uuids(self.client), [])

    def test_the_next_save_of_any_field_dates_the_address_now(self):
        self.take_out_of_band(self.user)
        before = timezone.now()

        self.user.last_login = timezone.now()
        self.user.save(update_fields=["last_login"])

        self.user.refresh_from_db()
        self.assertGreaterEqual(self.user.email_changed_at, before)
        self.assertEqual(self.user.email_changed_for, ADDRESS)
        new = make_log(subject="For the user")
        self.client.force_authenticate(self.user)
        self.assertEqual(listed_uuids(self.client), [new.uuid.hex])

    def test_an_account_created_without_dating_matches_nothing(self):
        # Older code inserts the row without the column.
        latecomer = structure_factories.UserFactory(email="late@example.com")
        User.objects.filter(pk=latecomer.pk).update(email=ADDRESS, email_changed_for="")
        latecomer.refresh_from_db()
        self.client.force_authenticate(latecomer)

        self.assertEqual(listed_uuids(self.client), [])

    def test_a_later_save_of_an_out_of_band_leaver_dates_the_holder(self):
        holder = structure_factories.UserFactory(email="holder@example.com")
        leaver = structure_factories.UserFactory(email="holder@example.com")
        User.objects.filter(pk=holder.pk).update(email_changed_at=None)
        self.take_out_of_band(leaver, "leaver-new@example.com")
        before = timezone.now()

        leaver.first_name = "Saved later"
        leaver.save()

        holder.refresh_from_db()
        self.assertGreaterEqual(holder.email_changed_at, before)

    def test_a_holder_left_undated_by_an_out_of_band_leaver_matches_nothing(self):
        # The leaver took and left the address by writes that dated nobody,
        # so the holder's date is from before the two shared it.
        shared = "shared@example.com"
        holder = structure_factories.UserFactory(email=shared)
        leaver = structure_factories.UserFactory(email=shared)
        User.objects.filter(pk=holder.pk).update(
            email_changed_at=None, date_joined=ago(days=30)
        )
        make_log(emails=(shared,), sent_at=ago(days=1), subject="For the leaver")
        self.take_out_of_band(leaver, "leaver-new@example.com")
        holder.refresh_from_db()
        self.client.force_authenticate(holder)

        self.assertEqual(listed_uuids(self.client), [])

        leaver.first_name = "Saved later"
        leaver.save()
        new = make_log(emails=(shared,), subject="For the holder")
        holder.refresh_from_db()
        self.client.force_authenticate(holder)
        self.assertEqual(listed_uuids(self.client), [new.uuid.hex])


@MATCHING_ON
class LostUpdateRaceTest(test.APITestCase):
    """A save of a user that does not change the email never writes the date
    or the address it dates from memory: a concurrent change of another
    account may have just moved the date forward."""

    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        self.other = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=self.user.pk).update(
            date_joined=ago(days=30), email_changed_at=None
        )

    def save_racing(self, stale, concurrently):
        fired = []

        def race(sender, instance, **kwargs):
            if instance.pk == stale.pk and not fired:
                fired.append(True)
                concurrently()

        pre_save.connect(race, sender=User, dispatch_uid="matching-race")
        try:
            stale.first_name = "Changed"
            stale.save()
        finally:
            pre_save.disconnect(sender=User, dispatch_uid="matching-race")
        self.assertTrue(fired)

    def test_a_stale_full_save_keeps_the_date_another_account_just_set(self):
        log = make_log(subject="For the other account", sent_at=ago(days=5))
        stale = User.objects.get(pk=self.user.pk)

        def other_leaves():
            fresh = User.objects.get(pk=self.other.pk)
            fresh.email = "other-new@example.com"
            fresh.save()

        self.save_racing(stale, other_leaves)

        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.email_changed_at)
        self.assertGreater(self.user.email_changed_at, log.sent_at)
        self.client.force_authenticate(self.user)
        self.assertNotIn(log.uuid.hex, listed_uuids(self.client))

    def test_a_stale_full_save_keeps_the_address_the_date_is_for(self):
        stale = User.objects.get(pk=self.user.pk)

        def dated_elsewhere():
            User.objects.filter(pk=self.user.pk).update(
                email_changed_for="", email_changed_at=timezone.now()
            )

        self.save_racing(stale, dated_elsewhere)

        self.assertEqual(User.objects.get(pk=self.user.pk).email_changed_for, "")


@MATCHING_ON
class ReversionTest(test.APITestCase):
    def test_reverting_to_an_old_address_dates_it(self):
        user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=user.pk).update(date_joined=ago(days=60))
        user.refresh_from_db()
        user.email = "new@example.com"
        user.save()
        first = versions_of(user).order_by("revision__date_created")
        log = make_log(sent_at=ago(days=10))

        with reversion.create_revision():
            present(first.first()).revert()

        user.refresh_from_db()
        self.assertEqual(user.email, ADDRESS)
        self.assertEqual(user.email_changed_for, ADDRESS)
        self.client.force_authenticate(user)
        self.assertNotIn(log.uuid.hex, listed_uuids(self.client))

    def test_a_deleted_account_restored_takes_its_address_now(self):
        user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=user.pk).update(date_joined=ago(days=60))
        user.first_name = "Recorded"
        user.save()
        pk = user.pk
        user.delete()
        log = make_log(sent_at=ago(days=10))
        version = (
            Version.objects.all().get_deleted(User).filter(object_id=str(pk)).first()
        )
        before = timezone.now()

        with reversion.create_revision():
            version.revert()

        restored = User.all_objects.get(pk=pk)
        self.assertGreaterEqual(restored.email_changed_at, before)
        self.assertEqual(restored.email_changed_for, ADDRESS)
        self.client.force_authenticate(restored)
        self.assertNotIn(log.uuid.hex, listed_uuids(self.client))


class StaleSaveTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)

    def stored(self):
        return User.all_objects.get(pk=self.user.pk)

    def test_an_unsaved_email_outside_update_fields_is_no_change(self):
        make_seen(self.user, email_log=make_log())
        self.user.email = "b@example.com"
        self.user.first_name = "X"

        self.user.save(update_fields=["first_name"])

        stored = self.stored()
        self.assertEqual(stored.email, ADDRESS)
        self.assertIsNone(stored.email_changed_at)
        self.assertTrue(MatchedNotificationSeen.objects.exists())

    def test_a_full_save_of_a_stale_instance_keeps_the_date(self):
        stale = User.objects.get(pk=self.user.pk)
        taken = timezone.now()
        User.objects.filter(pk=self.user.pk).update(email_changed_at=taken)
        stale.first_name = "Y"

        stale.save()

        self.assertEqual(self.stored().email_changed_at, taken)

    def test_an_earlier_date_set_on_the_instance_does_not_move_it_back(self):
        taken = timezone.now()
        User.objects.filter(pk=self.user.pk).update(email_changed_at=taken)
        self.user.refresh_from_db()
        self.user.email_changed_at = ago(days=100)

        self.user.save()

        self.assertEqual(self.stored().email_changed_at, taken)


class StaffDeliveriesTest(test.APITestCase):
    def test_staff_rows_carry_no_matching_fields(self):
        user = structure_factories.UserFactory(email=ADDRESS)
        make_delivery(user=user)
        self.client.force_authenticate(structure_factories.UserFactory(is_staff=True))

        [row] = self.client.get("/api/notification-deliveries/").data

        self.assertNotIn("source", row)
        self.assertNotIn("matched_by_address", row)


@MATCHING_ON
class HistoryWindowTest(test.APITestCase):
    """Matching rests on the user history, which is kept for
    USER_REVISION_RETENTION_DAYS: no older row is matched."""

    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        User.objects.filter(pk=self.user.pk).update(date_joined=ago(days=100))
        self.user.refresh_from_db()
        self.client.force_authenticate(self.user)

    @override_config(USER_REVISION_RETENTION_DAYS=10)
    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=0)
    def test_rows_older_than_the_history_kept_do_not_match(self):
        make_log(sent_at=ago(days=20))
        make_delivery(created=ago(days=20))
        log = make_log(sent_at=ago(days=5))
        record = make_delivery(created=ago(days=6))

        self.assertEqual(listed_uuids(self.client), [log.uuid.hex, record.uuid.hex])

    @override_config(USER_REVISION_RETENTION_DAYS=0)
    @override_waldur_core_settings(NOTIFICATION_DELIVERY_RETENTION_DAYS=0)
    def test_history_kept_forever_sets_no_limit(self):
        log = make_log(sent_at=ago(days=90))

        self.assertEqual(listed_uuids(self.client), [log.uuid.hex])


@MATCHING_ON
class EmailLogColumnsTest(test.APITestCase):
    def test_save_folds_ascii_recipients_and_flags_secrets(self):
        plain = make_log(emails=["Alice@Example.COM", "Kate@example.com"])
        secret = make_log(body="Open https://x/invitation_approve/abc/")

        self.assertEqual(
            plain.recipients_folded, ["alice@example.com", "Kate@example.com"]
        )
        self.assertFalse(plain.may_carry_secret)
        self.assertTrue(secret.may_carry_secret)

    def test_a_row_written_without_save_matches_nobody(self):
        user = structure_factories.UserFactory(email=ADDRESS)
        EmailLog.objects.bulk_create(
            [EmailLog(subject="s", body="b", emails=[ADDRESS])]
        )
        self.client.force_authenticate(user)

        self.assertEqual(listed_uuids(self.client), [])

    def test_a_row_from_code_before_the_columns_is_written_and_matches_nobody(self):
        # A process still running the earlier code inserts without them.
        user = structure_factories.UserFactory(email=ADDRESS)
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO logging_emaillog (uuid, sent_at, subject, body, emails) "
                "VALUES (gen_random_uuid(), now(), 's', 'b', ARRAY[%s])",
                [ADDRESS],
            )
        self.client.force_authenticate(user)

        self.assertEqual(listed_uuids(self.client), [])

    def test_the_backfill_matches_what_save_writes(self):
        rows = [
            make_log(emails=["Alice@Example.COM", "alice@example.com"]),
            make_log(emails=["Kate@example.com"]),
            make_log(body="see invitation_approve/x"),
            # "_" in a marker is no wildcard.
            make_log(body="see invitationXapprove/x and nothing else"),
            make_log(subject="Your password is hunter22"),
        ]
        expected = [
            (sorted(row.recipients_folded), row.may_carry_secret) for row in rows
        ]
        EmailLog.objects.update(recipients_folded=[], may_carry_secret=True)

        backfill_migration.backfill(connection, batch_size=2)

        self.assertEqual(
            [
                (sorted(row.recipients_folded), row.may_carry_secret)
                for row in EmailLog.objects.order_by("id")
            ],
            expected,
        )

    def test_the_backfill_has_the_markers_save_uses(self):
        self.assertEqual(list(core_utils.SECRET_MARKERS), backfill_migration.MARKERS)


@MATCHING_ON
class MatchingQueryTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory(email=ADDRESS)
        make_log()
        self.client.force_authenticate(self.user)

    def summary_queries(self):
        with CaptureQueriesContext(connection) as queries:
            self.client.get(f"{MY_NOTIFICATIONS}summary/")
        return [query["sql"] for query in queries.captured_queries]

    def test_the_email_log_is_searched_by_index_not_by_scanning_bodies(self):
        [log_query] = [
            sql for sql in self.summary_queries() if 'FROM "logging_emaillog"' in sql
        ]
        self.assertIn('"recipients_folded" @>', log_query)
        self.assertNotIn("LIKE", log_query)
        self.assertNotIn("unnest", log_query)

    def test_other_holders_are_looked_for_both_ways_without_reading_history(self):
        queries = self.summary_queries()

        [holders] = [
            sql
            for sql in queries
            if 'FROM "core_user"' in sql and 'UPPER("core_user"."email"' in sql
        ]
        # UPPER() follows the collation and the fold does not: an account
        # either finds has the address.
        self.assertIn('translate("core_user"."email"', holders)
        self.assertIn(" OR ", holders)
        self.assertFalse(any("reversion_version" in sql for sql in queries))

    def test_the_lookups_have_their_indexes(self):
        with connection.cursor() as cursor:
            users = connection.introspection.get_constraints(cursor, "core_user")
            logs = connection.introspection.get_constraints(cursor, "logging_emaillog")
            seen = connection.introspection.get_constraints(
                cursor, "logging_matchednotificationseen"
            )
        self.assertIn("core_user_email_upper_idx", users)
        self.assertIn("core_user_email_fold_idx", users)
        self.assertIn("logging_emaillog_rcpt_gin", logs)
        self.assertTrue(
            any(
                info["index"] and info["columns"] == ["user_id"]
                for info in seen.values()
            )
        )
