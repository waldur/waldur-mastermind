"""The rule of a setting is declared once, in its group, and holds for whoever
writes it. PAT_MAX_LIFETIME_DAYS stands for every setting with limits."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from waldur_core.configuration import config, registry
from waldur_core.configuration import models as configuration_models
from waldur_core.configuration.forms import SettingsForm
from waldur_core.configuration.groups import SettingsGroup, assemble, setting
from waldur_core.configuration.models import Setting, SettingRefused, Source
from waldur_core.configuration.rules import SettingRule
from waldur_core.configuration.signals import setting_updated
from waldur_core.core.settings_groups import PatSettings
from waldur_core.structure.tests.factories import UserFactory

KEY = "PAT_MAX_LIFETIME_DAYS"


def store_past_the_rules(key, value):
    """As a value stored before the setting had a rule."""
    Setting.objects.update_or_create(
        key=key, defaults={"value": value, "source": Source.API}
    )


class SettingRuleTest(SimpleTestCase):
    def test_limits_include_their_ends(self):
        rule = SettingRule(int, min_value=1, max_value=3)
        for value, errors in (
            (0, ["Must be at least 1."]),
            (1, []),
            (3, []),
            (4, ["Must be at most 3."]),
            ("2", ["Has the wrong type."]),
            (True, ["Has the wrong type."]),
        ):
            with self.subTest(value):
                self.assertEqual(rule.errors(value), errors)

    def test_choices(self):
        rule = SettingRule(str, choices=(("a", "A"), ("b", "B")))
        self.assertEqual(rule.errors("b"), [])
        self.assertEqual(rule.errors("c"), ["Must be one of the choices."])


class DeclarationTest(SimpleTestCase):
    def test_a_default_outside_the_limits_is_named_at_startup(self):
        @dataclass(frozen=True)
        class Sample(SettingsGroup, slug="s", fieldset="S", prefix="X_"):
            size: int = setting(default=0, min_value=1, help_text="Size")

        with self.assertRaisesRegex(ImproperlyConfigured, "X_SIZE"):
            assemble([Sample], config={}, choices={}, fieldsets={}, public=())

    def test_only_whole_numbers_have_limits(self):
        for default in ("", True):
            with self.subTest(default), self.assertRaises(TypeError):
                setting(default=default, min_value=1, help_text="Size")

    def test_limits_must_be_whole_numbers_in_order(self):
        bad_limits: tuple[dict[str, Any], ...] = (
            {"min_value": True},
            {"max_value": False},
            {"min_value": 1.5},
            {"max_value": "10"},
        )
        for kwargs in bad_limits:
            with self.subTest(kwargs), self.assertRaises(TypeError):
                setting(default=1, help_text="Size", **kwargs)
        with self.assertRaises(ValueError):
            setting(default=5, min_value=10, max_value=5, help_text="Size")

    def test_a_secret_setting_cannot_have_a_validator(self):
        with self.assertRaises(TypeError):
            setting(default="", secret=True, validator=print, help_text="Token")

    def test_unsupported_type_and_bad_choice_default_fail_at_startup(self):
        @dataclass(frozen=True)
        class FloatGroup(SettingsGroup, slug="f", fieldset="F", prefix="F_"):
            ratio: float = setting(default=1.0, help_text="Ratio")

        @dataclass(frozen=True)
        class BadChoiceGroup(SettingsGroup, slug="c", fieldset="C", prefix="C_"):
            mode: str = setting(
                default="z", choices=[("a", "A"), ("b", "B")], help_text="Mode"
            )

        with self.assertRaisesRegex(ImproperlyConfigured, "F_RATIO"):
            assemble([FloatGroup], config={}, choices={}, fieldsets={}, public=())
        with self.assertRaisesRegex(ImproperlyConfigured, "C_MODE"):
            assemble([BadChoiceGroup], config={}, choices={}, fieldsets={}, public=())


class StoreTest(TestCase):
    def test_a_refused_value_is_not_stored(self):
        for value in (-5, 0, 1_000_001, "30"):
            with self.subTest(value):
                with self.assertRaises(SettingRefused) as refused:
                    Setting.objects.set(KEY, value, source=Source.CLI)
                self.assertEqual(list(refused.exception.detail), [KEY])
                with self.assertRaises(SettingRefused):
                    setattr(config, KEY, value)
        self.assertFalse(Setting.objects.exists())

    def test_a_group_change_stores_nothing_if_one_value_is_refused(self):
        received = []

        def record(sender, **kwargs):
            received.append(kwargs["key"])

        setting_updated.connect(record)
        self.addCleanup(setting_updated.disconnect, record)

        with self.assertRaises(SettingRefused) as refused:
            PatSettings.change(
                {
                    "max_acl_entries": 3,
                    "max_lifetime_days": -5,
                    "max_tokens_per_user": -1,
                },
                source=Source.CLI,
            )
        self.assertEqual(
            set(refused.exception.detail),
            {"PAT_MAX_LIFETIME_DAYS", "PAT_MAX_TOKENS_PER_USER"},
        )
        self.assertFalse(Setting.objects.exists())
        self.assertEqual(received, [])

    def test_zero_is_allowed_for_pat_counts_and_negative_is_refused(self):
        for key in (
            "PAT_MAX_TOKENS_PER_USER",
            "PAT_MAX_ACL_ENTRIES",
            "PAT_MAX_AUDIT_EVENTS_PER_HOUR",
        ):
            with self.subTest(key):
                Setting.objects.set(key, 0, source=Source.CLI)
                self.assertEqual(getattr(config, key), 0)
                with self.assertRaises(SettingRefused):
                    Setting.objects.set(key, -1, source=Source.CLI)

    def test_equal_values_of_another_numeric_or_bool_type_are_refused(self):
        # False == 0, True == 1, 365 == 365.0 in Python, but they differ in JSON
        # and in typed groups.
        with self.assertRaises(SettingRefused):
            Setting.objects.set("PAT_ENABLED", 0, source=Source.CLI)
        with self.assertRaises(SettingRefused):
            PatSettings.change({"enabled": 0}, source=Source.CLI)
        self.assertFalse(Setting.objects.exists())

        Setting.objects.set("PAT_ENABLED", True, source=Source.CLI)
        for bad in (1, 1.0):
            with self.subTest(bad), self.assertRaises(SettingRefused):
                setattr(config, "PAT_ENABLED", bad)
        self.assertIs(PatSettings.load().enabled, True)

        Setting.objects.set("PAT_MAX_TOKENS_PER_USER", 0, source=Source.CLI)
        for bad in (False, 0.0):
            with self.subTest(bad), self.assertRaises(SettingRefused):
                setattr(config, "PAT_MAX_TOKENS_PER_USER", bad)
        self.assertEqual(PatSettings.load().max_tokens_per_user, 0)

        for bad in (365.0, Decimal("365")):
            with self.subTest(bad), self.assertRaises(SettingRefused):
                setattr(config, KEY, bad)
        self.assertEqual(PatSettings.load().max_lifetime_days, 365)

    def test_a_stored_value_outside_the_limits_keeps_working(self):
        store_past_the_rules(KEY, -5)

        self.assertEqual(PatSettings.load().max_lifetime_days, -5)
        setattr(config, KEY, -5)
        with self.assertRaises(SettingRefused):
            setattr(config, KEY, -6)
        self.assertEqual(getattr(config, KEY), -5)

    def test_a_stored_value_outside_the_limits_can_be_reset(self):
        store_past_the_rules(KEY, -5)

        Setting.objects.set(KEY, None, source=Source.CLI)

        self.assertEqual(getattr(config, KEY), 365)

    def test_settings_outside_groups_have_no_rule(self):
        with override_settings(
            CONSTANCE_CONFIG={**settings.CONSTANCE_CONFIG, "UNGROUPED": ("", "Text")}
        ):
            Setting.objects.set("UNGROUPED", 5, source=Source.CLI)
            self.assertEqual(config.UNGROUPED, 5)


class ValidatorTest(TestCase):
    """A check declared as a function, on a setting that has one."""

    KEY = "VERSION_UPDATE_NOTIFICATION_EMAILS"

    def test_a_value_it_refuses_is_not_stored(self):
        with self.assertRaises(SettingRefused) as refused:
            Setting.objects.set(self.KEY, "ops@example.com, ops", source=Source.CLI)
        self.assertIn("Invalid email address: ops", str(refused.exception))
        self.assertFalse(Setting.objects.filter(key=self.KEY).exists())

    def test_a_value_it_accepts_is_stored(self):
        Setting.objects.set(self.KEY, "ops@example.com", source=Source.CLI)
        self.assertEqual(getattr(config, self.KEY), "ops@example.com")

    def test_a_stored_value_it_refuses_does_not_block_other_settings(self):
        Setting.objects.create(key=self.KEY, value="ops", source=Source.API)
        user = UserFactory(is_staff=True)
        client = APIClient()
        client.force_authenticate(user)
        response = client.post(
            "/api/override-settings/",
            {self.KEY: "ops", "SITE_NAME": "Portal"},
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(config.SITE_NAME, "Portal")


@override_settings(CONFIGURATION_IN_MEMORY=True)
class InMemoryTest(SimpleTestCase):
    def tearDown(self):
        configuration_models._memory.clear()

    def test_a_group_change_stores_nothing_if_one_value_is_refused(self):
        with self.assertRaises(SettingRefused) as refused:
            PatSettings.change(
                {
                    "max_acl_entries": 3,
                    "max_lifetime_days": -5,
                    "max_tokens_per_user": -1,
                },
                source=Source.CLI,
            )
        self.assertEqual(
            set(refused.exception.detail),
            {"PAT_MAX_LIFETIME_DAYS", "PAT_MAX_TOKENS_PER_USER"},
        )
        self.assertEqual(PatSettings.load(), PatSettings())

    def test_set_many_stores_nothing_if_a_key_is_unknown(self):
        with self.assertRaises(AttributeError):
            Setting.objects.set_many(
                {"PAT_MAX_ACL_ENTRIES": 3, "NO_SUCH_SETTING": 1}, source=Source.CLI
            )
        self.assertEqual(configuration_models._memory, {})

    def test_equal_values_of_another_numeric_or_bool_type_are_refused(self):
        with self.assertRaises(SettingRefused):
            PatSettings.change({"enabled": 0}, source=Source.CLI)
        self.assertEqual(configuration_models._memory, {})


class SettingsApiTest(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(UserFactory(is_staff=True))

    def post(self, **payload):
        return self.client.post("/api/override-settings/", payload, format="json")

    def test_a_refused_value_is_reported_and_nothing_is_saved(self):
        response = self.post(PAT_MAX_LIFETIME_DAYS=-5, SITE_NAME="Changed")

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json(), {KEY: ["Must be at least 1."]})
        self.assertFalse(Setting.objects.exists())

    def test_a_stored_value_outside_the_limits_does_not_block_other_settings(self):
        store_past_the_rules(KEY, -5)

        response = self.post(PAT_MAX_LIFETIME_DAYS=-5, SITE_NAME="Changed")

        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(config.SITE_NAME, "Changed")
        self.assertEqual(getattr(config, KEY), -5)


class SettingsAdminTest(TestCase):
    def setUp(self):
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))
        self.url = reverse("admin:configuration_setting_changelist")

    def post(self, **changes):
        """Post the page as a browser does, with ``changes`` typed into it."""
        page = self.client.get(self.url).context["form"]
        posted = {}
        for name, field in page.fields.items():
            value = page[name].value()
            if field.disabled or value is None or value is False:
                continue
            if value is True:
                posted[name] = "on"
            elif isinstance(value, str | int):
                posted[name] = value
        return self.client.post(self.url, posted | changes)

    def test_a_refused_value_is_reported_next_to_its_field(self):
        response = self.post(PAT_MAX_LIFETIME_DAYS=-5, SITE_NAME="Changed")

        self.assertEqual(
            response.context["form"].errors, {KEY: ["Must be at least 1."]}
        )
        self.assertFalse(Setting.objects.filter(key__in=[KEY, "SITE_NAME"]).exists())

    def test_a_stored_value_outside_the_limits_does_not_block_other_settings(self):
        store_past_the_rules(KEY, -5)

        response = self.post(SITE_NAME="Changed")

        self.assertEqual(response.status_code, 302)
        self.assertEqual(config.SITE_NAME, "Changed")
        self.assertEqual(getattr(config, KEY), -5)

    def test_a_locked_value_outside_the_limits_is_not_checked(self):
        store_past_the_rules(KEY, -5)
        Setting.objects.filter(key=KEY).update(locked=True, managed_by="a.yaml")

        form = SettingsForm(data={}, initial=Setting.objects.values_with_defaults())
        form.full_clean()

        self.assertNotIn(KEY, form.errors)


class ChoicesRuleTest(TestCase):
    def setUp(self):
        self.key = "X_MODE"
        assembled = assemble(
            [self._group()],
            config=settings.CONSTANCE_CONFIG,
            choices=settings.CONSTANCE_CONFIG_CHOICES,
            fieldsets=settings.CONSTANCE_CONFIG_FIELDSETS,
            public=settings.PUBLIC_CONSTANCE_SETTINGS,
        )
        assembled["CONFIGURATION_RULES"] = {
            **registry.rules(),
            **assembled["CONFIGURATION_RULES"],
        }
        override = override_settings(**assembled)
        override.enable()
        self.addCleanup(override.disable)

    @staticmethod
    def _group():
        @dataclass(frozen=True)
        class SampleChoices(
            SettingsGroup, slug="sample-choices", fieldset="Sample", prefix="X_"
        ):
            mode: str = setting(
                default="a", choices=[("a", "A"), ("b", "B")], help_text="Mode"
            )

        return SampleChoices

    def test_unknown_choice_is_refused_and_stored_retired_choice_does_not_block(self):
        with self.assertRaises(SettingRefused):
            Setting.objects.set(self.key, "retired", source=Source.CLI)

        store_past_the_rules(self.key, "retired")

        # Store accepts the already stored choice, refuses another invalid one.
        Setting.objects.set(self.key, "retired", source=Source.CLI)
        with self.assertRaises(SettingRefused):
            Setting.objects.set(self.key, "other-bad", source=Source.CLI)

        # Settings API accepts the already stored choice alongside another change,
        # and refuses a different unknown choice.
        client = APIClient()
        client.force_authenticate(UserFactory(is_staff=True))
        ok = client.post(
            "/api/override-settings/",
            {self.key: "retired", "SITE_NAME": "Changed"},
            format="json",
        )
        self.assertEqual(ok.status_code, 200, ok.content)
        self.assertEqual(config.SITE_NAME, "Changed")
        self.assertEqual(getattr(config, self.key), "retired")

        bad = client.post(
            "/api/override-settings/",
            {self.key: "other-bad"},
            format="json",
        )
        self.assertEqual(bad.status_code, 400)

        # Django admin keeps the stored retired choice without blocking other settings.
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))
        url = reverse("admin:configuration_setting_changelist")
        page = self.client.get(url).context["form"]
        posted = {}
        for name, field in page.fields.items():
            value = page[name].value()
            if field.disabled or value is None or value is False:
                continue
            if value is True:
                posted[name] = "on"
            elif isinstance(value, str | int):
                posted[name] = value
        response = self.client.post(url, posted | {"SITE_NAME": "Admin changed"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(config.SITE_NAME, "Admin changed")
        self.assertEqual(getattr(config, self.key), "retired")
