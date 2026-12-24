import importlib

from django.apps import apps
from django.test import TestCase

from waldur_core.configuration import registry
from waldur_core.configuration.models import Setting

migration = importlib.import_module(
    "waldur_core.configuration.migrations.0005_delete_unused_settings"
)


class UnusedSettingsTest(TestCase):
    def test_only_the_values_of_removed_settings_are_deleted(self):
        for key in [*migration.REMOVED_KEYS, "SITE_NAME"]:
            Setting.objects.create(key=key, value="stored", source="deployment")

        migration.delete_removed_settings(apps, None)

        self.assertEqual(
            list(Setting.objects.values_list("key", flat=True)), ["SITE_NAME"]
        )

    def test_the_removed_settings_are_no_longer_declared(self):
        self.assertFalse(registry.definitions().keys() & set(migration.REMOVED_KEYS))
