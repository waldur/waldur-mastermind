"""A member's own chat email settings: the level and the pause.

Profile changes go through ``update()`` so the Matrix signal handlers, which
would call the homeserver, stay out of it.
"""

import datetime
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core.models import Notification
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import asks, chat_mail, models, views

NOW = datetime.datetime(2026, 11, 6, 12, 0, tzinfo=datetime.UTC)
LATER = NOW + datetime.timedelta(days=1)
MINUTE = datetime.timedelta(minutes=1)
# The cap allows a minute of slack for the browser's clock.
PAUSE_CAP = NOW + chat_mail.PAUSE_MAX + 10 * MINUTE


@freeze_time(NOW)
@override_config(
    MATRIX_ENABLED=True,
    MATRIX_CHAT_NOTIFICATIONS_ENABLED=True,
    MATRIX_HOMESERVER_URL="https://matrix.example.com",
    MATRIX_APPSERVICE_AS_TOKEN="test-as-token",
)
class EmailSettingsTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=self.user, matrix_user_id="@alice:matrix.example.com"
        )
        self.url = reverse("matrix-email-settings")
        self.client.force_authenticate(self.user)

    def _profile(self, user=None):
        return models.MatrixUserProfile.objects.get(user=user or self.user)

    def _patch(self, data):
        return self.client.patch(self.url, data, format="json")

    def _set_profile(self, **fields):
        models.MatrixUserProfile.objects.filter(user=self.user).update(**fields)

    def _ask(self, event_id, target=None):
        project = structure_factories.ProjectFactory()
        room = models.MatrixRoom.objects.create(
            room_id=f"!{event_id[1:]}:matrix.example.com",
            room_name="Project X",
            state=models.RoomStates.ACTIVE,
            content_type=ContentType.objects.get_for_model(project),
            object_id=project.id,
        )
        return models.MatrixAsk.objects.create(
            room=room,
            event_id=event_id,
            sender="@carol:matrix.example.com",
            target=target or self.user,
            kind=models.AskKinds.MENTION,
            origin_ts=NOW - datetime.timedelta(days=2),
        )

    def _settled_at(self, ask):
        ask.refresh_from_db()
        return ask.settled_at

    def test_get_own_settings(self):
        other = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=other,
            matrix_user_id="@bob:matrix.example.com",
            email_level=models.EmailLevels.ALL,
            pause_until=LATER,
        )

        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        # Off by default; the chat mail type isn't enabled in the test DB.
        self.assertEqual(
            response.data,
            {"email_level": "off", "pause_until": None, "mail_available": False},
        )

        Notification.objects.update_or_create(
            key=asks.NOTIFICATION_KEY, defaults={"enabled": True}
        )
        response = self.client.get(self.url)

        self.assertTrue(response.data["mail_available"])

    def test_mail_unavailable_and_settings_refused_while_chat_notifications_off(
        self,
    ):
        Notification.objects.update_or_create(
            key=asks.NOTIFICATION_KEY, defaults={"enabled": True}
        )
        for switched_off, refused_with in (
            (
                override_config(MATRIX_CHAT_NOTIFICATIONS_ENABLED=False),
                status.HTTP_409_CONFLICT,
            ),
            (override_config(MATRIX_ENABLED=False), status.HTTP_404_NOT_FOUND),
        ):
            with self.subTest(refused_with=refused_with), switched_off:
                response = self.client.get(self.url)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertFalse(response.data["mail_available"])

                response = self._patch(
                    {"email_level": "all", "pause_until": LATER.isoformat()}
                )

                self.assertEqual(response.status_code, refused_with)
                profile = self._profile()
                self.assertEqual(profile.email_level, models.EmailLevels.OFF)
                self.assertIsNone(profile.pause_until)

    def test_patch_level_sets_changed_at(self):
        response = self._patch({"email_level": "mentions"})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["email_level"], "mentions")
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.MENTIONS)
        self.assertEqual(profile.email_level_changed_at, NOW)

        # The same level again, or a pause alone, is no change of level.
        with freeze_time(LATER):
            self._patch({"email_level": "mentions"})
            self._patch({"pause_until": (LATER + MINUTE).isoformat()})
        self.assertEqual(self._profile().email_level_changed_at, NOW)

        with freeze_time(LATER):
            self._patch({"email_level": "all"})
        self.assertEqual(self._profile().email_level_changed_at, LATER)

    def test_patch_same_level_leaves_changed_at_unset(self):
        response = self._patch({"email_level": "off"})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIsNone(self._profile().email_level_changed_at)

    def test_opting_in_settles_earlier_asks(self):
        # Nothing from before opting in is mailed: the member would get a
        # mention days old minutes after switching the mail on.
        other = structure_factories.UserFactory()
        others = self._ask("$others", target=other)
        settled = self._ask("$settled")
        models.MatrixAsk.objects.filter(pk=settled.pk).update(settled_at=NOW - MINUTE)
        for level in (models.EmailLevels.MENTIONS, models.EmailLevels.ALL):
            with self.subTest(level=level):
                self._set_profile(email_level=models.EmailLevels.OFF)
                ask = self._ask(f"$before-{level}")

                response = self._patch({"email_level": level})

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertEqual(self._settled_at(ask), NOW)
        self.assertEqual(self._settled_at(settled), NOW - MINUTE)
        self.assertIsNone(self._settled_at(others))

    def test_other_changes_leave_asks_pending(self):
        ask = self._ask("$ask")
        # Still off after it, or on before it.
        for level, data in (
            (models.EmailLevels.OFF, {"email_level": "off"}),
            (models.EmailLevels.OFF, {"pause_until": LATER.isoformat()}),
            (models.EmailLevels.MENTIONS, {"email_level": "all"}),
            (models.EmailLevels.ALL, {"email_level": "mentions"}),
            (models.EmailLevels.MENTIONS, {"email_level": "off"}),
        ):
            with self.subTest(level=level, **data):
                self._set_profile(email_level=level)

                response = self._patch(data)

                self.assertEqual(response.status_code, status.HTTP_200_OK)
                self.assertIsNone(self._settled_at(ask))

    def test_patch_writes_the_level_before_the_pause_in_one_transaction(self):
        # A mail claimed between the two writes must not find the member
        # unpaused and still at the old level.
        self._set_profile(email_level=models.EmailLevels.MENTIONS, pause_until=LATER)

        with CaptureQueriesContext(connection) as queries:
            response = self._patch({"email_level": "off", "pause_until": None})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        sqls = [query["sql"] for query in queries.captured_queries]

        def update_of(column):
            return next(
                index
                for index, sql in enumerate(sqls)
                if sql.startswith('UPDATE "matrix_chat_matrixuserprofile"')
                and f'"{column}" = ' in sql.split(" WHERE ")[0]
            )

        level_at, pause_at = update_of("email_level"), update_of("pause_until")
        self.assertLess(level_at, pause_at)
        savepoint = next(
            sql for sql in reversed(sqls[:level_at]) if sql.startswith("SAVEPOINT ")
        )
        self.assertIn(f"RELEASE {savepoint}", sqls[pause_at:])
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.OFF)
        self.assertIsNone(profile.pause_until)

    def test_profile_removed_during_patch_is_404(self):
        fetch = views.MatrixEmailSettingsView._profile

        def fetch_then_remove(view, request):
            profile = fetch(view, request)
            models.MatrixUserProfile.objects.filter(pk=profile.pk).delete()
            return profile

        with mock.patch.object(
            views.MatrixEmailSettingsView,
            "_profile",
            autospec=True,
            side_effect=fetch_then_remove,
        ):
            response = self._patch(
                {"email_level": "all", "pause_until": LATER.isoformat()}
            )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        self.assertEqual(response.data, {"detail": "No chat account."})

    def test_unknown_level_is_rejected(self):
        response = self._patch({"email_level": "sometimes"})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("email_level", response.data)
        self.assertEqual(self._profile().email_level, models.EmailLevels.OFF)

    def test_pause_within_seven_days_is_stored(self):
        response = self._patch({"pause_until": PAUSE_CAP.isoformat()})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._profile().pause_until, PAUSE_CAP)
        self.assertEqual(response.data["pause_until"], PAUSE_CAP)

    def test_a_week_from_a_browser_clock_minutes_ahead_is_stored(self):
        # The portal sends its own now + 7 days; an unsynced machine can run
        # a few minutes fast.
        week = NOW + chat_mail.PAUSE_MAX + 5 * MINUTE

        response = self._patch({"pause_until": week.isoformat()})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self._profile().pause_until, week)

    def test_pause_over_seven_days_is_rejected(self):
        too_late = PAUSE_CAP + datetime.timedelta(seconds=1)

        response = self._patch({"pause_until": too_late.isoformat()})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("pause_until", response.data)
        self.assertIsNone(self._profile().pause_until)

    def test_past_pause_is_stored_as_null(self):
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            pause_until=NOW + MINUTE
        )

        response = self._patch({"pause_until": (NOW - MINUTE).isoformat()})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["pause_until"])
        self.assertIsNone(self._profile().pause_until)

    def test_null_pause_ends_it(self):
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            pause_until=LATER
        )

        response = self._patch({"pause_until": None})

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(self._profile().pause_until)

    def test_patch_writes_only_the_settings(self):
        # The mail task claims a mail by comparing last_chat_mail_at, so a
        # write of the whole row could undo a claim made meanwhile.
        with CaptureQueriesContext(connection) as queries:
            response = self._patch(
                {"email_level": "all", "pause_until": LATER.isoformat()}
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        updates = [
            query["sql"]
            for query in queries.captured_queries
            if query["sql"].startswith('UPDATE "matrix_chat_matrixuserprofile"')
        ]
        self.assertTrue(updates)
        for sql in updates:
            set_clause = sql.split(" WHERE ")[0]
            for column in ("last_chat_mail_at", "morning_done_on", "matrix_user_id"):
                self.assertNotIn(column, set_clause)
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.ALL)
        self.assertEqual(profile.pause_until, LATER)

    def test_patch_changes_only_own_profile(self):
        other = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=other, matrix_user_id="@bob:matrix.example.com"
        )

        self._patch({"email_level": "all", "user": other.uuid.hex})

        self.assertEqual(self._profile().email_level, models.EmailLevels.ALL)
        self.assertEqual(self._profile(other).email_level, models.EmailLevels.OFF)

    def test_no_profile_is_404(self):
        models.MatrixUserProfile.objects.filter(user=self.user).delete()

        for response in (
            self.client.get(self.url),
            self._patch({"email_level": "all"}),
        ):
            with self.subTest(method=response.request["REQUEST_METHOD"]):
                self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
                self.assertEqual(response.data, {"detail": "No chat account."})
        self.assertFalse(
            models.MatrixUserProfile.objects.filter(user=self.user).exists()
        )

    def test_anonymous_is_401(self):
        self.client.force_authenticate(None)

        for response in (
            self.client.get(self.url),
            self._patch({"email_level": "all"}),
        ):
            with self.subTest(method=response.request["REQUEST_METHOD"]):
                self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._profile().email_level, models.EmailLevels.OFF)

    def test_other_methods_are_not_allowed(self):
        data = {"email_level": "all"}
        for method in ("put", "post", "delete"):
            with self.subTest(method=method):
                response = getattr(self.client, method)(self.url, data, format="json")
                self.assertEqual(
                    response.status_code, status.HTTP_405_METHOD_NOT_ALLOWED
                )
        self.assertEqual(self._profile().email_level, models.EmailLevels.OFF)
