"""Settings of every type mean the same in a typed group as in an entry of
``CONSTANCE_CONFIG``: each test declares a setting both ways and compares."""

import json
from collections.abc import Mapping
from contextlib import redirect_stdout
from dataclasses import dataclass, fields
from datetime import date
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Any
from unittest import mock

import yaml
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from PIL import Image
from rest_framework.test import APIClient

from waldur_core.configuration import config, groups, registry
from waldur_core.configuration import models as configuration_models
from waldur_core.configuration.forms import SettingsForm
from waldur_core.configuration.groups import SettingsGroup, assemble, setting
from waldur_core.configuration.models import Setting, SettingRefused, Source
from waldur_core.configuration.rules import SettingKind
from waldur_core.configuration.testing import override_config
from waldur_core.core.logos import LOGO_MAP, build_logo_url
from waldur_core.structure.tests.factories import UserFactory

COLORS = [("red", "Red"), ("green", "Green"), ("blue", "Blue")]


@dataclass(frozen=True)
class Sample(SettingsGroup, slug="sample", fieldset="Sample", prefix="NEW_"):
    color: str = setting(default="#307300", kind=SettingKind.COLOR, help_text="h")
    email: str = setting(default="", kind=SettingKind.EMAIL, help_text="h")
    html: str = setting(default="", kind=SettingKind.HTML, help_text="h")
    issue_key: str = setting(
        default="WLD", kind=SettingKind.ISSUE_KEY_PREFIX, help_text="h"
    )
    markdown: str = setting(default="", kind=SettingKind.MARKDOWN, help_text="h")
    non_empty: str = setting(default="a_", kind=SettingKind.NON_EMPTY, help_text="h")
    text: str = setting(default="", kind=SettingKind.TEXT, help_text="h")
    url: str = setting(default="", kind=SettingKind.URL, help_text="h")
    countries: tuple[str, ...] = setting(
        default=("EE", "LV"), kind=SettingKind.COUNTRY_LIST, help_text="h"
    )
    names: tuple[str, ...] = setting(default=("root",), help_text="h")
    colors: tuple[str, ...] = setting(default=("red",), choices=COLORS, help_text="h")
    options: Mapping[str, Any] = setting(
        default={"a": {"b": ["c"]}}, help_text="h", public=True
    )
    slides: tuple[Mapping[str, Any], ...] = setting(default=(), help_text="h")
    logo: str = setting(default="", kind=SettingKind.IMAGE, help_text="h")
    logos: Mapping[str, str] = setting(
        default={}, kind=SettingKind.MULTILINGUAL_IMAGE, help_text="h"
    )
    # Not compared with an old declaration: old lists hold numbers as text.
    days: tuple[int, ...] = setting(default=(7, 1), help_text="h")


# The same settings, declared the old way.
OLD: dict[str, tuple[Any, ...]] = {
    "COLOR": ("#307300", "h", "color_field"),
    "EMAIL": ("", "h", "email_field"),
    "HTML": ("", "h", "html_field"),
    "ISSUE_KEY": ("WLD", "h", "issue_key_prefix_field"),
    "MARKDOWN": ("", "h", "markdown_field"),
    "NON_EMPTY": ("a_", "h", "non_empty_field"),
    "TEXT": ("", "h", "text_field"),
    "URL": ("", "h", "url_field"),
    "COUNTRIES": (["EE", "LV"], "h", "country_list_field"),
    "NAMES": (["root"], "h", "list_field"),
    "COLORS": (["red"], "h", "multiple_choice_field"),
    "OPTIONS": ({"a": {"b": ["c"]}}, "h", "dict_field"),
    "SLIDES": ([], "h", "json_list_field"),
    "LOGO": ("", "h", "image_field"),
    "LOGOS": ({}, "h", "multilingual_image_field"),
}

TEXTS = (
    "",
    "  ",
    "plain",
    " padded ",
    "two\nlines",
    "ABC",
    "abc",
    "ABCDEF",
    "#fff",
    "#zzzzzz",
    "red",
    "a@example.com",
    "a@",
    "https://example.com/x",
    "example.com",
    "ftp://example.com",
    "wss://example.com",
    "<b>x</b>",
    5,
    True,
    None,
    ["a"],
)
LISTS = ([], ["red"], ["blue", "green"], ["red", "red"], ["EE", "pink"], [""], None)
JSON_OBJECTS = ({}, {"x": 1}, {"x": {"y": [1, None]}}, '{"x": 1}', "{", "", None)
JSON_LISTS = ([], [{"x": 1}], '[{"x": 1}]', "[", "", None)

