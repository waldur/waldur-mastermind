from dataclasses import dataclass
from typing import Any

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase

from waldur_core.configuration import config, groups, registry
from waldur_core.configuration.groups import (
    SettingsGroup,
    assemble,
    declared_in,
    setting,
)
from waldur_core.configuration.models import (
    Setting,
    SettingLocked,
    SettingRefused,
    Source,
)
from waldur_core.configuration.testing import override_config
from waldur_core.core import settings_groups as core_groups
from waldur_core.core.settings_groups import PatSettings
from waldur_core.structure.settings_groups import SshKeySettings


@dataclass(frozen=True)
class OidcSettings(SettingsGroup, slug="oidc", fieldset="OIDC", prefix="OIDC_"):
    """Reads settings that are declared elsewhere; it is not assembled."""

    client_id: str = setting(default="", help_text="Client ID")
    client_secret: str = setting(default="", secret=True, help_text="Client secret")


class LoadTest(TestCase):
    def test_settings_without_a_value_read_as_their_defaults(self):
        self.assertEqual(PatSettings.load(), PatSettings())

    def test_group_is_read_in_one_query(self):
        Setting.objects.set("PAT_ENABLED", True, source=Source.CLI)
        Setting.objects.set("PAT_MAX_LIFETIME_DAYS", 30, source=Source.CLI)
        with self.assertNumQueries(1):
            pat = PatSettings.load()
        self.assertEqual(pat, PatSettings(enabled=True, max_lifetime_days=30))

    def test_override_config_is_honoured(self):
        with override_config(PAT_MAX_LIFETIME_DAYS=3):
            self.assertEqual(PatSettings.load().max_lifetime_days, 3)
        self.assertEqual(PatSettings.load().max_lifetime_days, 365)

    def test_overridden_settings_are_not_queried(self):
        overridden = PatSettings(enabled=True, max_lifetime_days=3)
        values = {
            key: getattr(overridden, name) for name, key in PatSettings.keys().items()
        }
        with override_config(**values), self.assertNumQueries(0):
            self.assertEqual(PatSettings.load(), overridden)

    def test_secret_is_decrypted_and_kept_out_of_repr(self):
        config.OIDC_CLIENT_ID = "waldur"
        config.OIDC_CLIENT_SECRET = "top-secret"
        self.assertNotIn(
            "top-secret", str(Setting.objects.get(key="OIDC_CLIENT_SECRET").value)
        )
        oidc = OidcSettings.load()
        self.assertEqual(oidc.client_secret, "top-secret")
        self.assertIn("waldur", repr(oidc))
        self.assertNotIn("top-secret", repr(oidc))

    def test_value_of_another_type_reads_as_the_default_and_is_reported_once(self):
        self.addCleanup(groups._reported_keys.discard, "PAT_ENABLED")
        Setting.objects.create(key="PAT_ENABLED", value="false", source=Source.API)
        with self.assertLogs(groups.logger, "WARNING") as logs:
            self.assertIs(PatSettings.load().enabled, False)
            PatSettings.load()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("PAT_ENABLED", logs.output[0])

    def test_restriction_without_a_usable_item_reads_as_the_default(self):
        # An empty list of key types allows every type.
        self.addCleanup(groups._reported_keys.discard, "SSH_KEY_ALLOWED_TYPES")
        default = SshKeySettings().allowed_types
        for stored, expected in (
            ([""], default),
            (["ssh-dss"], default),
            (["ssh-rsa", "ssh-dss"], ("ssh-rsa",)),
            ([], ()),
        ):
            with self.subTest(stored):
                Setting.objects.update_or_create(
                    key="SSH_KEY_ALLOWED_TYPES",
                    defaults={"value": stored, "source": Source.API},
                )
                self.assertEqual(SshKeySettings.load().allowed_types, expected)


class KeyTest(TestCase):
    """A setting whose key does not start with the prefix of its group."""

    @dataclass(frozen=True)
    class Tokens(SettingsGroup, slug="tokens", fieldset="T", prefix="PAT_"):
        max_lifetime_days: int = setting(default=365, help_text="h")
        api_limit: int = setting(
            key="API_TOKEN_MAX_LIFETIME_MINUTES", default=0, help_text="h"
        )

    def test_it_is_read_and_written_by_its_own_key(self):
        self.assertEqual(
            self.Tokens.keys(),
            {
                "max_lifetime_days": "PAT_MAX_LIFETIME_DAYS",
                "api_limit": "API_TOKEN_MAX_LIFETIME_MINUTES",
            },
        )
        self.Tokens.change({"api_limit": 60}, source=Source.CLI)
        self.assertEqual(config.API_TOKEN_MAX_LIFETIME_MINUTES, 60)
        self.assertEqual(self.Tokens.load().api_limit, 60)

    def test_it_is_declared_by_its_own_key(self):
        assembled = assemble(
            [self.Tokens], config={}, choices={}, fieldsets={}, public=()
        )
        self.assertEqual(
            list(assembled["CONSTANCE_CONFIG"]),
            ["PAT_MAX_LIFETIME_DAYS", "API_TOKEN_MAX_LIFETIME_MINUTES"],
        )


