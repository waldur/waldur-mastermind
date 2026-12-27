import datetime
import importlib
import types
from decimal import Decimal
from unittest import mock

from django.apps import apps as django_apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from freezegun import freeze_time

from waldur_core.configuration import config
from waldur_core.configuration.testing import override_config
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.tests import factories as marketplace_factories
from waldur_mastermind.marketplace_metrics import (
    enums,
    models,
    packs,
    retention,
    rollups,
)
from waldur_mastermind.marketplace_metrics.handlers import projects_with_metrics

from . import factories

NOW = datetime.datetime(2026, 10, 15, 12, 30, tzinfo=datetime.UTC)


def at(**ago):
    return NOW - datetime.timedelta(**ago)


@freeze_time(NOW)
class RollupTest(TestCase):
    def setUp(self):
        self.gauge = factories.MetricSeriesFactory(
            offering_metric=factories.OfferingMetricFactory(
                definition=factories.MetricDefinitionFactory(
                    kind=enums.MetricKinds.GAUGE
                )
            )
        )
        self.counter = factories.MetricSeriesFactory()

    def add(self, series, value, **ago):
        models.MetricPoint.objects.create(
            series=series, timestamp=at(**ago), value=value
        )

    def rollup(self, series, granularity, bucket):
        return models.MetricRollup.objects.get(
            series=series, granularity=granularity, bucket_start=bucket
        )

    def test_hourly_and_daily_buckets_summarise_points(self):
        self.add(self.gauge, 4, minutes=25)  # 12:05
        self.add(self.gauge, 8, minutes=15)  # 12:15
        self.add(self.gauge, 2, hours=3)  # 09:30

        rollups.roll_up()

        hour = self.rollup(
            self.gauge,
            enums.Granularities.HOUR,
            NOW.replace(minute=0),
        )
        self.assertEqual(
            (hour.count, hour.sum, hour.min, hour.max, hour.last),
            (2, Decimal(12), Decimal(4), Decimal(8), Decimal(8)),
        )
        day = self.rollup(
            self.gauge, enums.Granularities.DAY, NOW.replace(hour=0, minute=0)
        )
        self.assertEqual((day.count, day.sum, day.last), (3, Decimal(14), Decimal(8)))

    def later(self, minutes):
        return freeze_time(NOW + datetime.timedelta(minutes=minutes))

    def test_a_late_correction_inside_the_window_is_picked_up(self):
        self.add(self.counter, 5, days=3)
        rollups.roll_up()
        with self.later(30):
            rollups.roll_up()

        with self.later(60):
            # As ingest corrects a point: received anew.
            models.MetricPoint.objects.filter(series=self.counter).update(
                value=7, received_at=timezone.now()
            )
            rollups.roll_up()

        day = models.MetricRollup.objects.get(
            series=self.counter, granularity=enums.Granularities.DAY
        )
        self.assertEqual(day.sum, Decimal(7))

    def test_buckets_before_the_window_are_left_alone(self):
        self.add(self.counter, 5, days=20)
        rollups.roll_up(since=at(days=30))
        # Changed without being received again: ingest refuses such a point.
        models.MetricPoint.objects.filter(series=self.counter).update(
            value=7, received_at=at(hours=1)
        )

        rollups.roll_up()
        rollups.roll_up(whole_window=True)

        day = models.MetricRollup.objects.get(
            series=self.counter, granularity=enums.Granularities.DAY
        )
        self.assertEqual(day.sum, Decimal(5))

    def test_a_run_writes_only_what_changed(self):
        self.add(self.gauge, 4, minutes=25)
        self.add(self.counter, 5, days=3)
        # An hourly and a daily bucket of each series.
        self.assertEqual(rollups.roll_up(), 4)

        # Within the overlap the points are looked at again, and unchanged.
        with self.later(30):
            self.assertEqual(rollups.roll_up(), 0)
            self.assertEqual(rollups.roll_up(whole_window=True), 0)
        # Past it, nothing is new.
        with self.later(60):
            self.assertEqual(rollups.roll_up(), 0)

    def test_only_buckets_with_newly_received_points_are_recomputed(self):
        self.add(self.gauge, 4, hours=2)
        self.add(self.counter, 5, days=3)
        rollups.roll_up()
        # The next run looks once more at what the last one may have missed.
        with self.later(30):
            rollups.roll_up()
        # Wrong, to show which buckets a run recomputes.
        models.MetricRollup.objects.filter(series=self.gauge).update(sum=999)
        later = NOW + datetime.timedelta(hours=1)

        with freeze_time(later):
            # A late point, received now, for a bucket three days old.
            models.MetricPoint.objects.create(
                series=self.counter, timestamp=at(days=3, minutes=5), value=2
            )
            written = rollups.roll_up()

        self.assertEqual(written, 2)
        day = self.rollup(
            self.counter,
            enums.Granularities.DAY,
            at(days=3).replace(hour=0, minute=0),
        )
        self.assertEqual(day.sum, Decimal(7))
        gauge_sums = models.MetricRollup.objects.filter(series=self.gauge)
        self.assertEqual(set(gauge_sums.values_list("sum", flat=True)), {999})

        # The daily run recomputes the whole window, and puts it right.
        with freeze_time(later):
            rollups.roll_up(whole_window=True)
        self.assertEqual(set(gauge_sums.values_list("sum", flat=True)), {4})

    def test_a_point_committed_after_a_run_it_was_received_before_is_rolled_up(
        self,
    ):
        rollups.roll_up()

        with self.later(15):
            # Received before the run started, committed after it: within
            # the overlap it is rolled up; before it, left to the daily run.
            for series, received in ((self.counter, 14), (self.gauge, 16)):
                models.MetricPoint.objects.create(
                    series=series,
                    timestamp=at(minutes=5),
                    value=3,
                    received_at=at(minutes=received),
                )
            rollups.roll_up()

        hour = self.rollup(
            self.counter, enums.Granularities.HOUR, NOW.replace(minute=0)
        )
        self.assertEqual(hour.sum, Decimal(3))
        self.assertFalse(models.MetricRollup.objects.filter(series=self.gauge))

    def test_a_run_from_inside_the_window_does_not_move_the_next_start(self):
        rollups.roll_up(since=at(hours=1))

        self.assertIsNone(models.RollupState.objects.get().rolled_up_until)

    def test_a_sum_is_clamped_to_what_its_column_holds(self):
        self.add(self.counter, 6, minutes=10)
        self.add(self.counter, 7, minutes=20)

        with mock.patch.object(rollups, "MAX_SUM", Decimal(10)):
            rollups.roll_up()

        hour = self.rollup(
            self.counter, enums.Granularities.HOUR, NOW.replace(minute=0)
        )
        self.assertEqual(hour.sum, Decimal(10))

    def test_a_point_stored_without_received_at_gets_it_from_the_database(self):
        # As code from before the column, during a rolling deploy.
        with connection.cursor() as cursor:
            cursor.execute(
                f"INSERT INTO {models.MetricPoint._meta.db_table} "
                "(series_id, timestamp, value) VALUES (%s, %s, %s)",
                [self.counter.id, at(minutes=5), 1],
            )

        self.assertIsNotNone(models.MetricPoint.objects.get().received_at)

    def test_without_a_previous_run_the_whole_window_is_recomputed(self):
        self.add(self.counter, 5, days=3)
        rollups.roll_up()
        models.MetricRollup.objects.filter(series=self.counter).update(sum=999)
        models.RollupState.objects.all().delete()

        with freeze_time(NOW + datetime.timedelta(hours=1)):
            rollups.roll_up()

        sums = models.MetricRollup.objects.filter(series=self.counter)
        self.assertEqual(set(sums.values_list("sum", flat=True)), {5})