VALUES = {
    **dict.fromkeys(
        ("COLOR", "EMAIL", "HTML", "ISSUE_KEY", "MARKDOWN", "NON_EMPTY", "TEXT", "URL"),
        TEXTS,
    ),
    **dict.fromkeys(("COUNTRIES", "NAMES", "COLORS"), (*LISTS, "red", 5, [{}])),
    "OPTIONS": JSON_OBJECTS,
    "SLIDES": JSON_LISTS,
    # Uploads are compared in ImageTest.
    "LOGO": ("", "logo.png", None),
    "LOGOS": (
        {},
        {"de": "de.png", "et": "et.png"},
        {"de": "de.png", "et": None},
        {"de": "de.png", "et": ""},
        {"a-language-code": "x.png"},
        '{"de": "de.png", "et": null}',
        "{",
        "",
        None,
    ),
}


def declare_both_ways():
    names = {f"OLD_{name}": entry for name, entry in OLD.items()}
    fieldsets = {
        **settings.CONSTANCE_CONFIG_FIELDSETS,
        "Old": tuple(names),
    }
    assembled = assemble(
        [Sample],
        config={**settings.CONSTANCE_CONFIG, **names},
        choices={**settings.CONSTANCE_CONFIG_CHOICES, "OLD_COLORS": COLORS},
        fieldsets=fieldsets,
        public=settings.PUBLIC_CONSTANCE_SETTINGS,
    )
    assembled["CONFIGURATION_RULES"] = {
        **registry.rules(),
        **assembled["CONFIGURATION_RULES"],
    }
    return override_settings(**assembled)


class SampleMixin(SimpleTestCase):
    def setUp(self):
        super().setUp()
        override = declare_both_ways()
        override.enable()
        self.addCleanup(override.disable)


def comparable(value):
    """A multiple choice is stored in no particular order, and its empty choice,
    which used to be stored, stands for none. So does a language without an image."""
    if isinstance(value, dict):
        return {name: item for name, item in value.items() if item not in (None, "")}
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return sorted(item for item in value if item)
    return value


def as_posted(form):
    """What a browser posts if nothing is changed on the page."""
    posted = {}
    for name, field in form.fields.items():
        value = form[name].value()
        if not field.disabled and value is not None and value is not False:
            posted[name] = "on" if value is True else value
    return posted


class SameAsBeforeTest(SampleMixin, TestCase):
    maxDiff = None

    def setUp(self):
        super().setUp()
        self.staff = UserFactory(is_staff=True, is_superuser=True)

    def compare(self, write):
        """``write(key, value)`` a value both ways: it has to be accepted or
        refused alike, and to read the same afterwards."""
        # Without the other settings, whose fields every write would build.
        sample = {
            key: entry
            for key, entry in registry.definitions().items()
            if key.startswith(("OLD_", "NEW_"))
        }
        seen = set()
        with mock.patch.object(registry, "definitions", return_value=sample):
            for name, values in VALUES.items():
                for value in values:
                    with self.subTest(name, value=value):
                        outcomes = []
                        for key in (f"OLD_{name}", f"NEW_{name}"):
                            Setting.objects.all().delete()
                            accepted = write(key, value)
                            outcomes.append(
                                (accepted, comparable(getattr(config, key)))
                            )
                        self.assertEqual(outcomes[1], outcomes[0])
                        seen.add(outcomes[1][0])
        self.assertEqual(seen, {True, False})

    def test_settings_api(self):
        client = APIClient()
        client.force_authenticate(self.staff)

        def write(key, value):
            response = client.post(
                "/api/override-settings/", {key: value}, format="json"
            )
            self.assertIn(response.status_code, (200, 400))
            return response.status_code == 200

        self.compare(write)

    def test_override_settings_command(self):
        def write(key, value):
            output = StringIO()
            with NamedTemporaryFile("w", suffix=".yaml") as file:
                yaml.safe_dump({key: value}, file)
                file.flush()
                call_command("override_settings", file.name, stdout=output)
            return "Failed to save" not in output.getvalue()

        self.compare(write)

    def test_django_admin(self):
        def write(key, value):
            if value is None:
                typed = ""
            elif isinstance(value, dict) or (value and value == [{"x": 1}]):
                typed = json.dumps(value)
            elif isinstance(value, list) and not key.endswith("COLORS"):
                typed = ", ".join(map(str, value))
            elif isinstance(value, list):
                typed = value
            else:
                typed = str(value)
            initial = Setting.objects.values_with_defaults()
            page = as_posted(SettingsForm(initial=initial))
            form = SettingsForm(data=page | {key: typed}, initial=initial)
            if not form.is_valid():
                return False
            form.save()
            return True

        self.compare(write)

    def test_saving_the_admin_page_unchanged_stores_nothing(self):
        self.client.force_login(self.staff)
        url = reverse("admin:configuration_setting_changelist")
        page = self.client.get(url).context["form"]

        response = self.client.post(url, as_posted(page))

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Setting.objects.filter(key__startswith="NEW_").exists())


