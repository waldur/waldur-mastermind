"""Settings move from ``constance_settings.py`` to typed groups (#1868). What
administrators, HomePort and deployments see of them must not change on the way.

``legacy_declarations.json`` records every setting that was declared in
``constance_settings.py`` when the first group was added.
"""

import json
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase

from waldur_core.configuration import registry
from waldur_core.server import constance_settings

SNAPSHOT = Path(__file__).parent / "legacy_declarations.json"


def describe_settings():
    """Everything declared about each setting except its help text."""
    fieldsets = {
        key: title for title, keys in registry.fieldsets().items() for key in keys
    }
    choices = registry.choices()
    described = {}
    for key in registry.definitions():
        field_type = registry.field_type(key)
        described[key] = {
            "default": registry.default(key),
            "type": getattr(field_type, "__name__", field_type),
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
        added = constance_settings.CONSTANCE_CONFIG.keys() - self.recorded.keys()
        self.assertFalse(
            added,
            "Declare new settings in a SettingsGroup, in settings_groups.py of the "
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
