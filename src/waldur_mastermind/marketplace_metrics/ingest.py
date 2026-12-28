"""One way in for custom metric points, whichever protocol carried them.

Authorization is all or nothing: a caller who may not report for one of the
resources in a request gets 403 and nothing is written, so a refusal never
tells an outsider anything about a resource. Everything else is decided point
by point and refused points come back with a reason, the way OTLP reports
partial success, so one bad point does not cost a service its whole batch.

Points Waldur collects itself, by polling a backend, go in through record():
there is no caller to authorize, and every other rule applies unchanged.
"""

import dataclasses
import datetime
import decimal
import hashlib
import json
import math
import uuid as uuid_lib

from django.db import transaction
from django.db.models import F, Q, Value
from django.db.models.functions import Greatest
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from waldur_core.core import access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import has_permission_on_any_source
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace_metrics.settings_groups import MetricsSettings

from . import enums, models, retention

# A clock slightly ahead is normal; one reporting next week is a bug, and its
# points would win every "latest value" until then.
MAX_CLOCK_SKEW = datetime.timedelta(hours=1)
MAX_ATTRIBUTE_VALUE_LENGTH = 256
MAX_VALUE = decimal.Decimal(10) ** 18
QUANTUM = decimal.Decimal("0.000001")
REPORTABLE_STATES = (
    ResourceStates.OK,
    ResourceStates.UPDATING,
    ResourceStates.TERMINATING,
)


@dataclasses.dataclass
class Point:
    resource_uuid: str
    metric: str
    timestamp: datetime.datetime
    value: decimal.Decimal
    attributes: dict = dataclasses.field(default_factory=dict)
    # Present for a cumulative counter: when the running total started.
    start_time: datetime.datetime | None = None
    # What the sender says the point is. The native endpoint leaves it to the
    # definition; OTLP states it, and a mismatch is refused rather than guessed.
    reported_kind: str | None = None


@dataclasses.dataclass
class Result:
    accepted: int = 0
    rejected: list = dataclasses.field(default_factory=list)

    def reject(self, index, reason):
        self.rejected.append({"index": index, "reason": str(reason)})


class Rejected(Exception):
    pass


# Where a provider-side role can be held: on the offering (offering manager),
# its organization (owner) or the organization's ServiceProvider record
# (service provider manager).
OFFERING_PROVIDER_SOURCES = ["*", "customer", "customer.serviceprovider"]

# Metrics Waldur measures itself and records with record(). Nobody reports
# them, or a reporter could change what Waldur counted; apps add theirs on
# startup.
RESERVED_KEYS: set[str] = set()


# What can_report, applied to every resource of a request, lets through, for
# the API schema. Change the two together.
REPORTS_POINTS = access.custom(
    "Staff, or who holds RESOURCE.SET_USAGE on the offering of every resource "
    "in the request, on its organization or on its service provider; otherwise "
    "nothing is recorded."
)


def can_report(request, resource):
    return has_permission_on_any_source(
        request,
        PermissionEnum.SET_RESOURCE_USAGE,
        resource.offering,
        OFFERING_PROVIDER_SOURCES,
    )


