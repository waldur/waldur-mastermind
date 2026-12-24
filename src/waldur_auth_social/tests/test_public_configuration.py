from unittest import mock

from rest_framework import test

from waldur_auth_social.models import IdentityProvider
from waldur_core.configuration.testing import override_config
from waldur_core.core import auth_hooks, public_settings_cache
from waldur_core.core.enums import ProviderChoices


@override_config(DEFAULT_IDP=ProviderChoices.KEYCLOAK)
class DefaultProviderInPublicConfigurationTest(test.APITestCase):
    """/api/configuration/ caches the client ID and URL the sign-in page uses."""

    def setUp(self):
        public_settings_cache.drop()

    def create_provider(self):
        return IdentityProvider.objects.create(
            provider=ProviderChoices.KEYCLOAK,
            client_id="old",
            auth_url="https://old.example.com/auth",
        )

    def served(self):
        return self.client.get("/api/configuration/").data["WALDUR_CORE"]["DEFAULT_IDP"]

    def test_a_changed_provider_is_served_at_once(self):
        provider = self.create_provider()
        self.assertEqual(self.served()["client_id"], "old")

        provider.client_id = "new"
        provider.auth_url = "https://new.example.com/auth"
        provider.save()

        self.assertEqual(
            self.served(),
            {
                "provider": ProviderChoices.KEYCLOAK,
                "client_id": "new",
                "auth_url": "https://new.example.com/auth",
            },
        )

    def test_a_disabled_provider_is_no_longer_served(self):
        provider = self.create_provider()
        self.assertIsNotNone(self.served())

        provider.is_active = False
        provider.save()

        self.assertIsNone(self.served())

    def test_a_deleted_provider_is_no_longer_served(self):
        provider = self.create_provider()
        self.assertIsNotNone(self.served())

        provider.delete()

        self.assertIsNone(self.served())

    def test_a_provider_created_after_the_setting_is_served_at_once(self):
        self.assertIsNone(self.served())

        self.create_provider()

        self.assertEqual(self.served()["client_id"], "old")

    def test_a_provider_changed_while_a_request_reads_leaves_no_old_values(self):
        provider = self.create_provider()
        read = auth_hooks.get_default_idp_info

        def read_then_change(name):
            info = read(name)
            provider.client_id = "new"
            provider.save()
            return info

        with mock.patch.object(auth_hooks, "get_default_idp_info", read_then_change):
            self.assertEqual(self.served()["client_id"], "old")

        self.assertEqual(self.served()["client_id"], "new")
