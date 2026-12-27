from django.db import migrations
from django.utils import timezone

from waldur_core.configuration import config

# Series retention trimmed before trim marks existed. A roll-up older than
# a series' oldest point, or a roll-up with no point left, is the evidence:
# roll-ups only come from points, and only retention removes points.
#
# The mark is where retention cuts, as enforce() marks it: the midnight after
# now - raw_days of the series' policy. Three cases move it:
# - earlier, to the midnight after the oldest point's day, when that point is
#   older than the policy's cut (retention has not run since, and will delete
#   that day's points when it next does);
# - later, to the midnight after the oldest point's day, when that day is
#   partial (a daily roll-up counting more points than are left);
# - later, to the midnight after the latest roll-up bucket older than the
#   oldest point, since that day's points are gone.
# The last two happen when a shorter policy trimmed the series before it moved
# to the current one.
#
# A mark already set, by enforce() or an earlier run of this backfill, is
# never moved back.
BACKFILL_TRIM_MARKS = """
WITH scope AS (
    SELECT series.id
    FROM marketplace_metrics_metricseries series
    JOIN marketplace_metrics_offeringmetric offering_metric
        ON offering_metric.id = series.offering_metric_id
    JOIN marketplace_metrics_metricdefinition definition
        ON definition.id = offering_metric.definition_id
    WHERE {policy_condition}
),
oldest AS (
    SELECT scope.id AS series_id, oldest_point.ts,
        date_trunc('day', oldest_point.ts AT TIME ZONE 'UTC')
            AT TIME ZONE 'UTC' AS day
    FROM scope
    CROSS JOIN LATERAL (
        SELECT min(point.timestamp) AS ts
        FROM marketplace_metrics_metricpoint point
        WHERE point.series_id = scope.id
    ) oldest_point
),
assessed AS (
    SELECT oldest.series_id, oldest.day,
        oldest.ts IS NOT NULL AND EXISTS (
            SELECT 1 FROM marketplace_metrics_metricrollup rollup
            WHERE rollup.series_id = oldest.series_id
                AND rollup.granularity = 'day'
                AND rollup.bucket_start = oldest.day
                AND rollup.count > (
                    SELECT count(*) FROM marketplace_metrics_metricpoint point
                    WHERE point.series_id = oldest.series_id
                        AND point.timestamp >= oldest.day
                        AND point.timestamp < oldest.day + interval '1 day'
                )
        ) AS partial,
        GREATEST(
            (
                SELECT max(rollup.bucket_start)
                FROM marketplace_metrics_metricrollup rollup
                WHERE rollup.series_id = oldest.series_id
                    AND rollup.granularity = 'hour'
                    AND (
                        oldest.ts IS NULL
                        OR rollup.bucket_start < date_trunc(
                            'hour', oldest.ts AT TIME ZONE 'UTC'
                        ) AT TIME ZONE 'UTC'
                    )
            ),
            (
                SELECT max(rollup.bucket_start)
                FROM marketplace_metrics_metricrollup rollup
                WHERE rollup.series_id = oldest.series_id
                    AND rollup.granularity = 'day'
                    AND (oldest.ts IS NULL OR rollup.bucket_start < oldest.day)
            )
        ) AS last_gone
    FROM oldest
),
trimmed AS (
    SELECT series_id, day, partial, last_gone
    FROM assessed
    WHERE partial OR last_gone IS NOT NULL
)
UPDATE marketplace_metrics_metricseries series
SET trimmed_before = GREATEST(
    series.trimmed_before,
    GREATEST(
        CASE WHEN trimmed.partial THEN trimmed.day
        ELSE LEAST(
            date_trunc(
                'day', (%(now)s - %(raw_days)s * interval '1 day') AT TIME ZONE 'UTC'
            ) AT TIME ZONE 'UTC',
            trimmed.day
        )
        END,
        date_trunc('day', trimmed.last_gone AT TIME ZONE 'UTC') AT TIME ZONE 'UTC'
    ) + interval '1 day'
)
FROM trimmed
WHERE trimmed.series_id = series.id
"""

# What RetentionPolicy.raw_days defaults to, for when the default is missing.
BUILT_IN_RAW_DAYS = 90


def backfill_trim_marks(apps, schema_editor):
    MetricRollup = apps.get_model("marketplace_metrics", "MetricRollup")
    if not MetricRollup.objects.exists():
        return
    RetentionPolicy = apps.get_model("marketplace_metrics", "RetentionPolicy")
    default_name = config.METRICS_DEFAULT_RETENTION_POLICY
    scopes = []
    has_default = False
    for policy in RetentionPolicy.objects.all():
        condition = "definition.retention_policy_id = %(policy)s"
        if policy.name == default_name:
            has_default = True
            condition = f"({condition} OR definition.retention_policy_id IS NULL)"
        scopes.append((condition, policy.id, policy.raw_days))
    if not has_default:
        scopes.append(
            ("definition.retention_policy_id IS NULL", None, BUILT_IN_RAW_DAYS)
        )
    now = timezone.now()
    with schema_editor.connection.cursor() as cursor:
        for condition, policy_id, raw_days in scopes:
            cursor.execute(
                BACKFILL_TRIM_MARKS.format(policy_condition=condition),
                {"policy": policy_id, "raw_days": raw_days, "now": now},
            )


class Migration(migrations.Migration):
    # Each policy's UPDATE commits on its own, so series are locked one
    # statement at a time rather than for the whole backfill. A rerun after a
    # failure recomputes the same marks.
    atomic = False

    dependencies = [
        ("marketplace_metrics", "0008_metric_series_trimmed_before"),
    ]

    operations = [
        migrations.RunPython(backfill_trim_marks, migrations.RunPython.noop),
    ]
