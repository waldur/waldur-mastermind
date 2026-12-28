"""Hourly and daily roll-ups of raw metric points.

A point can land in any bucket since the start of the day its definition's
late-data window reaches back to: ingest refuses points older than that. A
scheduled run recomputes only the buckets that hold a point received since
the previous run, which a late point or a correction marks as well. Once a
day, and whenever the previous run is not known, every bucket of each
series' window is recomputed too, as a safety net. Either way a roll-up row
is written only when its figures change.

Each series is recomputed over its own range: from where its definition's
window starts, so a series on the global window is not reread as far back
as the longest window in use. The longest window only bounds the scan.

A bucket whose raw points retention has trimmed is never recomputed: from
what is left it would overwrite a complete roll-up with a partial one. Two
bounds keep every series clear of that, whichever window it has:
- the day after its own policy's raw cut, which holds even when a worker
  still running older code trims without marking;
- its trim mark (trimmed_before, always a midnight), set where retention
  trimmed it, which covers a series that moved off a shorter policy.
Ingest refuses points before either bound for the same reason.

A run over the buckets holding newly received points applies only those two
bounds, not the window: a point accepted under a window that has shrunk
since must still reach its roll-up.
"""

import datetime
import decimal

from django.db import connection, transaction
from django.db.models import Max
from django.utils import timezone

from waldur_mastermind.marketplace_metrics.settings_groups import MetricsSettings

from . import enums, models, retention

# An ingest transaction still open when a run starts commits after it, with
# points received before the run started: each run reaches back this much
# before the previous one started.
OVERLAP = datetime.timedelta(minutes=15)

STEPS = {
    enums.Granularities.HOUR: "1 hour",
    enums.Granularities.DAY: "1 day",
}

# The most a roll-up's sum holds, numeric(30,6). A bucket's sum is clamped to
# it: a reporter's huge values would otherwise fail every run, for every
# series, for as long as the bucket is in the window.
MAX_SUM = decimal.Decimal("999999999999999999999999.999999")

_AGGREGATES = """
    count(*) AS count,
    LEAST(GREATEST(sum(point.value), -%(max_sum)s), %(max_sum)s) AS sum,
    min(point.value) AS min,
    max(point.value) AS max,
    (array_agg(point.value ORDER BY point.timestamp DESC))[1] AS last,
    max(point.timestamp) AS last_timestamp
"""

# Only new and changed rows reach the INSERT: ON CONFLICT ... DO UPDATE locks
# and dirties a row even when its WHERE leaves the row as it was.
_WRITE = """
INSERT INTO {rollup} (
    series_id, granularity, bucket_start,
    count, sum, min, max, last, last_timestamp
)
SELECT
    computed.series_id, %(granularity)s, computed.bucket_start,
    computed.count, computed.sum, computed.min, computed.max,
    computed.last, computed.last_timestamp
FROM computed
LEFT JOIN {rollup} existing
    ON existing.series_id = computed.series_id
    AND existing.granularity = %(granularity)s
    AND existing.bucket_start = computed.bucket_start
WHERE existing.id IS NULL OR (
    existing.count, existing.sum, existing.min, existing.max,
    existing.last, existing.last_timestamp
) IS DISTINCT FROM (
    computed.count, computed.sum, computed.min, computed.max,
    computed.last, computed.last_timestamp
)
ON CONFLICT (series_id, granularity, bucket_start) DO UPDATE SET
    count = EXCLUDED.count,
    sum = EXCLUDED.sum,
    min = EXCLUDED.min,
    max = EXCLUDED.max,
    last = EXCLUDED.last,
    last_timestamp = EXCLUDED.last_timestamp
"""

# The series' definition and retention policy, for the bounds below.
_JOINS = """
    JOIN {series} series ON series.id = point.series_id
    JOIN {offering_metric} offering_metric
        ON offering_metric.id = series.offering_metric_id
    JOIN {definition} definition
        ON definition.id = offering_metric.definition_id
    LEFT JOIN {policy} policy ON policy.id = definition.retention_policy_id
"""

# A point a bucket may be recomputed from: none before the day after its own
# policy's raw cut, nor before its series' trim mark. Both are midnights, so
# every bucket of such a point starts after them. GREATEST skips a NULL mark.
_KEPT = """
    point.timestamp >= GREATEST(
        date_trunc(
            'day',
            (%(now)s - COALESCE(policy.raw_days, %(default_raw_days)s)
                * interval '1 day') AT TIME ZONE 'UTC'
        ) AT TIME ZONE 'UTC' + interval '1 day',
        series.trimmed_before
    )
"""

# A point its definition's window still reaches: from the midnight the
# window starts at, as ingest accepts it.
_IN_WINDOW = """
    point.timestamp >= date_trunc(
        'day',
        (%(now)s - COALESCE(definition.late_data_days, %(global_days)s)
            * interval '1 day') AT TIME ZONE 'UTC'
    ) AT TIME ZONE 'UTC'
"""