class DescriptionTest(SampleMixin):
    maxDiff = None

    def test_metadata_is_the_same(self):
        sections = {
            section["description"]: section["items"]
            for section in APIClient().get("/api/metadata/settings/").json()["settings"]
        }
        old = {item["key"].removeprefix("OLD_"): item for item in sections["Old"]}
        new = {item["key"].removeprefix("NEW_"): item for item in sections["Sample"]}
        self.assertEqual(new.pop("DAYS")["type"], "list_field")
        self.assertEqual(new.keys(), old.keys())
        for name in old:
            with self.subTest(name):
                self.assertEqual(new[name] | {"key": name}, old[name] | {"key": name})

    def test_printed_description_is_the_same(self):
        with (
            override_settings(
                CONSTANCE_CONFIG_FIELDSETS={"S": tuple(f"OLD_{name}" for name in OLD)}
            ),
            redirect_stdout(StringIO()) as old,
        ):
            call_command("print_settings_description")
        with (
            override_settings(
                CONSTANCE_CONFIG_FIELDSETS={"S": tuple(f"NEW_{name}" for name in OLD)}
            ),
            redirect_stdout(StringIO()) as new,
        ):
            call_command("print_settings_description")
        self.assertEqual(
            new.getvalue().replace("NEW_", ""), old.getvalue().replace("OLD_", "")
        )

    def test_every_type_in_use_is_compared(self):
        declared = {registry.field_type(key) for key in Sample.keys().values()}
        in_use = {
            field_type
            for field_type in map(registry.field_type, registry.definitions())
            if isinstance(field_type, str)
        }
        self.assertEqual(
            in_use - declared,
            {
                registry.SECRET_FIELD_TYPE,
                registry.CHOICE_FIELD_TYPE,
            },
        )


def png(color):
    content = BytesIO()
    Image.new("RGB", (2, 2), color).save(content, "PNG")
    return content.getvalue()


RED, GREEN, BLUE = png("red"), png("green"), png("blue")


