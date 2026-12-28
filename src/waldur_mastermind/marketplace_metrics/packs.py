"""Metric packs: catalogue metrics an offering adopts in one step.

An integration that reports several related metrics, such as the site
agent's SLURM software usage, names them in a pack. A provider adopts the
pack instead of each metric, and the pack tells the reporting side which
keys to send. The packs the site agent reports are seeded after migrate.
"""

import logging
from dataclasses import dataclass, field

from django.db import connection, transaction

from waldur_mastermind.marketplace.catalog import models as catalog_models

from . import enums, models, retention

logger = logging.getLogger(__name__)

Kinds = enums.MetricKinds
Directions = enums.GoodDirections
Aggregations = enums.ProjectAggregations


@dataclass(frozen=True)
class SeedDefinition:
    key: str
    name: str
    unit: str
    kind: str
    attribute_keys: tuple[str, ...]
    good_direction: str = Directions.NEUTRAL
    description: str = ""
    late_data_days: int | None = None
    max_attribute_values: int = 100
    # How an offering that adopts the pack combines a project's resources.
    project_aggregation: str = Aggregations.SUM


@dataclass(frozen=True)
class SeedPack:
    key: str
    name: str
    description: str
    definitions: tuple[SeedDefinition, ...] = field(default_factory=tuple)


# The site agent sends the daily counters of finished jobs for up to 35 days
# back on every cycle, so a month stays correctable for a few days after it ends.
DAILY_COUNTER_LATE_DATA_DAYS = 35

# Users one resource may report. No higher than the default cap on attribute
# combinations, METRICS_MAX_SERIES_PER_RESOURCE_METRIC, which applies as well.
PER_USER_MAX_ATTRIBUTE_VALUES = 500


def _software(key, name, unit, direction=Directions.NEUTRAL, description=""):
    return SeedDefinition(
        key=key,
        name=name,
        unit=unit,
        kind=Kinds.COUNTER,
        attribute_keys=("module", "build", "node_cpu"),
        good_direction=direction,
        description=description,
        late_data_days=DAILY_COUNTER_LATE_DATA_DAYS,
    )


def _software_per_user(key, name, unit):
    return SeedDefinition(
        key=key,
        name=name,
        unit=unit,
        kind=Kinds.COUNTER,
        attribute_keys=("user", "module"),
        late_data_days=DAILY_COUNTER_LATE_DATA_DAYS,
        max_attribute_values=PER_USER_MAX_ATTRIBUTE_VALUES,
    )


SEED_PACKS = (
    SeedPack(
        key="slurm-software-usage",
        name="SLURM software usage",
        description=(
            "Finished jobs and the resources they used, per software module, "
            "build and node CPU, as the site agent reads them from SLURM."
        ),
        definitions=(
            _software("software.jobs", "Software jobs", "{jobs}"),
            _software(
                "software.failed_jobs",
                "Failed software jobs",
                "{jobs}",
                Directions.DOWN,
            ),
            _software(
                "software.cpu_hours",
                "Software CPU hours",
                "h",
                description="Allocated CPUs times elapsed time.",
            ),
            _software(
                "software.cpu_time_hours",
                "Software CPU time",
                "h",
                description="User and system CPU time the jobs consumed.",
            ),
            _software(
                "software.failed_cpu_hours",
                "Software CPU hours of failed jobs",
                "h",
                Directions.DOWN,
            ),
            _software("software.gpu_hours", "Software GPU hours", "h"),
            _software("software.energy_kwh", "Software energy", "kW.h"),
        ),
    ),
    SeedPack(
        key="slurm-software-usage-per-user",
        name="SLURM software usage per user",
        description="Finished jobs and the resources they used, per user and module.",
        definitions=(
            _software_per_user(
                "software.user_jobs", "Software jobs per user", "{jobs}"
            ),
            _software_per_user(
                "software.user_cpu_hours", "Software CPU hours per user", "h"
            ),
            _software_per_user(
                "software.user_gpu_hours", "Software GPU hours per user", "h"
            ),
            _software_per_user(
                "software.user_energy_kwh", "Software energy per user", "kW.h"
            ),
        ),
    ),
    SeedPack(
        key="slurm-job-outcomes",
        name="SLURM job outcomes",
        description="How jobs finish and how long they queue, per partition.",
        definitions=(
            SeedDefinition(
                key="slurm.jobs.finished",
                name="Finished jobs",
                unit="{jobs}",
                kind=Kinds.COUNTER,
                attribute_keys=("state", "partition"),
                late_data_days=DAILY_COUNTER_LATE_DATA_DAYS,
            ),
            SeedDefinition(
                key="slurm.jobs.queued",
                name="Queued jobs",
                unit="{jobs}",
                kind=Kinds.GAUGE,
                attribute_keys=("partition",),
                good_direction=Directions.DOWN,
            ),
            SeedDefinition(
                key="slurm.jobs.running",
                name="Running jobs",
                unit="{jobs}",
                kind=Kinds.GAUGE,
                attribute_keys=("partition",),
            ),
            SeedDefinition(
                key="slurm.job.wait_time.median",
                name="Median job wait time",
                unit="s",
                kind=Kinds.GAUGE,
                attribute_keys=("partition",),
                good_direction=Directions.DOWN,
                # Two resources' medians do not add up to a wait anyone had.
                project_aggregation=Aggregations.MEAN,
            ),
        ),
    ),
)

