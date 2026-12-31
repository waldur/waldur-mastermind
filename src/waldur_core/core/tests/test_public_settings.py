import io
from typing import Any
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from PIL import Image
from rest_framework import status, test

from waldur_core.configuration.testing import override_config
from waldur_core.core import views
from waldur_core.core.logos import DEFAULT_LOGOS, LOGO_MAP, build_logo_url
from waldur_core.core.tests.helpers import override_waldur_core_settings
from waldur_core.media.utils import dummy_image
from waldur_core.structure.tests.factories import UserFactory


class TestPublicSettings(TestCase):
    def setUp(self):
        super().setUp()
        cache.delete("API_CONFIGURATION")

        class MockExtension:
            def __init__(self, name):
                class Settings:
                    def __init__(self, name):
                        setattr(self, name, {})

                self.Settings = Settings(name)

            @staticmethod
            def get_public_settings():
                return ["INFO"]

            @staticmethod
            def get_dynamic_settings():
                return {"DYN": "dynamic"}

        extensions: dict[str, Any] = {
            "WALDUR_CORE": {},
            "WALDUR_AUTH_SOCIAL": {},
            "WALDUR_FREEIPA": {},
            "WALDUR_HPC": {},
            "WALDUR_SLURM": {},
            "WALDUR_PID": {},
            "WALDUR_AUTH_SAML2": {},
            "WALDUR_MARKETPLACE": {},
            "WALDUR_OPENSTACK": {},
            "WALDUR_EXTENSION_1": {"ENABLED": False},
            "WALDUR_EXTENSION_2": {"ENABLED": True},
            "WALDUR_EXTENSION_3": {"SECRET": "secret", "INFO": "info"},
            "LANGUAGE_CODE": "en",
            "LANGUAGES": (("en", "English"), ("et", "Eesti")),
            "LANGUAGE_CHOICES": ["en"],
            "WALDUR_OPENPORTAL": {"ENABLED": False},
        }
        mock_settings = mock.Mock(**extensions)
        self.patcher_settings = mock.patch(
            "waldur_core.core.views.settings", new=mock_settings
        )
        self.patcher_settings.start()

        self.patcher = mock.patch("waldur_core.core.views.WaldurExtension")
        self.mock = self.patcher.start()
        self.mock.get_extensions.return_value = [
            MockExtension(e) for e in extensions.keys()
        ]

    def tearDown(self):
        super().tearDown()
        mock.patch.stopall()

    def test_if_extension_not_have_field_enabled_or_it_equally_true_this_extension_must_by_in_response(
        self,
    ):
        response = views.get_public_settings()
        self.assertTrue("WALDUR_EXTENSION_2" in response.keys())
        self.assertTrue("WALDUR_EXTENSION_3" in response.keys())

    def test_if_extension_have_field_enabled_and_it_equally_false_this_extension_not_to_be_in_response(
        self,
    ):
        response = views.get_public_settings()
        self.assertFalse("WALDUR_EXTENSION_1" in response.keys())

    def test_if_field_in_get_public_settings_it_value_must_by_in_response(self):
        response = views.get_public_settings()
        self.assertTrue("INFO" in response["WALDUR_EXTENSION_3"])
        self.assertTrue("DYN" in response["WALDUR_EXTENSION_3"])

    def test_if_field_not_in_get_public_settings_it_value_not_to_be_in_response(self):
        response = views.get_public_settings()
        self.assertFalse("SECRET" in response["WALDUR_EXTENSION_3"])


class TestGetConstancePluginSettings(TestCase):
    def test_returns_empty_dict_when_constance_values_empty(self):
        result = views.get_constance_plugin_settings({}, "WALDUR_SUPPORT", ["ENABLED"])
        self.assertEqual(result, {})

    def test_returns_values_for_public_constance_keys(self):
        all_values = {
            "WALDUR_SUPPORT_ENABLED": True,
            "WALDUR_SUPPORT_DISPLAY_REQUEST_TYPE": False,
            "WALDUR_SUPPORT_ACTIVE_BACKEND_TYPE": "zammad",
        }
        result = views.get_constance_plugin_settings(
            all_values,
            "WALDUR_SUPPORT",
            ["ENABLED", "DISPLAY_REQUEST_TYPE", "ACTIVE_BACKEND_TYPE"],
        )
        self.assertEqual(result["ENABLED"], True)
        self.assertEqual(result["DISPLAY_REQUEST_TYPE"], False)
        self.assertEqual(result["ACTIVE_BACKEND_TYPE"], "zammad")

    def test_null_value_returned_as_none(self):
        """A None value is passed through without crashing."""
        all_values = {
            "WALDUR_SUPPORT_ENABLED": None,
        }
        result = views.get_constance_plugin_settings(
            all_values, "WALDUR_SUPPORT", ["ENABLED"]
        )
        self.assertIsNone(result["ENABLED"])

    def test_missing_key_not_included(self):
        """Fields not present in all_constance_values get None from dict.get."""
        result = views.get_constance_plugin_settings(
            {"WALDUR_SUPPORT_ENABLED": True},
            "WALDUR_SUPPORT",
            ["ENABLED", "DISPLAY_REQUEST_TYPE"],
        )
        self.assertEqual(result["ENABLED"], True)
        self.assertIsNone(result["DISPLAY_REQUEST_TYPE"])


