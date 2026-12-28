"""Settings move from ``constance_settings.py`` to typed groups (#1868). What
administrators, HomePort and deployments see of them must not change on the way.

``legacy_declarations.json`` records every setting that was declared in
``constance_settings.py`` when the first group was added.
"""

import json
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from waldur_core.configuration import registry
from waldur_core.server import constance_settings

SNAPSHOT = Path(__file__).parent / "legacy_declarations.json"

# Groups of one or two settings next to others: no other group of their module
# covers their topic.
SMALL_GROUPS = {
    "OrganizationSettings",
    "SshKeySettings",
    "UpdateCheckSettings",
}


def describe_settings():
    """Everything declared about each setting except its help text."""
    fieldsets = {
        key: title for title, keys in registry.fieldsets().items() for key in keys
    }
    choices = registry.choices()
    described = {}
    for key in registry.definitions():
        field_type = registry.field_type(key)
        if field_type is type(registry.default(key)):
            # The same as naming no type: it is taken from the default.
            field_type = None
        described[key] = {
            "default": registry.default(key),
            "type": field_type,
            "secret": registry.is_secret(key),
            "public": key in settings.PUBLIC_CONSTANCE_SETTINGS,
            "choices": choices.get(key),
            "fieldset": fieldsets.get(key),
        }
    # As JSON reads it: tuples as lists, enum members as their values.
    return json.loads(json.dumps(described))


class DeclarationsTest(SimpleTestCase):
    maxDiff = None

    def setUp(self):
        self.recorded = json.loads(SNAPSHOT.read_text(encoding="utf-8"))

    def test_no_setting_is_added_to_the_old_dictionary(self):
        self.assertFalse(
            constance_settings.CONSTANCE_CONFIG,
            "Declare settings in a SettingsGroup, in settings_groups.py of the "
            "app that owns them, not in constance_settings.py. "
            "See docs/constance-settings.md.",
        )

    def test_declarations_match_the_recorded_ones(self):
        described = describe_settings()
        for key, recorded in self.recorded.items():
            with self.subTest(key):
                self.assertEqual(
                    described.get(key),
                    recorded,
                    f"The declaration of {key} has changed. If that is intended, "
                    f"change or remove its line in {SNAPSHOT.name}.",
                )

    def test_no_small_group_stands_next_to_another(self):
        modules = defaultdict(list)
        for group in settings.SETTINGS_GROUPS:
            modules[group.__module__].append(group)
        small = {
            group.__qualname__
            for groups in modules.values()
            if len(groups) > 1
            for group in groups
            if len(group.keys()) < 3
        }
        self.assertEqual(
            small,
            SMALL_GROUPS,
            "Add these settings to the group of the module that covers their topic. "
            "If there is none, name the new group in SMALL_GROUPS. "
            "See docs/constance-settings.md.",
        )