@freeze_time(NOW)
class RetentionTest(TestCase):
    def setUp(self):
        self.policy = models.RetentionPolicy.objects.create(
            name="short", raw_days=10, hourly_days=20, daily_days=40
        )
        definition = factories.MetricDefinitionFactory(retention_policy=self.policy)
        self.series = factories.MetricSeriesFactory(
            offering_metric=factories.OfferingMetricFactory(definition=definition)
        )
        self.default_series = factories.MetricSeriesFactory()

    def add(self, series, **ago):
        models.MetricPoint.objects.create(series=series, timestamp=at(**ago), value=1)

    def add_rollup(self, series, granularity, **ago):
        models.MetricRollup.objects.create(
            series=series,
            granularity=granularity,
            bucket_start=at(**ago),
            count=1,
            sum=1,
            min=1,
            max=1,
            last=1,
            last_timestamp=at(**ago),
        )

    def test_each_tier_expires_on_its_own_schedule(self):
        for days in (5, 15):
            self.add(self.series, days=days)
        for days in (15, 25):
            self.add_rollup(self.series, enums.Granularities.HOUR, days=days)
        for days in (30, 50):
            self.add_rollup(self.series, enums.Granularities.DAY, days=days)

        retention.enforce()

        self.assertEqual(
            models.MetricPoint.objects.filter(series=self.series).count(), 1
        )
        remaining = models.MetricRollup.objects.filter(series=self.series)
        self.assertEqual(
            sorted(remaining.values_list("granularity", flat=True)),
            [enums.Granularities.DAY, enums.Granularities.HOUR],
        )

    def test_definitions_without_a_policy_follow_the_default(self):
        self.add(self.default_series, days=60)
        self.add(self.default_series, days=100)

        retention.enforce()

        # "standard" keeps raw points for 90 days.
        self.assertEqual(
            models.MetricPoint.objects.filter(series=self.default_series).count(), 1
        )

    def test_a_series_with_nothing_left_is_dropped(self):
        models.MetricSeries.objects.filter(pk=self.series.pk).update(created=at(days=5))
        self.add(self.series, days=15)

        retention.enforce()

        self.assertFalse(models.MetricSeries.objects.filter(pk=self.series.pk).exists())

    def test_archived_metrics_are_purged_after_the_grace_period(self):
        offering_metric = self.series.offering_metric
        self.add(self.series, days=1)
        models.OfferingMetric.objects.filter(pk=offering_metric.pk).update(
            state=enums.OfferingMetricStates.ARCHIVED, modified=at(days=31)
        )

        retention.purge_archived()

        self.assertFalse(
            models.OfferingMetric.objects.filter(pk=offering_metric.pk).exists()
        )
        self.assertFalse(
            models.MetricPoint.objects.filter(series__pk=self.series.pk).exists()
        )