class ChangeTest(TestCase):
    def test_fields_are_stored_with_who_changed_them(self):
        PatSettings.change(
            {"enabled": True, "max_lifetime_days": 30},
            source=Source.CLI,
            source_detail="setup",
        )
        self.assertEqual(
            PatSettings.load(), PatSettings(enabled=True, max_lifetime_days=30)
        )
        self.assertEqual(
            set(Setting.objects.values_list("key", "source", "source_detail")),
            {
                ("PAT_ENABLED", "cli", "setup"),
                ("PAT_MAX_LIFETIME_DAYS", "cli", "setup"),
            },
        )

    def test_no_field_is_changed_if_one_is_locked(self):
        Setting.objects.set(
            "PAT_MAX_TOKENS_PER_USER",
            7,
            source=Source.DEPLOYMENT,
            locked=True,
            managed_by="whitelabeling.yaml",
        )
        before = PatSettings.load()
        # The locked one last, after the other has been written.
        with self.assertRaises(SettingLocked):
            PatSettings.change(
                {"max_acl_entries": 3, "max_tokens_per_user": 9}, source=Source.API
            )
        self.assertEqual(PatSettings.load(), before)
        self.assertFalse(Setting.objects.filter(key="PAT_MAX_ACL_ENTRIES").exists())

    def test_none_resets_a_field(self):
        PatSettings.change({"max_lifetime_days": 30}, source=Source.CLI)
        PatSettings.change({"max_lifetime_days": None}, source=Source.CLI)
        self.assertEqual(PatSettings.load().max_lifetime_days, 365)

    def test_unknown_field_and_wrong_type_are_refused(self):
        for changes, error in (
            ({"enabled": True, "max_lifetme_days": 30}, TypeError),
            ({"enabled": True, "max_lifetime_days": "30"}, SettingRefused),
        ):
            with self.subTest(changes), self.assertRaises(error):
                PatSettings.change(changes, source=Source.CLI)
        self.assertFalse(Setting.objects.exists())


@dataclass(frozen=True)
class SampleSettings(SettingsGroup, slug="sample", fieldset="Sample", prefix="X_"):
    mode: str = setting(
        default="a", help_text="Mode", choices=[("a", "A"), ("b", "B")], public=True
    )
    token: str = setting(default="", help_text="Token", secret=True)


@dataclass(frozen=True)
class SameKeySettings(SettingsGroup, slug="other", fieldset="Other", prefix="X_"):
    token: str = setting(default="", help_text="Token")


@dataclass(frozen=True)
class SameSlugSettings(SettingsGroup, slug="sample", fieldset="Other", prefix="Y_"):
    size: int = setting(default=1, help_text="Size")


class AssembleTest(SimpleTestCase):
    def assemble(self, *settings_groups, **declarations):
        empty: dict[str, Any] = {
            "config": {},
            "choices": {},
            "fieldsets": {},
            "public": (),
        }
        return assemble(settings_groups, **(empty | declarations))

    def test_groups_are_added_to_the_other_declarations(self):
        fieldsets = {"Sample": ("X_OLD",), "Last": ("Y_OLD",)}
        result = self.assemble(
            SampleSettings,
            config={"X_OLD": (1, "Old"), "Y_OLD": (2, "Old")},
            fieldsets=fieldsets,
            public=("Y_OLD",),
        )
        self.assertEqual(
            result["CONSTANCE_CONFIG"],
            {
                "X_OLD": (1, "Old"),
                "Y_OLD": (2, "Old"),
                "X_MODE": ("a", "Mode", registry.CHOICE_FIELD_TYPE),
                "X_TOKEN": ("", "Token", registry.SECRET_FIELD_TYPE),
            },
        )
        self.assertEqual(
            result["CONSTANCE_CONFIG_CHOICES"], {"X_MODE": (("a", "A"), ("b", "B"))}
        )
        self.assertEqual(
            list(result["CONSTANCE_CONFIG_FIELDSETS"].items()),
            [("Sample", ("X_OLD", "X_MODE", "X_TOKEN")), ("Last", ("Y_OLD",))],
        )
        self.assertEqual(result["PUBLIC_CONSTANCE_SETTINGS"], ("Y_OLD", "X_MODE"))
        self.assertEqual(fieldsets["Sample"], ("X_OLD",))

    def test_a_setting_can_be_shown_in_another_section(self):
        @dataclass(frozen=True)
        class TwoSections(SettingsGroup, slug="two", fieldset="First", prefix=""):
            z_shown: bool = setting(default=True, help_text="Shown")
            z_moved: bool = setting(default=True, fieldset="Last", help_text="Moved")

        result = self.assemble(TwoSections, fieldsets={"Last": ("Y_OLD",)})
        self.assertEqual(
            result["CONSTANCE_CONFIG_FIELDSETS"],
            {"Last": ("Y_OLD", "Z_MOVED"), "First": ("Z_SHOWN",)},
        )

    def test_every_group_of_a_module_is_found(self):
        declared = declared_in(core_groups)
        self.assertIn(PatSettings, declared)
        # Imported by the module, not declared in it.
        self.assertNotIn(SettingsGroup, declared)

    def test_key_declared_twice_is_named(self):
        with self.assertRaisesRegex(ImproperlyConfigured, "X_TOKEN"):
            self.assemble(SampleSettings, SameKeySettings)
        with self.assertRaisesRegex(ImproperlyConfigured, "X_TOKEN"):
            self.assemble(SampleSettings, config={"X_TOKEN": ("", "Token")})

    def test_shared_slug_is_named(self):
        with self.assertRaisesRegex(ImproperlyConfigured, "slug sample"):
            self.assemble(SampleSettings, SameSlugSettings)

    def test_incomplete_declarations_are_refused(self):
        class NotADataclass(SettingsGroup, slug="a", fieldset="A", prefix="A_"):
            size: int = setting(default=1, help_text="Size")

        @dataclass(frozen=True)
        class PlainDefault(SettingsGroup, slug="b", fieldset="B", prefix="B_"):
            size: int = 1

        for group in (NotADataclass, PlainDefault):
            with self.subTest(group), self.assertRaises(ImproperlyConfigured):
                self.assemble(group)

    def test_secret_setting_cannot_be_public(self):
        with self.assertRaises(TypeError):
            setting(default="", help_text="Token", secret=True, public=True)