class ImageTest(SampleMixin, TestCase):
    """Uploading, replacing and clearing an image, declared either way."""

    def setUp(self):
        super().setUp()
        staff = UserFactory(is_staff=True, is_superuser=True)
        self.api = APIClient()
        self.api.force_authenticate(staff)
        self.client.force_login(staff)
        self.admin_url = reverse("admin:configuration_setting_changelist")

    def post_to_api(self, payload, expected=200, **kwargs):
        response = self.api.post("/api/override-settings/", payload, **kwargs)
        self.assertEqual(response.status_code, expected, response.content)

    def admin_page(self):
        response = self.client.get(self.admin_url)
        return response.content.decode(), as_posted(response.context["form"])

    def post_to_admin(self, **changes):
        response = self.client.post(self.admin_url, self.admin_page()[1] | changes)
        self.assertEqual(response.status_code, 302)

    def stored(self, key):
        """The content of the image stored for ``key``, or of each language."""
        value = getattr(config, key)
        if isinstance(value, dict):
            return {
                language: default_storage.open(path).read()
                for language, path in value.items()
            }
        return default_storage.open(value).read() if value else value

    def upload(self, content, name="logo.png"):
        return SimpleUploadedFile(name, content, "image/png")

    def test_settings_api(self):
        for key in ("OLD_LOGO", "NEW_LOGO"):
            with self.subTest(key):
                self.post_to_api({key: self.upload(RED)}, format="multipart")
                self.assertEqual(self.stored(key), RED)
                self.post_to_api({key: self.upload(GREEN)}, format="multipart")
                self.assertEqual(self.stored(key), GREEN)
                self.post_to_api({key: self.upload(b"text")}, 400, format="multipart")
                self.assertEqual(self.stored(key), GREEN)
                self.post_to_api({key: None}, format="json")
                self.assertEqual(self.stored(key), "")

    def test_settings_api_with_one_language(self):
        for key in ("OLD_LOGOS", "NEW_LOGOS"):
            with self.subTest(key):
                self.post_to_api(
                    {f"{key}[de]": self.upload(RED), f"{key}[et]": self.upload(GREEN)},
                    format="multipart",
                )
                self.assertEqual(self.stored(key), {"de": RED, "et": GREEN})
                kept = getattr(config, key)["et"]
                self.post_to_api(
                    {f"{key}[de]": self.upload(BLUE), f"{key}[et]": kept},
                    format="multipart",
                )
                self.assertEqual(self.stored(key), {"de": BLUE, "et": GREEN})
                self.post_to_api({key: {"de": None, "et": kept}}, format="json")
                self.assertEqual(self.stored(key), {"et": GREEN})
                self.post_to_api({key: {}}, format="json")
                self.assertEqual(self.stored(key), {})

    def test_django_admin(self):
        for key in ("OLD_LOGO", "NEW_LOGO"):
            with self.subTest(key):
                self.assertNotIn(f"{key}-clear", self.admin_page()[0])
                self.post_to_admin(**{key: self.upload(RED)})
                self.assertEqual(self.stored(key), RED)
                self.post_to_admin(**{key: self.upload(GREEN)})
                self.assertEqual(self.stored(key), GREEN)
                self.post_to_admin()
                self.assertEqual(self.stored(key), GREEN)
                self.assertIn(f"{key}-clear", self.admin_page()[0])
                self.post_to_admin(**{f"{key}-clear": "on"})
                self.assertEqual(self.stored(key), "")

    def test_django_admin_with_one_language(self):
        for key in ("OLD_LOGOS", "NEW_LOGOS"):
            with self.subTest(key):
                self.post_to_admin(**{key: '{"de": "de.png", "et": "et.png"}'})
                self.post_to_admin(**{key: '{"et": "et.png"}'})
                self.assertEqual(getattr(config, key), {"et": "et.png"})

    def test_django_admin_links_to_the_image_it_offers_to_clear(self):
        Setting.objects.set("SIDEBAR_LOGO", "logo.png", source=Source.CLI)

        page = self.admin_page()[0]

        self.assertInHTML(
            f'<a href="{build_logo_url(LOGO_MAP["SIDEBAR_LOGO"])}">logo.png</a>', page
        )
        self.post_to_admin(**{"SIDEBAR_LOGO-clear": "on"})
        self.assertEqual(getattr(config, "SIDEBAR_LOGO"), "")

    def test_clearing_an_image_that_is_not_set_stores_nothing(self):
        self.post_to_admin(**{"NEW_LOGO-clear": "on"})
        self.assertFalse(Setting.objects.filter(key="NEW_LOGO").exists())

    def test_override_settings_command(self):
        for key in ("OLD_LOGO", "NEW_LOGO"):
            with (
                self.subTest(key),
                TemporaryDirectory() as directory,
                mock.patch.dict(LOGO_MAP, {key: "api/icons/sample/"}),
            ):
                image = Path(directory) / "logo.png"
                file = Path(directory) / "settings.yaml"
                file.write_text(yaml.safe_dump({key: str(image)}))
                for content in (RED, GREEN):
                    image.write_bytes(content)
                    call_command("override_settings", str(file), stdout=StringIO())
                    self.assertEqual(self.stored(key), content)
                # The same image again, as on every deploy.
                path = getattr(config, key)
                call_command("override_settings", str(file), stdout=StringIO())
                self.assertEqual(getattr(config, key), path)

    def test_set_constance_image_command(self):
        for key in ("OLD_LOGO", "NEW_LOGO"):
            with self.subTest(key), NamedTemporaryFile(suffix=".png") as image:
                image.write(BLUE)
                image.flush()
                call_command("set_constance_image", key, image.name, stdout=StringIO())
                self.assertEqual(self.stored(key), BLUE)

    def test_a_snapshot_holds_the_paths(self):
        Sample.change(
            {"logo": "a.png", "logos": {"de": "de.png", "et": ""}}, source=Source.CLI
        )
        sample = Sample.load()
        self.assertEqual((sample.logo, sample.logos), ("a.png", {"de": "de.png"}))