class HasMetricsTest(TestCase):
    def test_only_running_resources_of_offerings_reporting_a_metric_count(self):
        offering_metric = factories.OfferingMetricFactory()
        running = marketplace_factories.ResourceFactory(
            offering=offering_metric.offering, state=ResourceStates.OK
        )
        # A terminated sibling must not hide the running one.
        marketplace_factories.ResourceFactory(
            offering=offering_metric.offering, state=ResourceStates.TERMINATED
        )
        terminated = marketplace_factories.ResourceFactory(
            offering=factories.OfferingMetricFactory().offering,
            state=ResourceStates.TERMINATED,
        )
        plain = marketplace_factories.ResourceFactory(state=ResourceStates.OK)

        found = projects_with_metrics(
            [running.project_id, terminated.project_id, plain.project_id]
        )

        self.assertEqual(found, {running.project_id})

    def test_an_archived_metric_does_not_count(self):
        offering_metric = factories.OfferingMetricFactory(
            state=enums.OfferingMetricStates.ARCHIVED
        )
        resource = marketplace_factories.ResourceFactory(
            offering=offering_metric.offering, state=ResourceStates.OK
        )

        self.assertEqual(projects_with_metrics([resource.project_id]), set())


@freeze_time(NOW)
class ReviewFixesTest(TestCase):
    def test_a_resumed_metric_is_not_purged(self):
        """Purge was requested while archived; resume came first."""
        series = factories.MetricSeriesFactory()
        offering_metric = series.offering_metric
        models.MetricPoint.objects.create(series=series, timestamp=at(hours=1), value=1)

        self.assertFalse(retention.purge(offering_metric.id))

        self.assertTrue(models.MetricPoint.objects.filter(series=series).exists())

    def test_retention_still_trims_when_the_default_policy_is_gone(self):
        series = factories.MetricSeriesFactory()
        models.MetricPoint.objects.create(
            series=series, timestamp=at(days=100), value=1
        )
        models.RetentionPolicy.objects.filter(name="standard").delete()

        retention.enforce()

        # The built-in defaults keep raw points for 90 days.
        self.assertFalse(models.MetricPoint.objects.filter(series=series).exists())

    def test_a_recompute_never_overwrites_a_bucket_retention_has_trimmed(self):
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=3, hourly_days=10
        )
        series = factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=short
        )
        day = (NOW - datetime.timedelta(days=3)).replace(hour=0, minute=0)
        for hour in (1, 23):
            models.MetricPoint.objects.create(
                series=series, timestamp=day + datetime.timedelta(hours=hour), value=5
            )
        # Rolled up while the day was still recent.
        with freeze_time(NOW - datetime.timedelta(days=2)):
            rollups.roll_up(whole_window=True)
        # Retention trims the day's early hours, which lie past raw_days.
        retention.enforce()
        self.assertEqual(models.MetricPoint.objects.filter(series=series).count(), 1)

        rollups.roll_up(whole_window=True)

        daily = models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY, bucket_start=day
        )
        self.assertEqual((daily.count, daily.sum), (2, Decimal(10)))


