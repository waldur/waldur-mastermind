import uuid
from datetime import timedelta
from urllib.parse import parse_qs, urlparse

import responses
from django.db import connection
from django.utils import timezone
from rest_framework import status, test
from rest_framework.authtoken.models import Token
from rest_framework.reverse import reverse

from waldur_auth_social import models, views
from waldur_auth_social.const import PROVIDER_DEFAULTS, ProviderChoices
from waldur_auth_social.tests.oidc_helpers import mock_token_endpoint
from waldur_auth_social.tests.test_oidc import assert_login_failed_redirect
from waldur_core.configuration.testing import override_config
from waldur_core.core.enums import LoginFailureCode
from waldur_core.core.models import TokenExchangeCode, User
from waldur_core.core.tests.helpers import redirect_url


class KeycloakTokenExchangeTest(test.APITestCase):
    def setUp(self):
        super().setUp()
        self.provider = models.IdentityProvider.objects.create(
            provider=ProviderChoices.KEYCLOAK,
            client_id="test_client_id",
            client_secret="test_client_secret",
            discovery_url="http://keycloak.test/.well-known/openid-configuration",
            userinfo_url="http://keycloak.test/userinfo",
            token_url="http://keycloak.test/token",
            auth_url="http://keycloak.test/auth",
            **PROVIDER_DEFAULTS[ProviderChoices.KEYCLOAK],
        )
        self.complete_url = reverse(f"auth_{self.provider.provider}_complete")
        self.exchange_url = reverse("auth-token-exchange")
        self.state = "test_state"
        self.code = "test_code"

        # Setup session
        session = self.client.session
        session["oidc_state"] = self.state
        session.save()

        # Mock external requests
        responses.start()
        self.addCleanup(responses.reset)
        self.addCleanup(responses.stop)

    def _mock_oidc_responses(self, user_info, **token_response):
        mock_token_endpoint(self.provider, lambda: user_info["sub"], **token_response)
        responses.add(
            method="GET",
            url=self.provider.userinfo_url,
            json=user_info,
            status=status.HTTP_200_OK,
        )

    def test_full_keycloak_login_flow(self):
        user_info = {
            "sub": "keycloak_user_1",
            "given_name": "Key",
            "family_name": "Cloak",
            "email": "keycloak@example.com",
        }
        self._mock_oidc_responses(user_info)

        # 1. Complete OAuth login
        response = self.client.get(
            self.complete_url, {"state": self.state, "code": self.code}
        )
        self.assertEqual(response.status_code, status.HTTP_302_FOUND)

        # 2. Extract exchange code from redirect URL
        parsed_url = urlparse(redirect_url(response))
        exchange_code_uuid = parse_qs(parsed_url.query)["code"][0]

        # Verify it's in the DB
        self.assertTrue(
            TokenExchangeCode.objects.filter(uuid=exchange_code_uuid).exists()
        )

        # 3. Exchange code for token
        exchange_response = self.client.post(
            self.exchange_url, {"code": exchange_code_uuid}
        )
        self.assertEqual(exchange_response.status_code, status.HTTP_200_OK)

        token_key = exchange_response.data["token"]
        user = User.objects.get(username=user_info["sub"])
        self.assertTrue(Token.objects.filter(user=user, key=token_key).exists())

        # 4. Verify code is deleted after exchange
        self.assertFalse(
            TokenExchangeCode.objects.filter(uuid=exchange_code_uuid).exists()
        )

    def test_exchange_code_expires(self):
        user = User.objects.create(username="expired_user")
        token, _ = Token.objects.get_or_create(user=user)
        exchange_code = TokenExchangeCode.objects.create(user=user, token=token)

        TokenExchangeCode.objects.filter(pk=exchange_code.pk).update(
            created=timezone.now() - timedelta(seconds=60)
        )

        response = self.client.post(self.exchange_url, {"code": exchange_code.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        # Generic error to avoid confirming code existence
        self.assertEqual(response.data["detail"], "Invalid or expired exchange code.")
        # Expired code is consumed regardless of staleness
        self.assertFalse(TokenExchangeCode.objects.filter(pk=exchange_code.pk).exists())

    def test_invalid_exchange_code(self):
        response = self.client.post(self.exchange_url, {"code": uuid.uuid4().hex})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["detail"], "Invalid or expired exchange code.")

    def test_exchange_code_is_single_use(self):
        user = User.objects.create(username="replay_user")
        token, _ = Token.objects.get_or_create(user=user)
        exchange_code = TokenExchangeCode.objects.create(user=user, token=token)

        first = self.client.post(self.exchange_url, {"code": exchange_code.uuid.hex})
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(first.data["token"], token.key)

        second = self.client.post(self.exchange_url, {"code": exchange_code.uuid.hex})
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)

    def test_external_token_path(self):
        user = User.objects.create(username="oidc_user")
        exchange_code = TokenExchangeCode.objects.create(
            user=user, external_token="external-oidc-access-token"
        )

        response = self.client.post(self.exchange_url, {"code": exchange_code.uuid.hex})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["token"], "external-oidc-access-token")
        self.assertFalse(TokenExchangeCode.objects.filter(pk=exchange_code.pk).exists())

    def _complete_with_access_token(self, access_token):
        self._mock_oidc_responses(
            {"sub": "long_token_user", "email": "long@example.com"},
            access_token=access_token,
        )
        return self.client.get(
            self.complete_url, {"state": self.state, "code": self.code}
        )

    @override_config(OIDC_ACCESS_TOKEN_ENABLED=True)
    def test_long_access_token_is_exchanged_unchanged(self):
        access_token = "a" * views.MAX_ACCESS_TOKEN_LENGTH

        response = self._complete_with_access_token(access_token)

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        code = parse_qs(urlparse(redirect_url(response)).query)["code"][0]
        with connection.cursor() as cursor:
            cursor.execute("SELECT external_token FROM core_tokenexchangecode")
            (stored,) = cursor.fetchone()
        self.assertNotIn(access_token, stored)
        response = self.client.post(self.exchange_url, {"code": code})
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["token"], access_token)

    @override_config(OIDC_ACCESS_TOKEN_ENABLED=True)
    def test_access_token_too_long_for_a_header_is_refused(self):
        response = self._complete_with_access_token(
            "a" * (views.MAX_ACCESS_TOKEN_LENGTH + 1)
        )

        assert_login_failed_redirect(
            self, response, LoginFailureCode.OIDC_TOKEN_TOO_LONG
        )
        self.assertFalse(User.objects.filter(username="long_token_user").exists())
        self.assertFalse(TokenExchangeCode.objects.exists())

    def test_access_token_length_does_not_matter_when_it_is_not_passed_on(self):
        response = self._complete_with_access_token(
            "a" * (views.MAX_ACCESS_TOKEN_LENGTH + 1)
        )

        self.assertEqual(response.status_code, status.HTTP_302_FOUND)
        self.assertIn("/oauth_login_completed/", redirect_url(response))

    def test_cleanup_task_removes_stale_codes(self):
        from waldur_core.core.tasks import cleanup_stale_token_exchange_codes

        user = User.objects.create(username="stale_user")
        token, _ = Token.objects.get_or_create(user=user)
        fresh = TokenExchangeCode.objects.create(user=user, token=token)
        stale = TokenExchangeCode.objects.create(user=user, token=token)
        TokenExchangeCode.objects.filter(pk=stale.pk).update(
            created=timezone.now() - timedelta(minutes=10)
        )

        cleanup_stale_token_exchange_codes()

        self.assertTrue(TokenExchangeCode.objects.filter(pk=fresh.pk).exists())
        self.assertFalse(TokenExchangeCode.objects.filter(pk=stale.pk).exists())
