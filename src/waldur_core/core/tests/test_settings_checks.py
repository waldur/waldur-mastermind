import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.checks import WARNING, run_checks
from django.test import SimpleTestCase, override_settings

from waldur_core.core.settings_checks import static_settings_are_declared

CONTAINER_SETTINGS = (
    Path(__file__).resolve().parents[4] / "docker/rootfs/etc/waldur/settings.py"
)

# Loads the image's settings file as Django would, without the apps.
PROBE = textwrap.dedent(
    """
    import json, runpy, sys
    from django.conf import settings
    loaded = runpy.run_path(sys.argv[1])
    settings.configure(**{k: v for k, v in loaded.items() if k.isupper()})
    from waldur_core.core.settings_checks import static_settings_are_declared
    print(json.dumps([str(w) for w in static_settings_are_declared(None)]))
    """
)


def changed(section, **values):
    return override_settings(**{section: {**getattr(settings, section), **values}})


def without(section, *keys):
    current = getattr(settings, section)
    return override_settings(
        **{section: {k: v for k, v in current.items() if k not in keys}}
    )


class StaticSettingsChecksTest(SimpleTestCase):
    def check(self, *ids):
        """The warnings, after asserting that they have exactly these ids."""
        warnings = static_settings_are_declared(app_configs=None)
        self.assertEqual([warning.id for warning in warnings], list(ids))
        self.assertTrue(all(warning.level == WARNING for warning in warnings))
        return warnings

    def test_default_settings_give_no_warnings(self):
        self.check()

    def test_the_check_is_registered(self):
        with changed("WALDUR_CORE", NO_SUCH_KEY=1):
            ids = [message.id for message in run_checks()]
        self.assertIn("waldur.settings.W001", ids)

    def test_every_extension_dictionary_is_covered(self):
        self.assertLessEqual(
            {"WALDUR_CORE", "WALDUR_AUTH_SAML2", "WALDUR_INVOICES", "WALDUR_RANCHER"},
            set(settings.DECLARED_SETTINGS),
        )

    def test_unknown_key_of_a_metadata_section_suggests_the_closest_one(self):
        with changed("WALDUR_CORE", INVITATION_LIFETIM=timedelta(days=1)):
            (warning,) = self.check("waldur.settings.W001")
        self.assertIn("WALDUR_CORE['INVITATION_LIFETIM']", warning.msg)
        self.assertEqual(warning.hint, "Did you mean 'INVITATION_LIFETIME'?")

    def test_unknown_key_of_an_extension_suggests_the_closest_one(self):
        with changed("WALDUR_INVOICES", payment_intervall=10):
            (warning,) = self.check("waldur.settings.W001")
        self.assertIn("WALDUR_INVOICES['payment_intervall']", warning.msg)
        self.assertEqual(warning.hint, "Did you mean 'PAYMENT_INTERVAL'?")

    def test_unknown_key_unlike_any_other_gets_no_suggestion(self):
        with changed("WALDUR_CORE", XYZZY=1):
            (warning,) = self.check("waldur.settings.W001")
        self.assertNotIn("Did you mean", warning.hint)

    def test_runtime_setting_in_waldur_core_is_named_as_one(self):
        with changed("WALDUR_CORE", INVITATION_DISABLE_MULTIPLE_ROLES=True):
            (warning,) = self.check("waldur.settings.W002")
        self.assertIn(
            "INVITATION_DISABLE_MULTIPLE_ROLES is a runtime setting", warning.msg
        )

    def test_keys_lost_by_an_assignment_are_named(self):
        with without("WALDUR_INVOICES", "PAYMENT_INTERVAL", "ISSUER_DETAILS"):
            (warning,) = self.check("waldur.settings.W003")
        self.assertIn("WALDUR_INVOICES", warning.msg)
        self.assertIn("ISSUER_DETAILS, PAYMENT_INTERVAL", warning.msg)

    def test_keys_lost_by_a_metadata_section_are_named(self):
        with without("WALDUR_SLURM", "DEFAULT_LIMITS"):
            (warning,) = self.check("waldur.settings.W003")
        self.assertIn("DEFAULT_LIMITS", warning.msg)

    def test_wrong_type_in_an_extension(self):
        for section, key, value in (
            ("WALDUR_INVOICES", "PAYMENT_INTERVAL", "30"),
            ("WALDUR_INVOICES", "PAYMENT_INTERVAL", True),
            ("WALDUR_INVOICES", "PAYMENT_INTERVAL", None),
            ("WALDUR_INVOICES", "ISSUER_DETAILS", "Example Company"),
            ("WALDUR_RANCHER", "READ_ONLY_MODE", "False"),
            ("WALDUR_ANALYTICS", "DAILY_QUOTA_LIFETIME", 31),
            ("WALDUR_AUTH_VALIMO", "USER_PROTECTED_FIELDS", "email"),
        ):
            with self.subTest(key=key, value=value), changed(section, **{key: value}):
                (warning,) = self.check("waldur.settings.W004")
                self.assertIn(f"{section}['{key}']", warning.msg)

    def test_values_that_fit_the_declaration(self):
        for section, key, value in (
            # The default is None, which declares no type.
            ("WALDUR_AUTH_VALIMO", "URL", "https://example.com"),
            ("WALDUR_AUTH_VALIMO", "USER_PROTECTED_FIELDS", ("email",)),
            ("WALDUR_INVOICES", "PAYMENT_INTERVAL", 14),
        ):
            with self.subTest(key=key), changed(section, **{key: value}):
                self.check()

    def test_extension_dictionary_replaced_by_something_else(self):
        with override_settings(WALDUR_INVOICES=None):
            (warning,) = self.check("waldur.settings.W004")
        self.assertIn("WALDUR_INVOICES must be of type dict", warning.msg)

    def test_content_of_a_nested_dictionary_is_not_checked(self):
        with changed("WALDUR_INVOICES", ISSUER_DETAILS={"registry_code": "1"}):
            self.check()
        with changed("WALDUR_CORE", NOTIFICATIONS_PROFILE_CHANGES={"OTHER": 1}):
            self.check()

    def test_no_warning_contains_a_value(self):
        secret = "hunter2-secret"
        with (
            changed("WALDUR_CORE", SITE_NAME=secret, TOKEN_SECRET_X=secret),
            override_settings(
                WALDUR_INVOICES={"PAYMENT_INTERVAL": secret, "TYPO": secret}
            ),
        ):
            warnings = static_settings_are_declared(app_configs=None)
        self.assertEqual(
            {warning.id for warning in warnings},
            {f"waldur.settings.W00{number}" for number in range(1, 5)},
        )
        self.assertNotIn(secret, "".join(map(str, warnings)))