@freeze_time(NOW)
class TrimMarkTest(TestCase):
    def setUp(self):
        self.short = models.RetentionPolicy.objects.create(
            name="short", raw_days=8, hourly_days=400
        )
        self.series = factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=self.short
        )
        self.day = (NOW - datetime.timedelta(days=20)).replace(hour=0, minute=0)

    def add(self, value, hour, day=None):
        models.MetricPoint.objects.create(
            series=self.series,
            timestamp=(day or self.day) + datetime.timedelta(hours=hour),
            value=value,
        )

    def widen(self):
        """Move the definition to the default policy with a 35-day window."""
        models.MetricDefinition.objects.filter(
            pk=self.series.offering_metric.definition_id
        ).update(retention_policy=None, late_data_days=35)

    def daily(self):
        rollup = models.MetricRollup.objects.get(
            series=self.series,
            granularity=enums.Granularities.DAY,
            bucket_start=self.day,
        )
        return rollup.count, rollup.sum

    def test_retention_marks_the_midnight_after_its_cutoff(self):
        self.add(1, hour=3)

        retention.enforce()

        self.series.refresh_from_db()
        cutoff_day = (NOW - datetime.timedelta(days=8)).replace(hour=0, minute=0)
        self.assertEqual(
            self.series.trimmed_before, cutoff_day + datetime.timedelta(days=1)
        )

    def test_the_mark_never_moves_back(self):
        later = NOW.replace(hour=0, minute=0)
        self.series.trimmed_before = later
        self.series.save()
        self.add(1, hour=3)

        retention.enforce()

        self.series.refresh_from_db()
        self.assertEqual(self.series.trimmed_before, later)

    def test_every_series_that_loses_points_is_marked_in_the_same_step(self):
        self.add(1, hour=3)
        trim = retention._trim_points
        moved = []

        def move_then_trim(points, cutoff):
            if not points.filter(series=self.series).exists():
                return trim(points, cutoff)  # another policy's pass
            # A definition moves onto the policy while enforce is running.
            other = factories.MetricSeriesFactory()
            models.MetricPoint.objects.create(series=other, timestamp=self.day, value=1)
            models.MetricDefinition.objects.filter(
                pk=other.offering_metric.definition_id
            ).update(retention_policy=self.short)
            moved.append(other)
            return trim(points, cutoff)

        with mock.patch.object(retention, "_trim_points", move_then_trim):
            retention.enforce()

        other = moved[-1]
        other.refresh_from_db()
        self.assertFalse(models.MetricPoint.objects.filter(series=other).exists())
        self.assertIsNotNone(other.trimmed_before)

    def test_a_series_retention_has_not_touched_keeps_no_mark(self):
        self.add(1, hour=3, day=NOW.replace(hour=0, minute=0))

        retention.enforce()

        self.series.refresh_from_db()
        self.assertIsNone(self.series.trimmed_before)

    def test_late_points_never_rebuild_a_trimmed_day(self):
        """Moved to a longer policy and window, then sent a few late points."""
        for hour in range(4):
            self.add(10, hour=hour)
        with freeze_time(self.day + datetime.timedelta(days=1)):
            rollups.roll_up(whole_window=True)
        retention.enforce()
        self.series.refresh_from_db()
        trimmed_before = self.series.trimmed_before
        assert trimmed_before is not None
        self.assertGreater(trimmed_before, self.day)
        self.widen()
        self.assertEqual(
            rollups.recompute_since(),
            NOW.replace(hour=0, minute=0) - datetime.timedelta(days=35),
        )
        # Points inside the day again, as ingest would have refused them.
        for hour in range(4):
            self.add(1, hour=hour)

        rollups.roll_up(whole_window=True)
        rollups.roll_up()

        self.assertEqual(self.daily(), (4, Decimal(40)))

    def test_points_between_the_cutoff_and_the_mark_are_not_rolled_up(self):
        cutoff_day = (NOW - datetime.timedelta(days=8)).replace(hour=0, minute=0)
        early = cutoff_day + datetime.timedelta(hours=1)
        late = cutoff_day + datetime.timedelta(hours=23)
        for moment in (early, late):
            models.MetricPoint.objects.create(
                series=self.series, timestamp=moment, value=5
            )
        with freeze_time(cutoff_day + datetime.timedelta(days=1)):
            rollups.roll_up(whole_window=True)
        retention.enforce()
        self.widen()
        models.MetricPoint.objects.filter(series=self.series).update(value=7)

        rollups.roll_up(whole_window=True)

        daily = models.MetricRollup.objects.get(
            series=self.series,
            granularity=enums.Granularities.DAY,
            bucket_start=cutoff_day,
        )
        self.assertEqual((daily.count, daily.sum), (2, Decimal(10)))


