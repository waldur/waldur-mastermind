"""Tests for the 0045 migration, run against the live app registry."""

from importlib import import_module

import openportal
from django.apps import apps
from django.test import TestCase

from waldur_openportal import models

migration = import_module("waldur_openportal.migrations.0045_template_unit_spelling")


class TemplateUnitSpellingTest(TestCase):
    def migrate(self, mapping, function=migration.forwards):
        template = models.ProjectTemplate.objects.create(
            name="tmpl", portal="test-portal", allocation_units_mapping=mapping
        )
        function(apps, None)
        template.refresh_from_db()
        return template

    def test_a_currency_award_keeps_its_rate(self):
        template = self.migrate({"gbp": 0.5, "NHR": 1.0, "credits": 3})

        self.assertEqual(
            template.allocation_units_mapping, {"GBP": 0.5, "NHR": 1.0, "credits": 3}
        )
        award = openportal.Allocation.from_size_and_units(4000, "gbp")
        self.assertEqual(template.convert_to_credits(award), 8000)

    def test_the_rate_in_use_wins(self):
        for mapping in (
            {"gbp": 0.5, "GBP": 2, "\u00a3": 3},
            {"\u00a3": 3, "GBP": 2, "gbp": 0.5},
        ):
            with self.subTest(mapping=mapping):
                self.assertEqual(
                    migration.respell(mapping, migration.NEW_SPELLING), {"GBP": 0.5}
                )

    def test_a_key_no_award_matched_is_left_alone(self):
        template = self.migrate({"GPUH": 2})
        self.assertEqual(template.allocation_units_mapping, {"GPUH": 2})

    def test_it_can_be_reversed(self):
        template = self.migrate({"GBP": 0.5, "MBHR": 2, "NHR": 1}, migration.backwards)
        self.assertEqual(
            template.allocation_units_mapping, {"gbp": 0.5, "mbhr": 2, "NHR": 1}
        )

    def test_the_new_spelling_is_the_librarys(self):
        for old, new in migration.NEW_SPELLING.items():
            self.assertEqual(openportal.Allocation.canonicalize(old), new)