class BuildLogoUrlTest(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @override_waldur_core_settings(MASTERMIND_URL="https://public.example.com")
    def test_uses_mastermind_url_when_configured(self):
        request = self.factory.get("/", HTTP_HOST="10.0.49.32:8080")
        url = build_logo_url(LOGO_MAP["KEYCLOAK_ICON"], request)
        self.assertEqual(
            url,
            "https://public.example.com/api/icons/keycloak_icon/",
        )

    @override_waldur_core_settings(MASTERMIND_URL="https://public.example.com/")
    def test_mastermind_url_trailing_slash_is_normalized(self):
        url = build_logo_url(LOGO_MAP["KEYCLOAK_ICON"])
        self.assertEqual(
            url,
            "https://public.example.com/api/icons/keycloak_icon/",
        )

    @override_waldur_core_settings(MASTERMIND_URL="")
    def test_falls_back_to_request_host_when_mastermind_url_is_not_set(self):
        request = self.factory.get("/", HTTP_HOST="localhost:8000")
        url = build_logo_url(LOGO_MAP["KEYCLOAK_ICON"], request)
        self.assertEqual(
            url,
            "http://localhost:8000/api/icons/keycloak_icon/",
        )


class PublicConstanceSettingsTest(test.APITestCase):
    def setUp(self):
        cache.delete("API_CONFIGURATION")

    def test_invitation_disable_multiple_roles_is_exposed(self):
        response = self.client.get("/api/configuration/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("INVITATION_DISABLE_MULTIPLE_ROLES", response.data["WALDUR_CORE"])

    @override_config(INVITATION_ALLOWED_FIELDS=["full_name", "civil_number"])
    def test_invitation_allowed_fields_are_exposed(self):
        response = self.client.get("/api/configuration/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            list(response.data["WALDUR_CORE"]["INVITATION_ALLOWED_FIELDS"]),
            ["full_name", "civil_number"],
        )

    @override_config(MCP_RESOURCE_URLS="https://api.example.com/mcp")
    def test_mcp_resource_urls_are_exposed(self):
        response = self.client.get("/api/configuration/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["WALDUR_CORE"]["MCP_RESOURCE_URLS"],
            "https://api.example.com/mcp",
        )

    @override_waldur_core_settings(SUPPORT_PORTAL_URL="https://static.example.com")
    @override_config(SUPPORT_PORTAL_URL="https://runtime.example.com")
    def test_support_portal_url_is_the_runtime_setting(self):
        response = self.client.get("/api/configuration/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["WALDUR_CORE"]["SUPPORT_PORTAL_URL"],
            "https://runtime.example.com",
        )


class LogoUrlConfigurationTest(test.APITestCase):
    def setUp(self):
        cache.delete("API_CONFIGURATION")
        self.staff = UserFactory(is_staff=True)

    @override_settings(ALLOWED_HOSTS=["*"])
    @override_waldur_core_settings(MASTERMIND_URL="https://public.example.com")
    def test_configuration_logo_urls_ignore_internal_request_host(self):
        self.client.force_login(self.staff)
        self.client.post(
            "/api/override-settings/",
            {"KEYCLOAK_ICON": dummy_image()},
            format="multipart",
        )
        cache.delete("API_CONFIGURATION")

        response = self.client.get(
            "/api/configuration/",
            HTTP_HOST="10.0.49.32:8080",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        logo_url = response.data["WALDUR_CORE"]["KEYCLOAK_ICON"]
        self.assertEqual(
            logo_url,
            "https://public.example.com/api/icons/keycloak_icon/",
        )

    @override_settings(ALLOWED_HOSTS=["*"])
    @override_waldur_core_settings(MASTERMIND_URL="https://public.example.com")
    def test_cached_configuration_keeps_public_logo_urls(self):
        self.client.force_login(self.staff)
        self.client.post(
            "/api/override-settings/",
            {"KEYCLOAK_ICON": dummy_image()},
            format="multipart",
        )
        cache.delete("API_CONFIGURATION")

        internal_response = self.client.get(
            "/api/configuration/",
            HTTP_HOST="10.0.49.32:8080",
        )
        self.assertEqual(
            internal_response.data["WALDUR_CORE"]["KEYCLOAK_ICON"],
            "https://public.example.com/api/icons/keycloak_icon/",
        )

        cached_response = self.client.get(
            "/api/configuration/",
            HTTP_HOST="10.0.49.32:8080",
        )
        self.assertEqual(
            cached_response.data["WALDUR_CORE"]["KEYCLOAK_ICON"],
            "https://public.example.com/api/icons/keycloak_icon/",
        )


class WhitelabelingLogoCacheAndDownscaleTest(test.APITestCase):
    def setUp(self):
        cache.delete("API_CONFIGURATION")
        self.staff = UserFactory(is_staff=True)

    def test_sidebar_logo_downscaled_and_cached_with_etag(self):
        buf = io.BytesIO()
        Image.new("RGB", (1500, 500), (0, 100, 200)).save(buf, format="PNG")
        buf.seek(0)

        upload = SimpleUploadedFile(
            "brand_sidebar.png", buf.read(), content_type="image/png"
        )

        self.client.force_login(self.staff)
        res = self.client.post(
            "/api/override-settings/",
            {"SIDEBAR_LOGO": upload},
            format="multipart",
        )
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/api/icons/sidebar_logo/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        media_queries = [q for q in queries if "media_file" in q["sql"]]
        self.assertEqual(len(media_queries), 1)
        self.assertEqual(response.headers["Cache-Control"], "no-cache")
        self.assertIn("ETag", response.headers)
        etag = response.headers["ETag"]

        img = Image.open(io.BytesIO(response.content))
        self.assertLessEqual(img.width, 600)
        self.assertLessEqual(img.height, 120)

        for header in (etag, f"W/{etag}", f'"other", {etag}'):
            with CaptureQueriesContext(connection) as queries:
                not_modified = self.client.get(
                    "/api/icons/sidebar_logo/", HTTP_IF_NONE_MATCH=header
                )
            media_queries = [q["sql"] for q in queries if "media_file" in q["sql"]]
            self.assertEqual(len(media_queries), 1)
            self.assertNotIn('"media_file"."content"', media_queries[0])
            self.assertEqual(
                not_modified.status_code,
                status.HTTP_304_NOT_MODIFIED,
                msg=f"Expected 304 for If-None-Match: {header}",
            )
            self.assertEqual(not_modified.headers["ETag"], etag)
            self.assertEqual(not_modified.headers["Cache-Control"], "no-cache")

    def test_stale_etag_gets_the_current_logo(self):
        buf = io.BytesIO()
        Image.new("RGB", (300, 60), (0, 100, 200)).save(buf, format="PNG")
        self.client.force_login(self.staff)
        self.client.post(
            "/api/override-settings/",
            {
                "SIDEBAR_LOGO": SimpleUploadedFile(
                    "stale_check.png", buf.getvalue(), content_type="image/png"
                )
            },
            format="multipart",
        )
        current = self.client.get("/api/icons/sidebar_logo/")

        response = self.client.get(
            "/api/icons/sidebar_logo/", HTTP_IF_NONE_MATCH='"outdated"'
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.content, current.content)
        self.assertEqual(response.headers["ETag"], current.headers["ETag"])
        self.assertEqual(response.headers["Content-Type"], "image/png")

    def test_missing_logo_file_returns_404_when_no_default(self):
        with override_config(SIDEBAR_LOGO="deleted_logo.png"):
            response = self.client.get("/api/icons/sidebar_logo/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_missing_favicon_file_falls_back_to_default_image(self):
        with open(DEFAULT_LOGOS["FAVICON"], "rb") as f:
            expected_default = f.read()

        with override_config(FAVICON="deleted_favicon.ico"):
            response = self.client.get("/api/icons/favicon/")
            self.assertEqual(response.status_code, status.HTTP_200_OK)
            self.assertEqual(response.content, expected_default)
            self.assertEqual(response.headers["Cache-Control"], "no-cache")
            self.assertIn("ETag", response.headers)

            not_modified = self.client.get(
                "/api/icons/favicon/", HTTP_IF_NONE_MATCH=response.headers["ETag"]
            )
            self.assertEqual(not_modified.status_code, status.HTTP_304_NOT_MODIFIED)

    def test_unknown_logo_returns_404_not_found(self):
        response = self.client.get("/api/icons/unknown_logo_key/")
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
