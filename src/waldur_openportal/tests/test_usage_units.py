import copy

import openportal
from django.test import SimpleTestCase

from waldur_openportal import usage_units


def raw(day="2026-11-02", unit=None, cpu=None, counts_per_unit=3600):
    """A serialised report of 2 units of usage and 200 CPU hours."""
    data = {
        "project": "sp01.test",
        "users": {},
        "reports": {
            day: {
                "reports": {"a": {"seconds": 2 * counts_per_unit}},
                "components": {"cpu": {"a": {"seconds": 720000}}},
                "is_complete": True,
            }
        },
    }
    if unit:
        data["usage_unit"] = {"name": unit, "counts_per_unit": counts_per_unit}
    if cpu:
        data["component_units"] = {"cpu": {"name": cpu, "counts_per_unit": 3600}}
    return data


class LoadReportTest(SimpleTestCase):
    def test_every_stored_shape_combines_with_a_new_agents_report(self):
        for units in ("NHR", "GPUHR"):
            new = usage_units.load_report(raw("2026-12-02", units, "CPUHR"), units)
            for stored in (raw(), raw(unit=units), raw(unit=units, cpu="NHR")):
                with self.subTest(units=units, stored=stored):
                    old = usage_units.load_report(stored, units)
                    combined = openportal.ProjectUsageReport.combine([old, new])
                    self.assertEqual(usage_units.get_total(combined), 4.0)
                    self.assertEqual(combined.unit, openportal.UsageUnit(units))
                    self.assertEqual(combined.component_units["cpu"].name, "CPUHR")

    def test_a_currency_is_read_as_money(self):
        report = usage_units.load_report(
            raw(unit="GBP", counts_per_unit=1_000_000), "GBP"
        )
        self.assertEqual(usage_units.get_total(report), 2.0)

    def test_an_old_report_of_a_currency_award_keeps_its_figure(self):
        report = usage_units.load_report(raw(), "GBP")

        self.assertEqual(report.unit, openportal.UsageUnit("GBP"))
        self.assertEqual(usage_units.get_total(report), 2.0)
        self.assertEqual(report.component_units["cpu"].name, "CPUHR")

    def test_unknown_units_are_node_hours(self):
        self.assertEqual(
            usage_units.load_report(raw(), "credits").unit, openportal.UsageUnit("NHR")
        )

    def test_a_report_that_has_a_unit_keeps_it(self):
        report = usage_units.load_report(raw(unit="GPUHR"), "NHR")
        self.assertEqual(report.unit, openportal.UsageUnit("GPUHR"))

    def test_the_stored_report_is_not_changed(self):
        data = raw(unit="NHR", cpu="NHR")
        before = copy.deepcopy(data)
        usage_units.load_report(data)
        self.assertEqual(data, before)


class CanonicalizeMappingTest(SimpleTestCase):
    def test_a_key_already_spelt_right_wins(self):
        for mapping in ({"GBP": 2, "gbp": 0.5}, {"gbp": 0.5, "GBP": 2}):
            self.assertEqual(usage_units.canonicalize_mapping(mapping), {"GBP": 2})
