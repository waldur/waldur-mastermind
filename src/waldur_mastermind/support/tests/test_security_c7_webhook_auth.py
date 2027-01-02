"""
Regression test for the fix to Critical security finding #7.

The JIRA, Zammad, and SMAX webhook receivers previously had
`authentication_classes = ()` and `permission_classes = ()` with no
HMAC, signature, or shared secret — any internet host could POST and
trigger backend resyncs and `Order.output` writes.

The fix adds an opt-in per-integration shared-secret check via the
`X-Webhook-Secret` header, with the expected value stored in Constance
(`JIRA_WEBHOOK_SHARED_SECRET`, `ZAMMAD_WEBHOOK_SHARED_SECRET`,
`SMAX_WEBHOOK_SHARED_SECRET`). Default is empty → authentication is not
enforced (backward compatible). Setting any of the secrets switches
that receiver into authenticated mode. Zammad cannot send that header, so its
receiver also accepts the HMAC signature Zammad makes with the same secret.
"""

import hashlib
import hmac
import json

from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from waldur_core.configuration.testing import (
    override_config as override_constance_config,
)
from waldur_core.core.tests.helpers import ApiTestCaseHost


class _BaseWebhookAuthCases(ApiTestCaseHost):
    """Shared test cases. Subclasses set `url_name` and `secret_setting`."""

    url_name = ""  # subclass override
    secret_setting = ""  # subclass override
    test_secret = "x" * 40

    @property
    def url(self):
        return reverse(self.url_name)

    def test_empty_secret_setting_skips_auth(self):
        # No Constance override → secret is "" → check is skipped and the
        # request reaches the view body. Anything other than 401/403/503
        # proves we did not gate the request behind shared-secret auth.
        response = self.client.post(self.url, data={}, format="json")
        self.assertNotIn(
            response.status_code,
            (
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            f"Receiver {self.url_name} rejected an unauthenticated request "
            f"when {self.secret_setting} is unset — should be backward "
            f"compatible (got {response.status_code}).",
        )

    def test_missing_header_is_rejected(self):
        with override_constance_config(**{self.secret_setting: self.test_secret}):
            response = self.client.post(self.url, data={}, format="json")
        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            f"Receiver {self.url_name} accepted a request with no header.",
        )

    def test_wrong_header_value_is_rejected(self):
        with override_constance_config(**{self.secret_setting: self.test_secret}):
            response = self.client.post(
                self.url,
                data={},
                format="json",
                HTTP_X_WEBHOOK_SECRET="wrong",
            )
        self.assertEqual(
            response.status_code,
            status.HTTP_403_FORBIDDEN,
            f"Receiver {self.url_name} accepted a request with wrong "
            f"X-Webhook-Secret header.",
        )

    def test_correct_header_passes_auth(self):
        # With auth passing, request reaches the serializer and fails on
        # validation (empty body). Anything other than 401/403/503 proves
        # we got past the auth gate.
        with override_constance_config(**{self.secret_setting: self.test_secret}):
            response = self.client.post(
                self.url,
                data={},
                format="json",
                HTTP_X_WEBHOOK_SECRET=self.test_secret,
            )
        self.assertNotIn(
            response.status_code,
            (
                status.HTTP_401_UNAUTHORIZED,
                status.HTTP_403_FORBIDDEN,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            ),
            f"Receiver {self.url_name} did not let a correctly-signed "
            f"request past auth (got {response.status_code}).",
        )


class JiraWebhookAuthTest(_BaseWebhookAuthCases, APITestCase):
    url_name = "web-hook-receiver"
    secret_setting = "JIRA_WEBHOOK_SHARED_SECRET"


class ZammadWebhookAuthTest(_BaseWebhookAuthCases, APITestCase):
    url_name = "zammad-web-hook-receiver"
    secret_setting = "ZAMMAD_WEBHOOK_SHARED_SECRET"
    # Not ASCII, and spaced as Ruby does not: the signature is of these bytes,
    # not of what they parse to.
    body = json.dumps({"ticket": {"id": 424242, "title": "Õ"}}).encode() + b" "

    def sign(self, digest, secret=None, body=None):
        return hmac.new(
            (secret or self.test_secret).encode(), body or self.body, digest
        ).hexdigest()

    def post_signed(self, secret=None, **headers):
        with override_constance_config(
            **{self.secret_setting: secret or self.test_secret}
        ):
            return self.client.post(
                self.url, data=self.body, content_type="application/json", **headers
            )

    def assert_accepted(self, response):
        # The body was still readable after the check: no ticket has this id.
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def assert_rejected(self, response):
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_signature_made_like_zammad_does_is_accepted(self):
        # Zammad sends both headers.
        self.assert_accepted(
            self.post_signed(
                HTTP_X_HUB_SIGNATURE=f"sha1={self.sign(hashlib.sha1)}",
                HTTP_X_HUB_SIGNATURE_256=f"sha256={self.sign(hashlib.sha256)}",
            )
        )

    def test_sha1_signature_of_an_older_zammad_is_accepted(self):
        self.assert_accepted(
            self.post_signed(HTTP_X_HUB_SIGNATURE=f"sha1={self.sign(hashlib.sha1)}")
        )

    def test_non_ascii_secret_is_accepted(self):
        secret = "salasõna"
        signature = self.sign(hashlib.sha256, secret=secret)
        self.assert_accepted(
            self.post_signed(
                secret=secret, HTTP_X_HUB_SIGNATURE_256=f"sha256={signature}"
            )
        )

    def test_header_from_a_proxy_is_accepted_whatever_the_signature(self):
        self.assert_accepted(
            self.post_signed(
                HTTP_X_HUB_SIGNATURE_256="sha256=wrong",
                HTTP_X_WEBHOOK_SECRET=self.test_secret,
            )
        )

    def test_signature_that_does_not_match_is_rejected(self):
        sha256 = self.sign(hashlib.sha256)
        for name, signature in {
            "another secret": f"sha256={self.sign(hashlib.sha256, secret='other')}",
            "another body": f"sha256={self.sign(hashlib.sha256, body=b'{}')}",
            "no algorithm": sha256,
            "cut short": f"sha256={sha256[:-1]}",
            "not ASCII": "sha256=\xf5",
            "the secret itself": self.test_secret,
        }.items():
            with self.subTest(name):
                self.assert_rejected(
                    self.post_signed(HTTP_X_HUB_SIGNATURE_256=signature)
                )

    def test_valid_sha1_does_not_make_up_for_a_wrong_sha256(self):
        self.assert_rejected(
            self.post_signed(
                HTTP_X_HUB_SIGNATURE=f"sha1={self.sign(hashlib.sha1)}",
                HTTP_X_HUB_SIGNATURE_256="sha256=wrong",
            )
        )


class SmaxWebhookAuthTest(_BaseWebhookAuthCases, APITestCase):
    url_name = "smax-web-hook-receiver"
    secret_setting = "SMAX_WEBHOOK_SHARED_SECRET"