# Every bucket from since, within {window}: _IN_WINDOW, or TRUE for a run
# from an explicit since.
WINDOW_SQL = (
    """
WITH computed AS (
    SELECT
        point.series_id,
        date_trunc(%(granularity)s, point.timestamp AT TIME ZONE 'UTC')
            AT TIME ZONE 'UTC' AS bucket_start,
"""
    + _AGGREGATES
    + """
    FROM {point} point"""
    + _JOINS
    + """
    WHERE point.timestamp >= %(since)s AND {window} AND"""
    + _KEPT
    + """
    GROUP BY 1, 2
)
"""
    + _WRITE
)

# The buckets that hold a point received since received_since.
TOUCHED_SQL = (
    """
WITH touched AS (
    SELECT DISTINCT
        point.series_id,
        date_trunc(%(granularity)s, point.timestamp AT TIME ZONE 'UTC')
            AT TIME ZONE 'UTC' AS bucket_start
    FROM {point} point"""
    + _JOINS
    + """
    WHERE point.received_at > %(received_since)s AND"""
    + _KEPT
    + """
),
computed AS (
    SELECT
        point.series_id,
        touched.bucket_start,
"""
    + _AGGREGATES
    + """
    FROM touched
    JOIN {point} point
        ON point.series_id = touched.series_id
        AND point.timestamp >= touched.bucket_start
        AND point.timestamp < touched.bucket_start + %(step)s::interval
    GROUP BY point.series_id, touched.bucket_start
)
"""
    + _WRITE
)


def _floor_day(moment):
    return moment.replace(hour=0, minute=0, second=0, microsecond=0)


def longest_window_in_use():
    """The longest window a point can still be accepted in.

    Only metrics an offering reports matter: an archived one refuses every
    point, so its window keeps nothing correctable.
    """
    longest = models.OfferingMetric.objects.exclude(
        state=enums.OfferingMetricStates.ARCHIVED
    ).aggregate(longest=Max("definition__late_data_days"))["longest"]
    return max(longest or 0, MetricsSettings.load().late_data_days)


def recompute_since(now=None, default=None):
    """Where the longest window in use starts, as far as any policy keeps raw.

    No series is recomputed from before it; each starts within it, where its
    own window and policy allow. default is the default policy, when the
    caller has already read it.
    """
    now = now or timezone.now()
    since = _floor_day(now - datetime.timedelta(days=longest_window_in_use()))
    # Never past the raw retention of every policy: no bucket before it holds
    # a point any more. Series on shorter policies stop at their own cut.
    raw_days = [p.raw_days for p in models.RetentionPolicy.objects.all()]
    raw_days.append((default or retention.default_policy()).raw_days)
    oldest_kept = _floor_day(now - datetime.timedelta(days=max(raw_days)))
    oldest_kept += datetime.timedelta(days=1)
    return max(since, oldest_kept)


def roll_up(since=None, whole_window=False):
    """Bring the roll-ups up to date with the points; return the rows written.

    Given since, every bucket from then is recomputed, whatever the windows;
    with whole_window, every bucket of each series' window, as is the whole
    window when the previous run is not known. Every run also recomputes the
    buckets holding a point received since the previous run, and a scheduled
    run with a known previous run does only that; it gives way to a run
    already going, as the next starts from where that one started. No run
    recomputes a bucket retention has trimmed.
    """
    started = timezone.now()
    default = retention.default_policy()
    window = recompute_since(started, default)
    written = 0
    tables = dict(
        rollup=models.MetricRollup._meta.db_table,
        point=models.MetricPoint._meta.db_table,
        series=models.MetricSeries._meta.db_table,
        offering_metric=models.OfferingMetric._meta.db_table,
        definition=models.MetricDefinition._meta.db_table,
        policy=models.RetentionPolicy._meta.db_table,
    )
    bounds = {
        "now": started,
        "default_raw_days": default.raw_days,
        "global_days": MetricsSettings.load().late_data_days,
    }
    scheduled = since is None and not whole_window
    with transaction.atomic():
        models.RollupState.objects.get_or_create(pk=1)
        # One run at a time. The daily and explicit ones wait for their turn.
        state = (
            models.RollupState.objects.select_for_update(skip_locked=scheduled)
            .filter(pk=1)
            .first()
        )
        if state is None:
            return 0
        incremental = scheduled and state.rolled_up_until is not None
        with connection.cursor() as cursor:
            for granularity in enums.ROLLUP_GRANULARITIES:
                params = {**bounds, "granularity": granularity, "max_sum": MAX_SUM}
                if not incremental:
                    cursor.execute(
                        WINDOW_SQL.format(
                            **tables, window="TRUE" if since else _IN_WINDOW
                        ),
                        {**params, "since": since or window},
                    )
                    written += cursor.rowcount
                # Every run takes in what was received since the previous one:
                # a window run moves the next run's start past points that a
                # window shrunk since leaves out of it.
                if state.rolled_up_until is not None:
                    cursor.execute(
                        TOUCHED_SQL.format(**tables),
                        {
                            **params,
                            "step": STEPS[granularity],
                            "received_since": state.rolled_up_until - OVERLAP,
                        },
                    )
                    written += cursor.rowcount
        # A run from later than the window's start leaves points out, so the
        # next one cannot start from it.
        if since is None or since <= window:
            state.rolled_up_until = started
            state.save(update_fields=["rolled_up_until"])
    return written