def attributes_hash(attributes):
    return hashlib.sha256(
        json.dumps(attributes, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def normalize_uuid(value):
    """Any valid UUID spelling, as the hex the database keys on; None if invalid."""
    try:
        return uuid_lib.UUID(str(value)).hex
    except (ValueError, AttributeError, TypeError):
        return None


def _resolve_resources(request, points):
    uuids = {normalize_uuid(p.resource_uuid) for p in points}
    if None in uuids:
        # Unknown and forbidden look the same to the caller.
        raise PermissionDenied()
    resources = {
        r.uuid.hex: r
        for r in resources_models.Resource.objects.filter(
            uuid__in=uuids
        ).select_related("offering", "offering__customer")
    }
    for uuid in uuids:
        resource = resources.get(uuid)
        if resource is None or not can_report(request, resource):
            raise PermissionDenied()
    return resources


class _Context:
    def __init__(self):
        self.metrics_by_offering = {}
        self.series = {}
        self.series_of = {}
        self.kept_from = {}

    def oldest_kept(self, definition, now):
        if definition.id not in self.kept_from:
            self.kept_from[definition.id] = retention.oldest_kept(
                definition.retention_policy, now
            )
        return self.kept_from[definition.id]

    def offering_metric(self, offering, key):
        if offering.id not in self.metrics_by_offering:
            self.metrics_by_offering[offering.id] = {
                om.definition.key: om
                for om in models.OfferingMetric.objects.filter(
                    offering=offering
                ).select_related("definition__retention_policy")
            }
        return self.metrics_by_offering[offering.id].get(key)

    def existing_series(self, resource, offering_metric):
        cache_key = (resource.id, offering_metric.id)
        if cache_key not in self.series_of:
            self.series_of[cache_key] = list(
                models.MetricSeries.objects.filter(
                    resource=resource, offering_metric=offering_metric
                )
            )
        return self.series_of[cache_key]


def _validate_value(value):
    try:
        value = decimal.Decimal(value)
    except (decimal.InvalidOperation, TypeError, ValueError):
        raise Rejected("Value is not a number.")
    if not value.is_finite() or abs(value) >= MAX_VALUE:
        raise Rejected("Value is out of range.")
    return value.quantize(QUANTUM, rounding=decimal.ROUND_HALF_EVEN)


def _validate_timestamp(timestamp, now, definition):
    if timestamp > now + MAX_CLOCK_SKEW:
        raise Rejected("Timestamp is in the future.")
    if timestamp < now - datetime.timedelta(days=definition.late_data_window):
        raise Rejected("Timestamp is older than the late-data window.")


def _validate_attributes(attributes, definition):
    if not isinstance(attributes, dict):
        raise Rejected("Attributes must be a map of names to values.")
    allowed = set(definition.attribute_keys or [])
    for key, value in attributes.items():
        if key not in allowed:
            raise Rejected(
                f"Attribute {key} is not declared by metric {definition.key}."
            )
        if isinstance(value, bool) or isinstance(value, int):
            continue
        if isinstance(value, float):
            # Postgres jsonb has no NaN or Infinity; storing one would fail
            # the whole batch instead of this point.
            if not math.isfinite(value):
                raise Rejected(f"Attribute {key} must be a finite number.")
            continue
        if not isinstance(value, str):
            raise Rejected(f"Attribute {key} must be a text, number or boolean.")
        if len(value) > MAX_ATTRIBUTE_VALUE_LENGTH:
            raise Rejected(f"Attribute {key} is too long.")
        if "\x00" in value:
            raise Rejected(f"Attribute {key} contains a NUL character.")


def _offering_metric(context, resource, point):
    offering_metric = context.offering_metric(resource.offering, point.metric)
    if offering_metric is None:
        raise Rejected(
            f"Metric {point.metric} is not adopted by the resource's offering."
        )
    if offering_metric.state == enums.OfferingMetricStates.ARCHIVED:
        raise Rejected(f"Metric {point.metric} is archived.")
    if offering_metric.state == enums.OfferingMetricStates.PAUSED:
        raise Rejected(f"Metric {point.metric} is paused.")
    kind = offering_metric.definition.kind
    if point.reported_kind and point.reported_kind != kind:
        raise Rejected(
            f"Metric {point.metric} is a {kind}, not a {point.reported_kind}."
        )
    if point.start_time is not None and kind != enums.MetricKinds.COUNTER:
        raise Rejected("Only a counter can be reported as a running total.")
    return offering_metric


def _series(context, resource, offering_metric, attributes):
    digest = attributes_hash(attributes)
    cache_key = (resource.id, offering_metric.id, digest)
    if cache_key in context.series:
        return context.series[cache_key]
    existing = context.existing_series(resource, offering_metric)
    for series in existing:
        if series.attributes_hash == digest:
            context.series[cache_key] = series
            return series
    if len(existing) >= MetricsSettings.load().max_series_per_resource_metric:
        raise Rejected("Too many attribute combinations for this metric and resource.")
    limit = offering_metric.definition.max_attribute_values
    for key, value in attributes.items():
        values = {s.attributes.get(key) for s in existing if key in s.attributes}
        if value not in values and len(values) >= limit:
            raise Rejected(f"Attribute {key} has too many distinct values.")
    series, _created = models.MetricSeries.objects.get_or_create(
        resource=resource,
        offering_metric=offering_metric,
        attributes_hash=digest,
        defaults={"attributes": attributes},
    )
    existing.append(series)
    context.series[cache_key] = series
    return series


def _check_stateless(offering_metric, point, value):
    """Refusals that need no counter state, made before any series exists."""
    if offering_metric.definition.kind != enums.MetricKinds.COUNTER:
        return
    if point.start_time is None and value < 0:
        raise Rejected("A counter cannot decrease.")
    if point.start_time is not None and point.start_time > point.timestamp:
        raise Rejected("A running total cannot start after it was measured.")


def _counter_increment(series, point, value, now, definition):
    """Turn a counter point into the increment it stands for.

    A delta point already is one. A running total is compared with the last
    one: a new start time or a smaller total means the counter restarted, and
    the total counts from zero again.

    The first total of a series is credited in full only when the counter
    started inside the late-data window. A counter that has been running for
    longer, say a service adopting a metric mid-life, is taken as a baseline:
    the points before it were never reported, so crediting them all at once
    would put months of activity into one moment.
    """
    if point.start_time is None:
        return value
    if series.last_timestamp is not None and point.timestamp <= series.last_timestamp:
        if point.start_time == series.start_time and value == series.last_value:
            return None  # a retry of the last total: nothing new
        raise Rejected("Running total is older than the last one reported.")
    first = series.last_value is None
    restarted = (
        first or series.start_time != point.start_time or value < series.last_value
    )
    if not restarted:
        increment = value - series.last_value
    elif first and point.start_time < now - datetime.timedelta(
        days=definition.late_data_window
    ):
        increment = None
    else:
        increment = value
    series.start_time = point.start_time
    series.last_value = value
    series.last_timestamp = point.timestamp
    series._counter_state_changed = True
    return increment


def _lock_running_totals(entries):
    """Lock every series that carries a running total, in one go, by pk.

    Locking them one by one in the order points arrive lets two requests take
    the same two series in opposite order and deadlock.
    """
    by_id = {
        series.id: series
        for _, point, series, _, _ in entries
        if point.start_time is not None
    }
    if not by_id:
        return
    for locked in (
        models.MetricSeries.objects.select_for_update()
        .filter(pk__in=sorted(by_id))
        .order_by("pk")
    ):
        series = by_id[locked.pk]
        series.start_time = locked.start_time
        series.last_value = locked.last_value
        series.last_timestamp = locked.last_timestamp


# last_reported_at is only moved once it is this old. Every resource of an
# offering shares the metric row, so stamping it on every request makes
# concurrent requests queue on its lock until they commit, and inside
# marketplace_openstack's _store until that outer transaction ends.
STAMP_RESOLUTION = datetime.timedelta(minutes=1)


def _stale(now):
    return Q(last_reported_at__isnull=True) | Q(
        last_reported_at__lt=now - STAMP_RESOLUTION
    )


def _mark_reported(offering_metric_ids, now):
    """Note that the metrics took points now: one update, last in the transaction.

    It comes last so the row locks are held for as little of the transaction
    as possible: until commit, or until the caller's own transaction ends when
    record() runs inside one. Rows are locked by pk first, as
    _lock_running_totals does, so two requests covering the same metrics
    cannot take them in opposite order.

    The lock is FOR NO KEY UPDATE, what the UPDATE itself takes. A plain
    FOR UPDATE would also block the FOR KEY SHARE that a MetricSeries insert
    takes on its metric when its deferred foreign key is checked at commit,
    making requests that only created a series wait for this one.

    Greatest keeps the time from going back when an earlier request commits
    later; PostgreSQL's GREATEST skips the NULL of a metric never reported.

    Only metrics whose stamp is older than STAMP_RESOLUTION are locked and
    updated: a request that waited for another one's lock finds the row
    fresh after it commits, and leaves it alone.
    """
    if not offering_metric_ids:
        return
    ids = sorted(offering_metric_ids)
    list(
        models.OfferingMetric.objects.select_for_update(no_key=True)
        .filter(_stale(now), pk__in=ids)
        .order_by("pk")
        .values_list("pk", flat=True)
    )
    models.OfferingMetric.objects.filter(_stale(now), pk__in=ids).update(
        last_reported_at=Greatest(F("last_reported_at"), Value(now))
    )


def ingest(request, points):
    metrics_settings = MetricsSettings.load()
    if len(points) > metrics_settings.max_points_per_request:
        raise Rejected(
            f"At most {metrics_settings.max_points_per_request} points per request."
        )
    if not points:
        return Result()
    return _ingest(points, _resolve_resources(request, points))


def record(resource, points):
    """Points Waldur measured itself for one resource it already holds."""
    if not points:
        return Result()
    if any(normalize_uuid(p.resource_uuid) != resource.uuid.hex for p in points):
        raise ValueError("Every point must belong to the resource being recorded.")
    return _ingest(points, {resource.uuid.hex: resource}, measured=True)


def _ingest(points, resources, measured=False):
    """Validate and store points; measured when Waldur took them itself."""
    result = Result()
    now = timezone.now()
    context = _Context()
    rows = {}

    # Running totals have to be applied in time order per series.
    order = sorted(range(len(points)), key=lambda i: points[i].timestamp)
    with transaction.atomic():
        # Pass 1: everything that needs no counter state. A series is only
        # created for a point that got this far.
        entries = []
        reported = set()
        for index in order:
            point = points[index]
            try:
                if not measured and point.metric in RESERVED_KEYS:
                    raise Rejected(f"Waldur measures metric {point.metric} itself.")
                resource = resources[normalize_uuid(point.resource_uuid)]
                if resource.state not in REPORTABLE_STATES:
                    raise Rejected("Resource is not in a state that accepts metrics.")
                offering_metric = _offering_metric(context, resource, point)
                _validate_timestamp(point.timestamp, now, offering_metric.definition)
                if point.timestamp < context.oldest_kept(
                    offering_metric.definition, now
                ):
                    # No roll-up reaches it, and retention would soon delete
                    # it. Reached when a window outgrew its policy unchecked:
                    # the global setting, or the default policy swapped.
                    raise Rejected("Timestamp is older than the late-data window.")
                value = _validate_value(point.value)
                _validate_attributes(point.attributes, offering_metric.definition)
                _check_stateless(offering_metric, point, value)
                series = _series(context, resource, offering_metric, point.attributes)
                if series.trimmed_before and point.timestamp < series.trimmed_before:
                    # Retention trimmed that day; a point would leave it partial.
                    # Reached when a definition moved off a shorter policy.
                    raise Rejected("Timestamp is older than the late-data window.")
            except Rejected as e:
                result.reject(index, e)
                continue
            entries.append((index, point, series, value, offering_metric))

        _lock_running_totals(entries)

        # Pass 2: counters, in time order, against the locked state.
        for index, point, series, value, offering_metric in entries:
            try:
                if offering_metric.definition.kind == enums.MetricKinds.COUNTER:
                    value = _counter_increment(
                        series, point, value, now, offering_metric.definition
                    )
            except Rejected as e:
                result.reject(index, e)
                continue
            result.accepted += 1
            # A metric stamped within the last minute needs no lock or update.
            last = offering_metric.last_reported_at
            if last is None or last < now - STAMP_RESOLUTION:
                reported.add(offering_metric.pk)
            if value is not None:
                # The same series and timestamp twice in one batch: last wins,
                # as a correction sent later would.
                rows[(series.id, point.timestamp)] = models.MetricPoint(
                    series=series,
                    timestamp=point.timestamp,
                    value=value,
                    received_at=now,
                )
        # A correction is received anew, so the roll-up recomputes its bucket.
        models.MetricPoint.objects.bulk_create(
            rows.values(),
            update_conflicts=True,
            unique_fields=["series", "timestamp"],
            update_fields=["value", "received_at"],
        )
        changed = [
            s
            for s in context.series.values()
            if getattr(s, "_counter_state_changed", False)
        ]
        if changed:
            models.MetricSeries.objects.bulk_update(
                changed, ["start_time", "last_value", "last_timestamp"]
            )
        _mark_reported(reported, now)
    result.rejected.sort(key=lambda r: r["index"])
    return result
