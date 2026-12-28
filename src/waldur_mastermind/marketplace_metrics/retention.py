"""Deleting metric data once its retention policy says it is no longer kept."""

import datetime
import logging

from django.db import transaction
from django.db.models import Exists, Max, OuterRef, Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from waldur_mastermind.marketplace_metrics.settings_groups import MetricsSettings

from . import enums, models

logger = logging.getLogger(__name__)

BATCH_SIZE = 10000


def default_policy():
    """The policy for definitions that name none.

    If it is missing, an unsaved policy with the model's defaults stands in,
    so those definitions are still trimmed instead of kept forever.
    """
    name = MetricsSettings.load().default_retention_policy
    policy = models.RetentionPolicy.objects.filter(name=name).first()
    if policy is None:
        logger.warning(
            "Default metric retention policy %r is missing; using the built-in "
            "defaults until it is restored.",
            name,
        )
        policy = models.RetentionPolicy(name=name)
    return policy


def raw_days(policy):
    """Days a policy keeps raw points; no policy means the default one."""
    return (policy or default_policy()).raw_days


def oldest_kept(policy, now):
    """The midnight after a policy's raw cut; no policy means the default one.

    Retention may already have cut into the day before it, so roll-ups
    recompute no bucket before it and ingest accepts no point before it.
    """
    cut = now - datetime.timedelta(days=raw_days(policy))
    return cut.replace(hour=0, minute=0, second=0, microsecond=0) + datetime.timedelta(
        days=1
    )


def late_data_error(late_data_days, policy, definition=None):
    """Why a definition's window does not fit its policy, or None.

    Roll-ups recompute the window from raw points, so a window as long as
    raw retention would accept points whose day has already been trimmed.
    A saved definition is checked only when its window or policy changes:
    the default policy can be swapped under it by a setting, and an edit to
    an unrelated field should not fail on that.
    """
    if (
        definition is not None
        and definition.pk is not None
        and late_data_days == definition.late_data_days
        and getattr(policy, "pk", None) == definition.retention_policy_id
    ):
        return None
    if late_data_days is not None and late_data_days >= raw_days(policy):
        return _("Must be shorter than the retention policy keeps raw points.")
    return None


def longest_window_served(policy):
    """The longest late-data window of the definitions this policy keeps."""
    served = Q(retention_policy=policy)
    if policy.name == MetricsSettings.load().default_retention_policy:
        served |= Q(retention_policy__isnull=True)
    longest = models.MetricDefinition.objects.filter(served).aggregate(
        longest=Max("late_data_days")
    )["longest"]
    return max(longest or 0, MetricsSettings.load().late_data_days)


def raw_days_error(policy, raw):
    """Why a policy cannot keep raw points this long, or None.

    policy is None for one being created, which serves no definition yet.
    A saved policy is checked only when raw_days changes, for the same
    reason as late_data_error.
    """
    if policy is not None and policy.pk is not None and raw == policy.raw_days:
        return None
    longest = (
        longest_window_served(policy)
        if policy is not None and policy.pk is not None
        else MetricsSettings.load().late_data_days
    )
    if raw <= longest:
        return (
            _(
                "Must exceed the late-data window of every definition that uses "
                "this policy (%s days)."
            )
            % longest
        )
    return None


def _scopes():
    """(policy, series ids) pairs covering every series exactly once."""
    fallback = default_policy()
    scopes = []
    for policy in models.RetentionPolicy.objects.all():
        condition = Q(offering_metric__definition__retention_policy=policy)
        if policy.pk == fallback.pk:
            condition |= Q(offering_metric__definition__retention_policy__isnull=True)
        scopes.append((policy, models.MetricSeries.objects.filter(condition)))
    if fallback.pk is None:
        scopes.append(
            (
                fallback,
                models.MetricSeries.objects.filter(
                    offering_metric__definition__retention_policy__isnull=True
                ),
            )
        )
    return [(policy, series.values("id")) for policy, series in scopes]


def _delete_in_batches(queryset):
    deleted = 0
    while True:
        ids = list(queryset.values_list("id", flat=True)[:BATCH_SIZE])
        if not ids:
            return deleted
        deleted += queryset.model.objects.filter(id__in=ids).delete()[0]