@freeze_time(NOW)
class TrimMarkBackfillTest(TestCase):
    def run_backfill(self):
        migration = importlib.import_module(
            "waldur_mastermind.marketplace_metrics.migrations.0009_backfill_trim_marks"
        )
        migration.backfill_trim_marks(
            django_apps, types.SimpleNamespace(connection=connection)
        )

    def rollup(self, series, bucket_start, granularity=enums.Granularities.HOUR):
        models.MetricRollup.objects.create(
            series=series,
            granularity=granularity,
            bucket_start=bucket_start,
            count=1,
            sum=1,
            min=1,
            max=1,
            last=1,
            last_timestamp=bucket_start,
        )

    def point(self, series, **ago):
        models.MetricPoint.objects.create(series=series, timestamp=at(**ago), value=1)

    def midnight_after(self, **ago):
        moment = at(**ago).replace(hour=0, minute=0, second=0, microsecond=0)
        return moment + datetime.timedelta(days=1)

    def test_a_trimmed_series_is_marked_where_its_policy_cuts(self):
        # The default policy keeps raw points 90 days.
        trimmed = factories.MetricSeriesFactory()
        self.rollup(trimmed, at(days=95))
        self.point(trimmed, days=60)

        self.run_backfill()

        trimmed.refresh_from_db()
        self.assertEqual(trimmed.trimmed_before, self.midnight_after(days=90))

    def test_a_series_that_resumed_after_a_gap_keeps_its_live_window(self):
        resumed = factories.MetricSeriesFactory()
        self.rollup(resumed, at(days=60), enums.Granularities.DAY)
        self.point(resumed, days=3)

        self.run_backfill()

        resumed.refresh_from_db()
        self.assertEqual(resumed.trimmed_before, self.midnight_after(days=60))

    def test_a_trimmed_day_with_no_point_left_is_closed(self):
        """Its points all went to a shorter policy's cut; whole later days remain."""
        resumed = factories.MetricSeriesFactory()
        day = at(days=20).replace(hour=0, minute=0, second=0, microsecond=0)
        self.rollup(resumed, day, enums.Granularities.DAY)
        self.rollup(resumed, day + datetime.timedelta(hours=3))
        self.point(resumed, days=18)

        self.run_backfill()

        resumed.refresh_from_db()
        self.assertEqual(resumed.trimmed_before, day + datetime.timedelta(days=1))

    def test_a_series_emptied_by_a_shorter_policy_is_closed_after_its_last_day(
        self,
    ):
        emptied = factories.MetricSeriesFactory()
        day = at(days=20).replace(hour=0, minute=0, second=0, microsecond=0)
        self.rollup(emptied, day, enums.Granularities.DAY)

        self.run_backfill()

        emptied.refresh_from_db()
        self.assertEqual(emptied.trimmed_before, day + datetime.timedelta(days=1))

    def test_a_series_retention_has_not_run_on_is_marked_after_its_oldest_point(
        self,
    ):
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=10, hourly_days=30
        )
        late = factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=short
        )
        self.rollup(late, at(days=30, hours=2))
        self.point(late, days=30)

        self.run_backfill()

        late.refresh_from_db()
        self.assertEqual(late.trimmed_before, self.midnight_after(days=30))

    def test_a_series_a_shorter_policy_trimmed_before_it_moved_is_marked_after(
        self,
    ):
        """Trimmed at noon 20 days ago under 8 days, then moved to the default."""
        moved = factories.MetricSeriesFactory()
        day = at(days=20).replace(hour=0, minute=0, second=0, microsecond=0)
        self.rollup(moved, day, enums.Granularities.DAY)
        models.MetricRollup.objects.filter(series=moved).update(count=4)
        for hour in (13, 14):
            models.MetricPoint.objects.create(
                series=moved, timestamp=day + datetime.timedelta(hours=hour), value=1
            )

        self.run_backfill()

        moved.refresh_from_db()
        self.assertEqual(moved.trimmed_before, day + datetime.timedelta(days=1))

    def test_a_series_with_roll_ups_and_no_points_is_marked(self):
        emptied = factories.MetricSeriesFactory()
        self.rollup(emptied, at(days=100), enums.Granularities.DAY)

        self.run_backfill()

        emptied.refresh_from_db()
        self.assertEqual(emptied.trimmed_before, self.midnight_after(days=90))

    def test_a_mark_already_set_is_never_moved_back(self):
        series = factories.MetricSeriesFactory()
        self.rollup(series, at(days=95))
        self.point(series, days=60)
        later = self.midnight_after(days=50)
        models.MetricSeries.objects.filter(pk=series.pk).update(trimmed_before=later)

        self.run_backfill()

        series.refresh_from_db()
        self.assertEqual(series.trimmed_before, later)

    def test_an_untouched_series_keeps_no_mark(self):
        whole = factories.MetricSeriesFactory()
        self.rollup(whole, at(days=30).replace(minute=0))
        self.point(whole, days=30)

        self.run_backfill()

        whole.refresh_from_db()
        self.assertIsNone(whole.trimmed_before)