@unittest.skipUnless(CONTAINER_SETTINGS.exists(), "container settings not available")
class ContainerSettingsChecksTest(SimpleTestCase):
    """What a deployment's override.conf.py does to the image's settings."""

    def warnings_for(self, override_conf):
        with tempfile.TemporaryDirectory() as conf_dir:
            Path(conf_dir, "override.conf.py").write_text(
                textwrap.dedent(override_conf)
            )
            result = subprocess.run(
                [sys.executable, "-c", PROBE, str(CONTAINER_SETTINGS)],
                env={
                    **os.environ,
                    "WALDUR_BASE_CONFIG_DIR": conf_dir,
                    "GLOBAL_SECRET_KEY": "test",
                },
                capture_output=True,
                text=True,
                timeout=300,
                check=True,
            )
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_declared_keys_give_no_warnings(self):
        self.assertEqual(
            self.warnings_for(
                """
                WALDUR_CORE['AUTHENTICATION_METHODS'] = ["LOCAL_SIGNIN"]
                WALDUR_CORE['HOMEPORT_SENTRY_ENVIRONMENT'] = 'waldur-production'
                WALDUR_INVOICES['PAYMENT_INTERVAL'] = 14
                """
            ),
            [],
        )

    def test_changes_in_place_and_assignments_are_both_seen(self):
        output = "\n".join(
            self.warnings_for(
                """
                WALDUR_CORE['INVITATION_DISABLE_MULTIPLE_ROLES'] = True
                WALDUR_RANCHER['READ_ONLY_MOD'] = True
                WALDUR_INVOICES = {'PAYMENT_INTERVAL': '14'}
                """
            )
        )
        for warning_id in ("W001", "W002", "W003", "W004"):
            self.assertIn(f"waldur.settings.{warning_id}", output)