SEED_AGGREGATIONS = {
    definition.key: definition.project_aggregation
    for seed in SEED_PACKS
    for definition in seed.definitions
}


def seed_packs():
    """Create the seeded packs, and their definitions, where missing.

    A pack that exists is left as it is, so a later migrate never undoes
    what staff changed in it. A global definition with a seeded key is
    reused as it is rather than overwritten.
    """
    for seed in SEED_PACKS:
        if models.MetricPack.objects.filter(key=seed.key).exists():
            continue
        with transaction.atomic():
            pack = models.MetricPack.objects.create(
                key=seed.key, name=seed.name, description=seed.description
            )
            pack.definitions.set(
                [_get_or_create_definition(item) for item in seed.definitions]
            )


def _late_data_days(seed):
    """The seed's window, unless the default policy trims raw points sooner."""
    raw_days = retention.raw_days(None)
    if seed.late_data_days is not None and seed.late_data_days >= raw_days:
        logger.warning(
            "Seeding metric %s with the global late-data window: the default "
            "retention policy keeps raw points for %s days, not more than %s.",
            seed.key,
            raw_days,
            seed.late_data_days,
        )
        return None
    return seed.late_data_days


def _get_or_create_definition(seed):
    definition, _ = models.MetricDefinition.objects.get_or_create(
        key=seed.key,
        owner_customer=None,
        defaults={
            "name": seed.name,
            "description": seed.description,
            "unit": seed.unit,
            "kind": seed.kind,
            "good_direction": seed.good_direction,
            "attribute_keys": list(seed.attribute_keys),
            "late_data_days": _late_data_days(seed),
            "max_attribute_values": seed.max_attribute_values,
        },
    )
    return definition


def seed_packs_after_migrate(sender, **kwargs):
    """Skipped when the table is absent, as after migrating this app back to zero."""
    if models.MetricPack._meta.db_table not in connection.introspection.table_names():
        return
    seed_packs()


def adoptable_definitions(pack):
    """The pack's definitions an offering can adopt: active ones."""
    return pack.definitions.filter(
        state=enums.DefinitionStates.ACTIVE, owner_customer__isnull=True
    ).order_by("key")


def _project_aggregation(definition):
    """The seeded choice for the key; counted amounts can only be added up."""
    if definition.kind == Kinds.COUNTER:
        return Aggregations.SUM
    return SEED_AGGREGATIONS.get(definition.key, Aggregations.SUM)


@transaction.atomic
def adopt(offering, pack):
    """Adopt every definition of the pack the offering does not report yet.

    A definition whose key the offering already reports is left as it is,
    whatever its state, so adopting a pack again changes nothing. Returns
    the offering metrics this call created.
    """
    # The same lock a single adoption takes, so the two cannot both add a key.
    catalog_models.Offering.objects.select_for_update().filter(pk=offering.pk).first()
    reported = set(
        models.OfferingMetric.objects.filter(offering=offering).values_list(
            "definition__key", flat=True
        )
    )
    return [
        models.OfferingMetric.objects.create(
            offering=offering,
            definition=definition,
            project_aggregation=_project_aggregation(definition),
        )
        for definition in adoptable_definitions(pack)
        if definition.key not in reported
    ]
