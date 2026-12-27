import logging

from django.db import migrations

from waldur_core.configuration import config

logger = logging.getLogger(__name__)

# The global software definitions the SLURM software packs seed. Seeding
# creates them with a 35-day window, but a definition seeded before windows
# existed keeps none: seeding never changes a definition that exists. Listed
# here rather than read from packs.py, so later pack changes leave this alone.
SOFTWARE_KEYS = (
    "software.jobs",
    "software.failed_jobs",
    "software.cpu_hours",
    "software.cpu_time_hours",
    "software.failed_cpu_hours",
    "software.gpu_hours",
    "software.energy_kwh",
    "software.user_jobs",
    "software.user_cpu_hours",
    "software.user_gpu_hours",
    "software.user_energy_kwh",
)

SOFTWARE_LATE_DATA_DAYS = 35

# What RetentionPolicy.raw_days defaults to, for when the default is missing.
BUILT_IN_RAW_DAYS = 90


def set_software_windows(apps, schema_editor):
    """Give the seeded software definitions without a window 35 days.

    Only where their policy keeps raw points longer than that, as seeding
    decides it. On a fresh install they do not exist yet, and seeding after
    migrate creates them with the window.
    """
    MetricDefinition = apps.get_model("marketplace_metrics", "MetricDefinition")
    RetentionPolicy = apps.get_model("marketplace_metrics", "RetentionPolicy")
    default = RetentionPolicy.objects.filter(
        name=config.METRICS_DEFAULT_RETENTION_POLICY
    ).first()
    default_raw_days = default.raw_days if default else BUILT_IN_RAW_DAYS
    for definition in MetricDefinition.objects.filter(
        key__in=SOFTWARE_KEYS,
        owner_customer__isnull=True,
        late_data_days__isnull=True,
    ).select_related("retention_policy"):
        policy = definition.retention_policy
        raw_days = policy.raw_days if policy else default_raw_days
        if SOFTWARE_LATE_DATA_DAYS >= raw_days:
            logger.warning(
                "Leaving metric %s on the global late-data window: its "
                "retention policy keeps raw points for %s days, not more "
                "than %s.",
                definition.key,
                raw_days,
                SOFTWARE_LATE_DATA_DAYS,
            )
            continue
        definition.late_data_days = SOFTWARE_LATE_DATA_DAYS
        definition.save(update_fields=["late_data_days"])


class Migration(migrations.Migration):
    dependencies = [
        ("marketplace_metrics", "0009_backfill_trim_marks"),
    ]

    operations = [
        migrations.RunPython(set_software_windows, migrations.RunPython.noop),
    ]