def _trim_points(points, cutoff):
    """Delete raw points before cutoff, marking each series as it loses them.

    The mark is the next midnight: the day the cutoff falls in loses its
    early hours, so neither it nor anything before it may be recomputed or
    reported again. It only ever moves forward, and is set in the same
    transaction as the delete, for exactly the series that batch trims, so
    no series ever loses points unmarked. Series are locked in pk order, as
    ingest locks running totals, so the two never deadlock; a no-key lock
    leaves points free to be inserted meanwhile.
    """
    mark = cutoff.replace(hour=0, minute=0, second=0, microsecond=0)
    mark += datetime.timedelta(days=1)
    deleted = 0
    while True:
        with transaction.atomic():
            batch = list(points.values_list("id", "series_id")[:BATCH_SIZE])
            if not batch:
                return deleted
            series_ids = sorted({series_id for _, series_id in batch})
            list(
                models.MetricSeries.objects.select_for_update(no_key=True)
                .filter(pk__in=series_ids)
                .order_by("pk")
                .values_list("pk", flat=True)
            )
            models.MetricSeries.objects.filter(pk__in=series_ids).filter(
                Q(trimmed_before__isnull=True) | Q(trimmed_before__lt=mark)
            ).update(trimmed_before=mark)
            deleted += models.MetricPoint.objects.filter(
                id__in=[point_id for point_id, _ in batch]
            ).delete()[0]


def enforce():
    now = timezone.now()
    for policy, series in _scopes():
        cutoffs = (
            (models.MetricPoint.objects, "timestamp", policy.raw_days),
            (
                models.MetricRollup.objects.filter(
                    granularity=enums.Granularities.HOUR
                ),
                "bucket_start",
                policy.hourly_days,
            ),
            (
                models.MetricRollup.objects.filter(granularity=enums.Granularities.DAY),
                "bucket_start",
                policy.daily_days,
            ),
        )
        for queryset, field, days in cutoffs:
            if days is None:
                continue
            cutoff = now - datetime.timedelta(days=days)
            expired = queryset.filter(series_id__in=series, **{f"{field}__lt": cutoff})
            if queryset.model is models.MetricPoint:
                deleted = _trim_points(expired, cutoff)
            else:
                deleted = _delete_in_batches(expired)
            if deleted:
                logger.info(
                    "Deleted %s %s rows older than %s under retention policy %s.",
                    deleted,
                    queryset.model.__name__,
                    cutoff,
                    policy.name,
                )
    drop_empty_series(now)


def drop_empty_series(now=None):
    """Series whose data has all expired. A day's grace spares new ones."""
    now = now or timezone.now()
    empty = (
        models.MetricSeries.objects.filter(created__lt=now - datetime.timedelta(days=1))
        .exclude(Exists(models.MetricPoint.objects.filter(series=OuterRef("pk"))))
        .exclude(Exists(models.MetricRollup.objects.filter(series=OuterRef("pk"))))
    )
    return _delete_in_batches(empty)


def purge(offering_metric_id):
    """Delete everything an archived offering metric collected, then the metric.

    The state is checked again under a lock: the metric may have been resumed
    between the request to purge it and this running.
    """
    with transaction.atomic():
        offering_metric = (
            models.OfferingMetric.objects.select_for_update()
            .filter(pk=offering_metric_id, state=enums.OfferingMetricStates.ARCHIVED)
            .first()
        )
        if offering_metric is None:
            return False
        for series_id in offering_metric.series.values_list("id", flat=True):
            _delete_in_batches(models.MetricPoint.objects.filter(series_id=series_id))
            _delete_in_batches(models.MetricRollup.objects.filter(series_id=series_id))
        offering_metric.series.all().delete()
        offering_metric.delete()
    return True


def purge_archived():
    cutoff = timezone.now() - datetime.timedelta(
        days=MetricsSettings.load().archive_grace_days
    )
    for offering_metric_id in models.OfferingMetric.objects.filter(
        state=enums.OfferingMetricStates.ARCHIVED, modified__lt=cutoff
    ).values_list("id", flat=True):
        purge(offering_metric_id)