@freeze_time(NOW)
class LateDataWindowTest(TestCase):
    def days_back(self):
        midnight = NOW.replace(hour=0, minute=0)
        return (midnight - rollups.recompute_since()).days

    def adopt(self, late_data_days, **extra):
        return factories.OfferingMetricFactory(
            definition=factories.MetricDefinitionFactory(late_data_days=late_data_days),
            **extra,
        )

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_rollups_recompute_the_longest_window_in_use(self):
        self.adopt(35)
        self.adopt(14)

        self.assertEqual(self.days_back(), 35)

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_the_global_window_holds_when_it_is_the_longest(self):
        self.adopt(3)

        self.assertEqual(self.days_back(), 7)

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_an_archived_or_unadopted_definition_does_not_widen_the_window(self):
        self.adopt(35, state=enums.OfferingMetricStates.ARCHIVED)
        factories.MetricDefinitionFactory(late_data_days=60)

        self.assertEqual(self.days_back(), 7)

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_a_shorter_policy_holding_points_does_not_shorten_the_window(self):
        self.adopt(35)
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=20, hourly_days=30
        )
        factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=short
        )

        self.assertEqual(self.days_back(), 35)

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_the_window_never_reaches_past_every_policys_raw_retention(self):
        # Validation keeps a window shorter than its policy; written directly.
        self.adopt(200)

        # The default policy keeps raw points 90 days, the longest of any.
        self.assertEqual(self.days_back(), 89)

    @override_config(METRICS_LATE_DATA_DAYS=7)
    def test_a_late_point_in_a_long_window_reaches_its_rollup(self):
        series = factories.MetricSeriesFactory(offering_metric=self.adopt(35))
        models.MetricPoint.objects.create(series=series, timestamp=at(days=20), value=5)

        rollups.roll_up()

        day = models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY
        )
        self.assertEqual(day.sum, Decimal(5))


