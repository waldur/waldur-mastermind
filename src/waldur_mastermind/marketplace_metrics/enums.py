from django.db import models
from django.utils.translation import gettext_lazy as _


class MetricKinds(models.TextChoices):
    """What a reported number is, in OpenTelemetry terms.

    A gauge is a level read at a moment (active learners, median response
    time); a counter counts things that happened (courses completed) and is
    stored as the increment since the previous point, so a period's figure is
    the sum of its points.
    """

    GAUGE = "gauge", _("Gauge")
    COUNTER = "counter", _("Counter")


class GoodDirections(models.TextChoices):
    """Which way a metric has to move to count as an improvement."""

    UP = "up", _("Higher is better")
    DOWN = "down", _("Lower is better")
    NEUTRAL = "neutral", _("Neither")


class DefinitionStates(models.TextChoices):
    ACTIVE = "active", _("Active")
    DEPRECATED = "deprecated", _("Deprecated")


class OfferingMetricStates(models.TextChoices):
    """Lifecycle of a metric an offering has adopted.

    Paused refuses new points but keeps showing what was reported; archived
    also hides the metric from consuming projects. Data stays until retention
    removes it.
    """

    ACTIVE = "active", _("Active")
    PAUSED = "paused", _("Paused")
    ARCHIVED = "archived", _("Archived")


class ProjectAggregations(models.TextChoices):
    """How the figures of a project's resources combine into one."""

    SUM = "sum", _("Add the resource figures up")
    MEAN = "mean", _("Average the resource figures")


class Granularities(models.TextChoices):
    RAW = "raw", _("Raw points")
    HOUR = "hour", _("Hourly")
    DAY = "day", _("Daily")


# The granularities kept as rollups, in the order they are computed.
ROLLUP_GRANULARITIES = (Granularities.HOUR, Granularities.DAY)


class Comparators(models.TextChoices):
    AT_LEAST = "ge", _("At least")
    AT_MOST = "le", _("At most")


class GoalPeriods(models.TextChoices):
    """The stretch of time a goal's figure is computed over."""

    MONTH = "month", _("Calendar month")
    QUARTER = "quarter", _("Calendar quarter")
    ROLLING_30_DAYS = "rolling_30d", _("Last 30 days")
