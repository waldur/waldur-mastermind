import pkgutil
from importlib import import_module

from django.apps import apps as real_apps
from django.db.migrations.state import ProjectState
from django.test import TestCase

from waldur_core.users.models import FeatureRule, MicroAppSetting

# Located by suffix rather than by number: migrations get renumbered on rebase.
MIGRATION_SUFFIX = "_rename_call_forms_micro_app"


def load_migration():
    package = import_module("waldur_core.users.migrations")
    names = [
        name
        for _, name, _ in pkgutil.iter_modules(package.__path__)
        if name.endswith(MIGRATION_SUFFIX)
    ]
    if len(names) != 1:
        raise AssertionError(f"expected exactly one *{MIGRATION_SUFFIX}, got {names}")
    return import_module(f"{package.__name__}.{names[0]}")


migration = load_migration()


class RenameCallFormsMicroAppTest(TestCase):
    def run_forwards(self):
        # Historical models built from the app registry: the sharded CI runs
        # with --no-migrations, so there is no migration graph to read them from.
        migration.forwards(ProjectState.from_apps(real_apps).apps, None)

    def run_backwards(self):
        migration.backwards(ProjectState.from_apps(real_apps).apps, None)

    def test_setting_and_rules_follow_the_app(self):
        MicroAppSetting.objects.create(name="call-forms", mode="all")
        FeatureRule.objects.create(feature_key="micro_apps.call-forms")
        FeatureRule.objects.create(feature_key="micro_apps.provider-calls")

        self.run_forwards()

        self.assertEqual(
            list(MicroAppSetting.objects.values_list("name", "mode")),
            [("call-designer", "all")],
        )
        self.assertEqual(
            sorted(FeatureRule.objects.values_list("feature_key", flat=True)),
            ["micro_apps.call-designer", "micro_apps.provider-calls"],
        )

    def test_keeps_a_setting_the_new_name_already_has(self):
        MicroAppSetting.objects.create(name="call-forms", mode="audience")
        MicroAppSetting.objects.create(name="call-designer", mode="audience")
        FeatureRule.objects.create(feature_key="micro_apps.call-forms")
        FeatureRule.objects.create(feature_key="micro_apps.call-designer")

        self.run_forwards()

        # Neither app's audience changes: the old one keeps its rules.
        self.assertEqual(
            sorted(MicroAppSetting.objects.values_list("name", flat=True)),
            ["call-designer", "call-forms"],
        )
        self.assertEqual(
            sorted(FeatureRule.objects.values_list("feature_key", flat=True)),
            ["micro_apps.call-designer", "micro_apps.call-forms"],
        )

    def test_renames_rules_of_an_app_without_a_setting(self):
        FeatureRule.objects.create(feature_key="micro_apps.call-forms")

        self.run_forwards()

        self.assertEqual(
            list(FeatureRule.objects.values_list("feature_key", flat=True)),
            ["micro_apps.call-designer"],
        )

    def test_backwards_restores_the_old_name(self):
        MicroAppSetting.objects.create(name="call-designer", mode="audience")
        FeatureRule.objects.create(feature_key="micro_apps.call-designer")

        self.run_backwards()

        self.assertEqual(
            list(MicroAppSetting.objects.values_list("name", flat=True)),
            ["call-forms"],
        )
        self.assertEqual(
            list(FeatureRule.objects.values_list("feature_key", flat=True)),
            ["micro_apps.call-forms"],
        )
