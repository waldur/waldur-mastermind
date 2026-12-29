"""The usage report list names the units of reports stored before units."""

import datetime

from django.db import connection
from django.test.utils import CaptureQueriesContext

from waldur_core.structure.tests import factories as structure_factories
from waldur_openportal import models

from .test_remote_project_reports import (
    DESTINATION,
    X_KEY,
    Y_KEY,
    RemoteProjectReportTestBase,
    aware,
    cache_usage,
)

URL = "/api/openportal-project-usage-reports/"
GBP = {"name": "GBP", "counts_per_unit": 1000000}
NHR = {"name": "NHR", "counts_per_unit": 3600}


class CachedReportUnitsTest(RemoteProjectReportTestBase):
    """See the base: the award was on X in September and on Y from October."""

    def setUp(self):
        super().setUp()
        models.ProjectInfo.objects.create(project=self.x, shortname="projx")
        models.ProjectInfo.objects.create(project=self.y, shortname="projy")
        self.set_units(self.award, "GBP")

    def set_units(self, award, units):
        award.last_confirmed_details = {"allocation": f"100 {units}"}
        award.save()

    def cache_old(self, key, month, amount=12.5, resource=DESTINATION):
        day = datetime.date(2026, month, 5)
        cache_usage(key, day, amount, resource)
        cached = models.CachedProjectUsageReport.objects.get(
            project_identifier=key, month=month, resource=resource
        )
        cached.report.pop("usage_unit")
        cached.report.pop("component_units", None)
        cached.save()
        return cached

    def get_reports(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200, response.data)
        return {
            (row["project_identifier"], row["month"]): row["report"]
            for row in response.json()
        }

    def total(self, report):
        (day,) = report["reports"].values()
        return sum(usage["seconds"] for usage in day["reports"].values())

    def test_an_old_report_is_in_the_currency_of_its_award(self):
        stored = self.cache_old(Y_KEY, 10)
        before = dict(stored.report)

        report = self.get_reports()[Y_KEY, 10]

        self.assertEqual(report["usage_unit"], GBP)
        self.assertEqual(self.total(report), 12_500_000)
        stored.refresh_from_db()
        self.assertEqual(stored.report, before)

    def test_a_single_report_is_labelled_too(self):
        cached = self.cache_old(Y_KEY, 10)

        report = self.client.get(f"{URL}{cached.id}/").json()["report"]

        self.assertEqual(report["usage_unit"], GBP)

    def test_the_award_is_found_on_a_project_it_has_left(self):
        self.cache_old(X_KEY, 9)

        self.assertEqual(self.get_reports()[X_KEY, 9]["usage_unit"], GBP)

    def test_an_earlier_award_on_the_project_keeps_its_own_unit(self):
        self.cache_old(Y_KEY, 8)

        report = self.get_reports()[Y_KEY, 8]

        self.assertEqual(report["usage_unit"], NHR)
        self.assertEqual(self.total(report), 45_000)

    def test_a_month_shared_by_awards_in_different_units_is_not_guessed(self):
        other = models.RemoteProject.objects.create(
            destination=DESTINATION, identifier="r2.there"
        )
        self.set_units(other, "NHR")
        attachment = models.RemoteProjectAttachment.objects.create(
            remote_project=other, project=self.y
        )
        models.RemoteProjectAttachment.objects.filter(pk=attachment.pk).update(
            attached_at=aware(2026, 10, 2), detached_at=aware(2026, 10, 20)
        )
        self.cache_old(Y_KEY, 10)

        self.assertNotIn("usage_unit", self.get_reports()[Y_KEY, 10])

    def test_a_report_from_elsewhere_is_left_as_it_is(self):
        self.cache_old(Y_KEY, 10, resource="elsewhere")

        self.assertNotIn("usage_unit", self.get_reports()[Y_KEY, 10])

    def test_an_unreadable_report_does_not_fail_the_list(self):
        self.cache_old(X_KEY, 9)
        broken = self.cache_old(Y_KEY, 10)
        broken.report = {"reports": {}}
        broken.save()

        reports = self.get_reports()

        self.assertEqual(reports[Y_KEY, 10], {"reports": {}})
        self.assertEqual(reports[X_KEY, 9]["usage_unit"], GBP)

    def test_an_award_with_unreadable_details_does_not_fail_the_list(self):
        self.cache_old(Y_KEY, 10)
        self.award.last_confirmed_details = {"allocation": 5}
        self.award.save()

        self.assertNotIn("usage_unit", self.get_reports()[Y_KEY, 10])

    def test_a_labelled_report_is_not_changed(self):
        cache_usage(Y_KEY, datetime.date(2026, 10, 5), 2.0)

        report = self.get_reports()[Y_KEY, 10]

        self.assertEqual(report["usage_unit"], NHR)
        self.assertEqual(self.total(report), 7200)

    def test_more_awards_take_no_more_queries(self):
        self.cache_old(Y_KEY, 10)
        with CaptureQueriesContext(connection) as one:
            self.get_reports()

        for index in range(3):
            project = structure_factories.ProjectFactory()
            models.ProjectInfo.objects.create(project=project, shortname=f"p{index}")
            award = models.RemoteProject.objects.create(
                destination=DESTINATION,
                identifier=f"p{index}.there",
                current_project=project,
            )
            self.set_units(award, "GBP")
            models.RemoteProjectAttachment.objects.create(
                remote_project=award, project=project
            )
            models.RemoteProjectAttachment.objects.filter(remote_project=award).update(
                attached_at=aware(2026, 10, 1)
            )
            self.keys[project.id] = f"p{index}.here"
            self.cache_old(f"p{index}.here", 10)

        with CaptureQueriesContext(connection) as many:
            reports = self.get_reports()

        self.assertEqual(len(reports), 4)
        self.assertTrue(all(r["usage_unit"] == GBP for r in reports.values()))
        self.assertEqual(len(many), len(one))
