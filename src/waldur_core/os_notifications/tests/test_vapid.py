import base64

from django.db import connection
from django.test import TestCase

from waldur_core.configuration.testing import override_config
from waldur_core.os_notifications import vapid
from waldur_core.os_notifications.models import VapidKey


def _b64url_decode(value):
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class VapidKeyTest(TestCase):
    def test_keypair_created_once(self):
        first = vapid.get_keypair()
        second = vapid.get_keypair()

        self.assertEqual(first.public_key, second.public_key)
        self.assertEqual(VapidKey.objects.count(), 1)
        with connection.cursor() as cursor:
            cursor.execute(f"SELECT private_key FROM {VapidKey._meta.db_table}")
            (stored,) = cursor.fetchone()
        self.assertNotEqual(stored, first.private_key)
        self.assertNotIn("PRIVATE KEY", stored)

    def test_private_key_is_pem(self):
        self.assertTrue(
            vapid.get_keypair().private_key.startswith("-----BEGIN PRIVATE KEY-----")
        )

    def test_public_key_is_application_server_key(self):
        point = _b64url_decode(vapid.get_keypair().public_key)

        self.assertEqual(len(point), 65)
        self.assertEqual(point[0], 0x04)

    def test_str_does_not_print_the_private_key(self):
        key = vapid.get_keypair()

        self.assertNotIn(key.private_key, str(key))


class ClaimsSubTest(TestCase):
    def test_sub_uses_site_email_else_homeport_url(self):
        with override_config(SITE_EMAIL="ops@example.com"):
            self.assertEqual(vapid.claims_sub(), "mailto:ops@example.com")

        with override_config(SITE_EMAIL="", HOMEPORT_URL="https://portal.example.com/"):
            self.assertEqual(vapid.claims_sub(), "https://portal.example.com")

    def test_homeport_sub_is_a_bare_origin(self):
        # py_vapid refuses to sign with an https: sub that has a port or a path, even "/".
        with override_config(
            SITE_EMAIL="", HOMEPORT_URL="https://portal.example.com:8443/waldur/"
        ):
            self.assertEqual(vapid.claims_sub(), "https://portal.example.com")