@freeze_time(NOW)
@override_config(METRICS_LATE_DATA_DAYS=7)
class SeriesRangeTest(TestCase):
    """Each series is recomputed over its own window and policy."""

    def setUp(self):
        self.long = factories.OfferingMetricFactory(
            definition=factories.MetricDefinitionFactory(late_data_days=35)
        )

    def add(self, series, value=1, **ago):
        models.MetricPoint.objects.create(
            series=series, timestamp=at(**ago), value=value
        )

    def days(self, series):
        return models.MetricRollup.objects.filter(
            series=series, granularity=enums.Granularities.DAY
        ).count()

    def test_a_series_on_the_global_window_is_not_reread_as_far_as_the_longest(
        self,
    ):
        short = factories.MetricSeriesFactory()
        long = factories.MetricSeriesFactory(offering_metric=self.long)
        for series in (short, long):
            for day in range(30):
                self.add(series, days=day)

        rollups.roll_up(whole_window=True)

        # Today and the 7 days before it, against 30 for the 35-day series.
        self.assertEqual(self.days(short), 8)
        self.assertEqual(self.days(long), 30)

    def trim_without_a_mark(self):
        """A day whose points an older worker trims, rolled up before that.

        Workers on older code trim without marking during a deploy.
        """
        policy = models.RetentionPolicy.objects.create(
            name="ten", raw_days=10, hourly_days=400
        )
        series = factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=policy
        )
        day = (NOW - datetime.timedelta(days=9)).replace(hour=0, minute=0)
        for hour in range(24):
            models.MetricPoint.objects.create(
                series=series, timestamp=day + datetime.timedelta(hours=hour), value=1
            )
        with freeze_time(day + datetime.timedelta(days=1)):
            rollups.roll_up(whole_window=True)
        # What enforce() did before trim marks: delete, mark nothing.
        later = NOW + datetime.timedelta(days=1)
        models.MetricPoint.objects.filter(
            timestamp__lt=later - datetime.timedelta(days=10)
        ).delete()
        self.assertLess(models.MetricPoint.objects.count(), 24)
        return series, day, later

    def daily_count(self, series, day):
        return models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY, bucket_start=day
        ).count

    def test_a_trim_without_a_mark_never_leaves_a_partial_day(self):
        """The review's scenario: the series' own window keeps the day out.

        The test below covers the raw cut, for a window that outgrew it.
        """
        series, day, later = self.trim_without_a_mark()

        with freeze_time(later):
            rollups.roll_up(whole_window=True)

        self.assertEqual(self.daily_count(series, day), 24)

    def test_the_raw_cut_holds_when_a_window_outgrows_its_policy(self):
        """The global setting is not checked against any policy."""
        series, day, later = self.trim_without_a_mark()

        with freeze_time(later), override_config(METRICS_LATE_DATA_DAYS=30):
            rollups.roll_up(whole_window=True)

        self.assertEqual(self.daily_count(series, day), 24)

    def test_a_point_accepted_under_a_window_that_shrank_is_still_rolled_up(self):
        series = factories.MetricSeriesFactory(offering_metric=self.long)
        rollups.roll_up()
        self.add(series, value=5, days=20)
        models.MetricDefinition.objects.filter(pk=self.long.definition_id).update(
            late_data_days=None
        )

        rollups.roll_up()

        daily = models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY
        )
        self.assertEqual(daily.sum, Decimal(5))

    def test_a_window_run_takes_in_what_was_received_since_the_last_run(self):
        """A window run moves the next start past a point its window leaves out."""
        series = factories.MetricSeriesFactory(offering_metric=self.long)
        rollups.roll_up()
        later = NOW + datetime.timedelta(hours=1)
        with freeze_time(later):
            self.add(series, value=5, days=20)
            models.MetricDefinition.objects.filter(pk=self.long.definition_id).update(
                late_data_days=None
            )
            rollups.roll_up(whole_window=True)

        daily = models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY
        )
        self.assertEqual(daily.sum, Decimal(5))

    def test_a_shrunk_window_leaves_the_roll_ups_before_it_alone(self):
        series = factories.MetricSeriesFactory(offering_metric=self.long)
        self.add(series, value=5, days=20)
        rollups.roll_up(whole_window=True)
        models.MetricDefinition.objects.filter(pk=self.long.definition_id).update(
            late_data_days=None
        )
        # Changed without being received again: ingest refuses such a point.
        models.MetricPoint.objects.filter(series=series).update(
            value=9, received_at=at(hours=1)
        )

        rollups.roll_up(whole_window=True)

        daily = models.MetricRollup.objects.get(
            series=series, granularity=enums.Granularities.DAY
        )
        self.assertEqual(daily.sum, Decimal(5))

    def test_an_explicit_start_reaches_past_a_window_but_not_past_retention(self):
        policy = models.RetentionPolicy.objects.create(
            name="thirty", raw_days=30, hourly_days=400
        )
        series = factories.MetricSeriesFactory(
            offering_metric__definition__retention_policy=policy
        )
        self.add(series, days=20)
        self.add(series, days=31)

        rollups.roll_up(since=at(days=40))

        rolled = models.MetricRollup.objects.filter(
            series=series, granularity=enums.Granularities.DAY
        ).values_list("bucket_start", flat=True)
        self.assertEqual(
            list(rolled), [at(days=20).replace(hour=0, minute=0, second=0)]
        )