class RuleTest(SampleMixin, TestCase):
    def test_a_value_that_breaks_the_rule_is_refused(self):
        for name, value in (
            ("EMAIL", "a@"),
            ("ISSUE_KEY", "abc"),
            ("ISSUE_KEY", "ABC\n"),
            ("NON_EMPTY", " "),
            ("URL", "example.com"),
            ("NAMES", "root"),
            ("NAMES", ["root", 5]),
            ("COLORS", ["red", "pink"]),
            ("COLORS", [["red"]]),
            ("OPTIONS", ["a"]),
            ("OPTIONS", {"a": date(2026, 1, 1)}),
            ("OPTIONS", {"a": float("nan")}),
            ("SLIDES", {"a": 1}),
            ("SLIDES", [{"a": 1}, "b"]),
            ("LOGO", SimpleUploadedFile("a.png", b"")),
            ("LOGO", False),
            ("LOGOS", ["de.png"]),
            ("LOGOS", {"de": 5}),
            ("DAYS", ["soon"]),
            ("DAYS", [True]),
        ):
            with self.subTest(name, value=value):
                with self.assertRaises(SettingRefused):
                    Setting.objects.set(f"NEW_{name}", value, source=Source.CLI)
        self.assertFalse(Setting.objects.exists())

    def test_optional_text_can_be_cleared(self):
        for name in ("COLOR", "EMAIL", "HTML", "MARKDOWN", "TEXT", "URL"):
            with self.subTest(name):
                Setting.objects.set(f"NEW_{name}", "", source=Source.CLI)
                self.assertEqual(getattr(config, f"NEW_{name}"), "")

    def test_a_stored_value_that_breaks_the_rule_does_not_block(self):
        Setting.objects.create(
            key="NEW_COLORS", value=["red", "retired"], source=Source.API
        )
        client = APIClient()
        client.force_authenticate(UserFactory(is_staff=True))

        def post(**payload):
            return client.post("/api/override-settings/", payload, format="json")

        accepted = post(NEW_COLORS=["retired", "red"], SITE_NAME="Changed")
        self.assertEqual(accepted.status_code, 200, accepted.content)
        self.assertEqual(config.SITE_NAME, "Changed")
        self.assertEqual(getattr(config, "NEW_COLORS"), ["red", "retired"])
        self.assertEqual(post(NEW_COLORS=["retired", "pink"]).status_code, 400)
        self.assertEqual(post(NEW_COLORS=["retired"]).status_code, 400)
        self.assertEqual(post(NEW_COLORS=["green"]).status_code, 200)

    def test_the_admin_page_keeps_a_stored_choice_that_was_retired(self):
        Setting.objects.create(
            key="NEW_COLORS", value=["red", "retired"], source=Source.API
        )
        self.client.force_login(UserFactory(is_staff=True, is_superuser=True))
        page = self.client.get(
            reverse("admin:configuration_setting_changelist")
        ).context["form"]
        self.assertIn(("retired", "retired"), page.fields["NEW_COLORS"].choices)

    def test_whole_numbers_typed_as_text_are_stored_as_numbers(self):
        client = APIClient()
        client.force_authenticate(UserFactory(is_staff=True))
        response = client.post(
            "/api/override-settings/", {"NEW_DAYS": [30, "14"]}, format="json"
        )
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(Setting.objects.get(key="NEW_DAYS").value, [30, 14])


