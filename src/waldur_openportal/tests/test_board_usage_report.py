"""The usage report a site sends to the awarding portal."""

import datetime
import json
from unittest import mock

import openportal
from django.test import TestCase
from freezegun import freeze_time

from waldur_core.structure.tests import factories as structure_factories
from waldur_openportal import models, usage_units
from waldur_openportal.board import OpenPortalBoard

DESTINATION = "remote.portal.offering"
IDENTIFIER = "award.someportal"
LOCAL = "proj.here"


@freeze_time("2026-11-14")
class BoardUsageReportTest(TestCase):
    def setUp(self):
        config_patcher = mock.patch(
            "waldur_openportal.config.ensure_config_loaded", return_value=True
        )
        config_patcher.start()
        self.addCleanup(config_patcher.stop)
        identifiers_patcher = mock.patch(
            "waldur_openportal.filters._identifiers_for_project_uuid",
            return_value=[LOCAL],
        )
        identifiers_patcher.start()
        self.addCleanup(identifiers_patcher.stop)

        self.board = OpenPortalBoard(DESTINATION)
        self.project = structure_factories.ProjectFactory()

    def cache(self, resource, month, hours, **units):
        models.CachedProjectUsageReport.objects.create(
            year=2026,
            month=month,
            project_identifier=LOCAL,
            resource=resource,
            report={
                "project": LOCAL,
                "users": {},
                "reports": {
                    f"2026-{month}-02": {
                        "reports": {"unknown": {"seconds": hours * 3600}},
                        "components": {"cpu": {"unknown": {"seconds": 7200}}},
                        "is_complete": True,
                    }
                },
                **units,
            },
        )

    def get_report(self, allocation, mapping):
        template = models.ProjectTemplate.objects.create(
            name="tmpl", portal="someportal", allocation_units_mapping=mapping
        )
        models.ManagedProject.objects.create(
            destination=DESTINATION,
            identifier=IDENTIFIER,
            details={"name": "award", "allocation": allocation},
            project=self.project,
            project_template=template,
        )
        report = self.board.get_usage_report(
            openportal.ProjectIdentifier(IDENTIFIER),
            openportal.DateRange(
                datetime.date(2026, 10, 1), datetime.date(2026, 11, 30)
            ),
        )
        # As the awarding portal gets it.
        return openportal.ProjectUsageReport.from_json(
            json.dumps(json.loads(report.to_json()))
        )

    def cache_old_and_new_months(self):
        """October from before units, November from two upgraded clusters."""
        self.cache("cluster-a", 10, 3)
        for cluster in ("cluster-a", "cluster-b"):
            self.cache(
                cluster,
                11,
                1,
                usage_unit={"name": "NHR", "counts_per_unit": 3600},
                component_units={"cpu": {"name": "CPUHR", "counts_per_unit": 3600}},
            )

    def test_the_report_is_in_the_awards_unit(self):
        self.cache_old_and_new_months()

        report = self.get_report("100 GPUHR", {"GPUHR": 4})

        self.assertEqual(report.unit, openportal.UsageUnit("GPUHR"))
        self.assertEqual(usage_units.get_total(report), 20.0)
        self.assertEqual(report.component_units["cpu"].name, "CPUHR")

    def test_an_award_in_money_is_reported_in_money(self):
        self.cache_old_and_new_months()

        report = self.get_report("100 GBP", {"GBP": 0.5})

        self.assertEqual(report.unit, openportal.UsageUnit("GBP"))
        self.assertEqual(usage_units.get_total(report), 2.5)

    def test_an_award_in_unknown_units_is_reported_as_node_hours(self):
        self.cache_old_and_new_months()

        report = self.get_report("100 credits", {"credits": 2})

        self.assertEqual(report.unit, openportal.UsageUnit("NHR"))
        self.assertEqual(usage_units.get_total(report), 10.0)