class SoftwareWindowMigrationTest(TestCase):
    def run_migration(self):
        migration = importlib.import_module(
            "waldur_mastermind.marketplace_metrics.migrations."
            "0010_software_late_data_window"
        )
        migration.set_software_windows(
            django_apps, types.SimpleNamespace(connection=connection)
        )
        return migration

    def software(self, key, owner_customer=None, **extra):
        """The definition seeding made, or would have made, without a window."""
        fields = {"late_data_days": None, **extra}
        definition = models.MetricDefinition.objects.filter(
            key=key, owner_customer=owner_customer
        ).first()
        if definition is None:
            return factories.MetricDefinitionFactory(
                key=key, owner_customer=owner_customer, **fields
            )
        models.MetricDefinition.objects.filter(pk=definition.pk).update(**fields)
        return definition

    def test_software_definitions_seeded_without_a_window_get_35_days(self):
        empty = self.software("software.jobs")
        chosen = self.software("software.cpu_hours", late_data_days=14)
        private = self.software(
            "software.gpu_hours",
            owner_customer=marketplace_factories.ServiceProviderFactory().customer,
        )
        other = factories.MetricDefinitionFactory()

        self.run_migration()

        for definition, window in (
            (empty, 35),
            (chosen, 14),
            (private, None),
            (other, None),
        ):
            definition.refresh_from_db()
            self.assertEqual(definition.late_data_days, window, definition.key)

    def test_a_policy_too_short_for_35_days_keeps_the_global_window(self):
        short = models.RetentionPolicy.objects.create(
            name="short", raw_days=30, hourly_days=60
        )
        definition = self.software("software.jobs", retention_policy=short)

        self.run_migration()

        definition.refresh_from_db()
        self.assertIsNone(definition.late_data_days)

    def test_without_a_default_policy_the_built_in_raw_days_decide(self):
        models.RetentionPolicy.objects.filter(
            name=config.METRICS_DEFAULT_RETENTION_POLICY
        ).delete()
        definition = self.software("software.jobs", retention_policy=None)

        self.run_migration()

        # The built-in defaults keep raw points 90 days.
        definition.refresh_from_db()
        self.assertEqual(definition.late_data_days, 35)

    def test_it_covers_every_software_definition_the_packs_seed(self):
        migration = self.run_migration()

        seeded = {
            seed.key
            for pack in packs.SEED_PACKS
            for seed in pack.definitions
            if seed.key.startswith("software.")
        }
        self.assertEqual(set(migration.SOFTWARE_KEYS), seeded)
        self.assertEqual(
            migration.SOFTWARE_LATE_DATA_DAYS, packs.DAILY_COUNTER_LATE_DATA_DAYS
        )