class SnapshotTest(SampleMixin, TestCase):
    def test_defaults(self):
        self.assertEqual(Sample.load(), Sample())
        self.assertEqual(Sample().days, (7, 1))
        self.assertEqual(getattr(config, "NEW_DAYS"), [7, 1])
        self.assertEqual(getattr(config, "NEW_OPTIONS"), {"a": {"b": ["c"]}})
        self.assertIs(type(getattr(config, "NEW_OPTIONS")), dict)

    def test_a_snapshot_value_can_be_written_back(self):
        Sample.change(
            {"days": (3, 2), "slides": [{"a": 1}], "options": {"x": {"y": 1}}},
            source=Source.CLI,
        )
        sample = Sample.load()
        self.assertEqual(
            (sample.days, sample.slides, sample.options),
            ((3, 2), ({"a": 1},), {"x": {"y": 1}}),
        )
        Sample.change(
            {field.name: getattr(sample, field.name) for field in fields(sample)},
            source=Source.CLI,
        )
        self.assertEqual(Sample.load(), sample)

    def test_changing_a_snapshot_does_not_affect_later_reads(self):
        def spoil(sample):
            with self.assertRaises(TypeError):
                sample.options["new"] = 1
            sample.options["a"]["b"].append("spoilt")

        expected = {"a": {"b": ["c"]}}
        spoil(Sample())
        spoil(Sample.load())
        self.assertEqual(Sample().options, expected)
        self.assertEqual(Sample.load().options, expected)

        with override_config(NEW_OPTIONS={"a": {"b": ["c"]}}):
            spoil(Sample.load())
            self.assertEqual(Sample.load().options, expected)

        value = {"a": {"b": ["c"]}}
        with override_settings(CONFIGURATION_IN_MEMORY=True):
            Sample.change({"options": value}, source=Source.CLI)
            self.addCleanup(configuration_models._memory.clear)
            value["a"]["b"].append("spoilt")
            spoil(Sample.load())
            self.assertEqual(Sample.load().options, expected)

        # A stored value of another type falls back to the default.
        self.addCleanup(groups._reported_keys.discard, "NEW_OPTIONS")
        Setting.objects.create(key="NEW_OPTIONS", value=5, source=Source.API)
        spoil(Sample.load())
        self.assertEqual(Sample.load().options, expected)

    def test_unusable_items_are_left_out_and_reported_once(self):
        self.addCleanup(groups._reported_keys.discard, "NEW_COLORS")
        Setting.objects.create(
            key="NEW_COLORS", value=["red", "retired"], source=Source.API
        )
        with self.assertLogs(groups.logger, "WARNING") as logs:
            self.assertEqual(Sample.load().colors, ("red",))
            Sample.load()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("NEW_COLORS", logs.output[0])
        self.assertNotIn("retired", logs.output[0])

    def test_numbers_stored_as_text_read_as_numbers(self):
        Setting.objects.create(key="NEW_DAYS", value=["30", "14"], source=Source.API)
        self.assertEqual(Sample.load().days, (30, 14))


class DeclarationTest(SimpleTestCase):
    def test_kind_must_fit_the_setting(self):
        declarations: tuple[dict[str, Any], ...] = (
            {"default": 1, "kind": SettingKind.URL},
            {"default": ("EE",), "kind": SettingKind.URL},
            {"default": "", "kind": SettingKind.COUNTRY_LIST},
            {"default": "", "kind": SettingKind.MULTILINGUAL_IMAGE},
            {"default": {}, "kind": SettingKind.IMAGE},
            {"default": "", "kind": SettingKind.URL, "secret": True},
            {"default": "", "kind": SettingKind.URL, "choices": COLORS},
            {"default": {}, "secret": True},
            {"default": {}, "choices": COLORS},
            {"default": (1,), "min_value": 1},
            {"default": (), "empty_allows_all": True},
            {"default": "a", "empty_allows_all": True},
        )
        for kwargs in declarations:
            with self.subTest(kwargs), self.assertRaises(TypeError):
                setting(help_text="h", **kwargs)

    def test_bad_declarations_are_named_at_startup(self):
        @dataclass(frozen=True)
        class BadUrl(SettingsGroup, slug="a", fieldset="A", prefix="A_"):
            site: str = setting(
                default="example.com", kind=SettingKind.URL, help_text="h"
            )

        @dataclass(frozen=True)
        class BadChoice(SettingsGroup, slug="b", fieldset="B", prefix="B_"):
            colors: tuple[str, ...] = setting(
                default=("pink",), choices=COLORS, help_text="h"
            )

        @dataclass(frozen=True)
        class BadItem(SettingsGroup, slug="c", fieldset="C", prefix="C_"):
            ratios: tuple[float, ...] = setting(default=(1.5,), help_text="h")

        for group, key in (
            (BadUrl, "A_SITE"),
            (BadChoice, "B_COLORS"),
            (BadItem, "C_RATIOS"),
        ):
            with (
                self.subTest(key),
                self.assertRaisesRegex(ImproperlyConfigured, key),
            ):
                assemble([group], config={}, choices={}, fieldsets={}, public=())
