"""
The units of OpenPortal usage reports.

Since openportal 0.95 a usage report says which unit its figures are in, and
reports in different units do not add up. Reports from before that, cached or
sent by an older agent, say nothing: these helpers give them their units.
"""

import json

import openportal

NODE_HOURS = "NHR"

# What op-slurm counts its components in. It says so since openportal 0.95.
COMPONENT_UNITS = {"cpu": "CPUHR", "gpu": "GPUHR", "memory": "MBHR", "billing": "BHR"}


def get_usage_unit(units: str | None) -> openportal.UsageUnit:
    """
    The usage unit for an allocation's units.

    Units openportal does not know, such as "credits", have no resolution of
    their own, so their figures are carried as node-hours.
    """
    try:
        return openportal.UsageUnit(units or NODE_HOURS)
    except ValueError:
        return openportal.UsageUnit(NODE_HOURS)


def _to_json(unit: openportal.UsageUnit) -> dict:
    return {"name": unit.name, "counts_per_unit": unit.counts_per_unit}


def _is_time(unit: dict) -> bool:
    return openportal.UsageUnit(unit["name"], unit["counts_per_unit"]).is_time


def load_report(
    data: dict, units: str | None = NODE_HOURS
) -> openportal.ProjectUsageReport:
    """
    Read a serialised usage report, giving it units where it has none.

    A report without a unit is in units, the ones of its award. Its figures
    are kept at 3600 counts to the unit whatever that unit is, so naming a time
    unit changes no figure, and a currency needs its counts converted.

    Components in a time unit get the unit op-slurm names for them, so that
    a month from before the upgrade adds up with one from after it. Every time
    unit has 3600 counts, so this changes no figure either.
    """
    data = dict(data)
    award_unit = get_usage_unit(units)
    is_unlabelled = not data.get("usage_unit")
    if is_unlabelled:
        data["usage_unit"] = _to_json(
            award_unit if award_unit.is_time else openportal.UsageUnit(NODE_HOURS)
        )

    component_units = dict(data.get("component_units") or {})
    components = {
        component
        for day in data.get("reports", {}).values()
        for component in day.get("components") or {}
    }
    for component in components:
        if _is_time(component_units.get(component) or data["usage_unit"]):
            component_units[component] = _to_json(
                openportal.UsageUnit(COMPONENT_UNITS.get(component, NODE_HOURS))
            )
    data["component_units"] = component_units

    report = openportal.ProjectUsageReport.from_json(json.dumps(data))
    if is_unlabelled and not award_unit.is_time:
        report.convert(award_unit, 1.0)
    return report


def with_units(
    report: openportal.ProjectUsageReport, units: str | None = NODE_HOURS
) -> openportal.ProjectUsageReport:
    """A report received from an agent, with units if the agent sent none."""
    return load_report(json.loads(report.to_json()), units)


def get_total(report: openportal.ProjectUsageReport) -> float:
    """
    The report's total in its own unit: hours, or money for a currency.

    Usage.hours is only right for time: it reads a currency's 1,000,000 counts
    to the unit as seconds.
    """
    if report.unit is None:
        return float(report.total_usage.hours)
    return report.total_usage.seconds / report.unit.counts_per_unit


def canonicalize_mapping(mapping: dict[str, float]) -> dict[str, float]:
    """
    A template's {units: rate} with the units spelt as openportal spells them.

    If two keys spell the same units, the one already spelt right wins.
    """
    canonical = {
        openportal.Allocation.canonicalize(units): rate
        for units, rate in mapping.items()
    }
    return canonical | {k: v for k, v in mapping.items() if k in canonical}
