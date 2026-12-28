"""Unsubscribing from chat mail with the token a chat mail carries, without signing in.

Profile changes go through ``update()`` so the Matrix signal handlers, which
would call the homeserver, stay out of it.
"""

import datetime
import email
import email.policy
import uuid
from typing import Any, cast
from unittest import mock
from urllib.parse import quote

from django.core import signing
from django.core.cache import cache
from django.core.mail import EmailMessage
from django.db import connection
from django.test import SimpleTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from freezegun import freeze_time
from rest_framework import status, test
from rest_framework.throttling import ScopedRateThrottle

from waldur_core.configuration.models import Setting
from waldur_core.configuration.testing import override_config
from waldur_core.core import utils as core_utils
from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.structure.tests import factories as structure_factories
from waldur_mastermind.matrix_chat import models, unsubscribe

NOW = datetime.datetime(2026, 11, 6, 12, 0, tzinfo=datetime.UTC)
LATER = NOW + datetime.timedelta(days=1)
ONE_CLICK = "List-Unsubscribe=One-Click"
PORTAL = "https://portal.example.com"
# What a browser sends when a mail client opens the header's URL.
BROWSER_ACCEPT = "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8"


@freeze_time(NOW)
@override_config(HOMEPORT_URL=PORTAL)
class UnsubscribeTest(test.APITestCase):
    def setUp(self):
        self.user = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=self.user,
            matrix_user_id="@alice:matrix.example.com",
            email_level=models.EmailLevels.MENTIONS,
        )
        self.url = reverse("matrix-email-unsubscribe")
        # Throttle history lives in the cache.
        cache.clear()

    def _profile(self):
        return models.MatrixUserProfile.objects.get(user=self.user)

    def _with_query_token(self, token):
        return f"{self.url}?token={quote(token)}"

    def assertMailOn(self):
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.MENTIONS)
        self.assertIsNone(profile.email_level_changed_at)

    def assertTurnedOff(self, response):
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data, {"email_level": "off"})
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.OFF)
        self.assertEqual(profile.email_level_changed_at, NOW)

    def test_token_round_trip(self):
        token = unsubscribe.mint(self._profile())
        genuine = unsubscribe.Token(user=self.user, changed_at=None)

        self.assertEqual(unsubscribe.read_token(token), genuine)
        # The token names the user and when their level last changed, nothing else.
        self.assertEqual(
            signing.loads(token, salt=unsubscribe.SALT),
            {"u": self.user.uuid.hex, "c": None},
        )
        # Another feature's token for the same user is no unsubscribe token.
        self.assertIsNone(
            unsubscribe.read_token(
                signing.dumps({"u": self.user.uuid.hex}, salt="other")
            )
        )

    def test_expired_token_is_rejected(self):
        token = unsubscribe.mint(self._profile())
        age = datetime.timedelta(seconds=unsubscribe.UNSUBSCRIBE_MAX_AGE)
        genuine = unsubscribe.Token(user=self.user, changed_at=None)

        with freeze_time(NOW + age):
            self.assertEqual(unsubscribe.read_token(token), genuine)
        with freeze_time(NOW + age + datetime.timedelta(seconds=1)):
            self.assertIsNone(unsubscribe.read_token(token))
            response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertMailOn()

    def test_post_with_body_token_turns_mail_off(self):
        token = unsubscribe.mint(self._profile())

        self.assertTurnedOff(self.client.post(self.url, {"token": token}))

        # A second click finds it off already and leaves the change time.
        with freeze_time(LATER):
            response = self.client.post(self.url, {"token": token})
        self.assertTurnedOff(response)

    def test_one_click_form_post_with_query_token(self):
        # RFC 8058: the mail provider POSTs the List-Unsubscribe-Post pair to
        # the header's URL, which carries the token.
        token = unsubscribe.mint(self._profile())

        response = self.client.post(
            self._with_query_token(token),
            data=ONE_CLICK,
            content_type="application/x-www-form-urlencoded",
        )

        self.assertTurnedOff(response)

    def test_one_click_multipart_post_with_query_token(self):
        # RFC 8058 asks providers for multipart/form-data, and allows url-encoded.
        token = unsubscribe.mint(self._profile())

        response = self.client.post(
            self._with_query_token(token),
            {"List-Unsubscribe": "One-Click"},
            format="multipart",
        )

        self.assertTurnedOff(response)

    def test_an_older_mails_link_does_not_undo_a_later_opt_in(self):
        token = unsubscribe.mint(self._profile())
        self.assertTurnedOff(self.client.post(self.url, {"token": token}))
        # Back on in the settings tab, after the mail.
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            email_level=models.EmailLevels.MENTIONS, email_level_changed_at=LATER
        )

        with freeze_time(LATER + datetime.timedelta(hours=1)):
            self.assertIsNone(unsubscribe.read_token(token))
            response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self._profile().email_level, models.EmailLevels.MENTIONS)
        # A mail sent after the change carries a link that works.
        with freeze_time(LATER + datetime.timedelta(hours=2)):
            fresh = unsubscribe.mint(self._profile())
            response = self.client.post(self.url, {"token": fresh})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self._profile().email_level, models.EmailLevels.OFF)

    def test_a_re_opt_in_racing_the_post_is_not_undone(self):
        # Mail is off, so read_token() accepts any of the user's tokens; the user
        # turns it back on between that check and the write.
        token = unsubscribe.mint(self._profile())
        models.MatrixUserProfile.objects.filter(user=self.user).update(
            email_level=models.EmailLevels.OFF, email_level_changed_at=NOW
        )
        read_token = unsubscribe.read_token

        def then_back_on(token):
            found = read_token(token)
            models.MatrixUserProfile.objects.filter(user=self.user).update(
                email_level=models.EmailLevels.MENTIONS, email_level_changed_at=LATER
            )
            return found

        with mock.patch.object(unsubscribe, "read_token", then_back_on):
            response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        profile = self._profile()
        self.assertEqual(profile.email_level, models.EmailLevels.MENTIONS)
        self.assertEqual(profile.email_level_changed_at, LATER)

    def test_a_token_with_a_malformed_change_time_is_400(self):
        token = signing.dumps(
            {"u": self.user.uuid.hex, "c": "yesterday"}, salt=unsubscribe.SALT
        )

        response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertMailOn()

    def test_the_post_is_throttled_per_client(self):
        token = unsubscribe.mint(self._profile())
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"matrix_email_unsubscribe": "2/min"}
        ):
            statuses = [
                self.client.post(self.url, {"token": token}).status_code
                for _ in range(3)
            ]

        self.assertEqual(statuses, [200, 200, status.HTTP_429_TOO_MANY_REQUESTS])

    def test_a_mail_providers_burst_from_one_address_gets_through(self):
        # One-click POSTs come from the provider's shared egress, one per
        # mail, and a 429 is not retried: the unsubscribe would be lost.
        token = unsubscribe.mint(self._profile())

        statuses = {
            self.client.post(self._with_query_token(token)).status_code
            for _ in range(100)
        }

        self.assertEqual(statuses, {status.HTTP_200_OK})

    def test_a_forged_forwarded_for_does_not_reset_the_client_bucket(self):
        token = unsubscribe.mint(self._profile())
        with mock.patch.dict(
            ScopedRateThrottle.THROTTLE_RATES, {"matrix_email_unsubscribe": "2/min"}
        ):
            statuses = [
                self.client.post(
                    self.url,
                    {"token": token},
                    HTTP_X_FORWARDED_FOR=f"203.0.113.{i}, 1.2.3.4",
                ).status_code
                for i in range(3)
            ]

        self.assertEqual(statuses[-1], status.HTTP_429_TOO_MANY_REQUESTS, statuses)

    def test_bad_token_is_400(self):
        token = unsubscribe.mint(self._profile())
        for data in (
            {"token": token[:-1] + ("A" if token[-1] != "A" else "B")},
            {"token": "not-a-token"},
            {"token": ""},
            {},
        ):
            with self.subTest(data=data):
                response = self.client.post(self.url, data)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertMailOn()

    def test_get_redirects_to_the_confirm_page_and_changes_nothing(self):
        # A mail client that knows only RFC 2369 opens the header's URL in a
        # browser; a link scanner follows it too, so only a POST turns the
        # mail off.
        token = unsubscribe.mint(self._profile())

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(
                self._with_query_token(token),
                HTTP_ACCEPT=BROWSER_ACCEPT,
                HTTP_AUTHORIZATION="Token nonsense",
            )

        # It reads the portal's address and looks nobody up.
        settings_table = connection.ops.quote_name(Setting._meta.db_table)
        self.assertEqual(
            [
                query["sql"]
                for query in queries
                if not query["sql"].startswith("SELECT")
                or f"FROM {settings_table} " not in query["sql"]
            ],
            [],
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        # Where the mail's own footer link goes.
        self.assertEqual(
            response["Location"],
            core_utils.format_homeport_link(
                "chat-email/unsubscribe/{token}/", token=token
            ),
        )
        self.assertMailOn()

    def test_get_quotes_whatever_token_it_is_given(self):
        # The portal's page tells the user the link is broken; the token
        # stays in the path of the portal's address.
        response = self.client.get(self._with_query_token("../x?y#z w"))

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertEqual(
            response["Location"], f"{PORTAL}/chat-email/unsubscribe/..%2Fx%3Fy%23z%20w/"
        )
        self.assertMailOn()

    def test_get_without_token_redirects_to_the_settings(self):
        for url in (self.url, f"{self.url}?token="):
            with self.subTest(url=url):
                response = self.client.get(url)

                self.assertEqual(response.status_code, status.HTTP_302_FOUND)
                self.assertEqual(response["Location"], f"{PORTAL}/chat/notifications/")
        self.assertMailOn()

    def test_a_stale_authorization_header_is_ignored(self):
        # A browser or mail client may send an expired API token along; no
        # authentication runs, so it can't turn the request into a 401.
        response = self.client.post(
            self.url,
            {"token": unsubscribe.mint(self._profile())},
            HTTP_AUTHORIZATION="Token nonsense",
        )

        self.assertTurnedOff(response)

    def test_body_token_wins_over_the_query_token(self):
        other = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=other,
            matrix_user_id="@bob:matrix.example.com",
            email_level=models.EmailLevels.ALL,
        )

        response = self.client.post(
            self._with_query_token(unsubscribe.mint(cast(Any, other).matrix_profile)),
            {"token": unsubscribe.mint(self._profile())},
        )

        self.assertTurnedOff(response)
        self.assertEqual(
            models.MatrixUserProfile.objects.get(user=other).email_level,
            models.EmailLevels.ALL,
        )

    def test_the_tokens_user_is_changed_not_the_signed_in_one(self):
        other = structure_factories.UserFactory()
        models.MatrixUserProfile.objects.create(
            user=other,
            matrix_user_id="@bob:matrix.example.com",
            email_level=models.EmailLevels.ALL,
        )
        self.client.force_authenticate(other)

        response = self.client.post(
            self.url, {"token": unsubscribe.mint(self._profile())}
        )

        # The token's user, not the signed-in one.
        self.assertTurnedOff(response)
        self.assertEqual(
            models.MatrixUserProfile.objects.get(user=other).email_level,
            models.EmailLevels.ALL,
        )

    def test_deactivated_user_can_still_unsubscribe(self):
        token = unsubscribe.mint(self._profile())
        type(self.user).all_objects.filter(pk=self.user.pk).update(is_active=False)

        self.assertTurnedOff(self.client.post(self.url, {"token": token}))

    def test_user_without_chat_account_gets_mail_off(self):
        # Without a profile there is no chat mail to turn off; the link is
        # genuine, so the page must not say it is broken.
        token = unsubscribe.mint(self._profile())
        models.MatrixUserProfile.objects.filter(user=self.user).delete()

        response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, {"email_level": "off"})
        self.assertFalse(
            models.MatrixUserProfile.objects.filter(user=self.user).exists()
        )

    def test_deleted_user_token_is_400(self):
        token = signing.dumps({"u": uuid.uuid4().hex}, salt=unsubscribe.SALT)

        self.assertIsNone(unsubscribe.read_token(token))
        response = self.client.post(self.url, {"token": token})

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class OneClickHeaderTest(SimpleTestCase):
    def _sent(self, base_url):
        with override_waldur_core_settings(MASTERMIND_URL=base_url):
            headers = unsubscribe.one_click_headers("abc")
        message = EmailMessage(
            "Chat", "Body", "from@example.com", ["to@example.com"], headers=headers
        )
        # As the SMTP backend writes it.
        sent = message.message(policy=email.policy.SMTP).as_bytes()
        received = email.message_from_bytes(sent, policy=email.policy.default)
        return sent.split(b"\r\n\r\n")[0], received["List-Unsubscribe"]

    def test_a_non_ascii_address_still_makes_a_mail(self):
        _, header = self._sent("https://pörtal.example")

        self.assertEqual(
            header, "<https://pörtal.example/api/matrix/email-unsubscribe/?token=abc>"
        )

    def test_a_header_too_long_for_one_line_is_folded(self):
        base_url = "https://api.example.com/" + "a" * 1000

        head, header = self._sent(base_url)

        self.assertLessEqual(max(len(line) for line in head.split(b"\r\n")), 998)
        self.assertEqual(
            header, f"<{base_url}/api/matrix/email-unsubscribe/?token=abc>"
        )
