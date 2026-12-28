from django.db import connection
from rest_framework import serializers

from waldur_core.core import contributions
from waldur_core.structure import serializers as structure_serializers
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace_metrics.settings_groups import MetricsSettings

from . import enums, models


def projects_with_metrics(project_ids):
    """Projects with a running resource whose offering reports a metric."""
    return set(
        resources_models.Resource.objects.filter(project_id__in=project_ids)
        .exclude(state=ResourceStates.TERMINATED)
        .filter(
            offering__metrics__state__in=(
                enums.OfferingMetricStates.ACTIVE,
                enums.OfferingMetricStates.PAUSED,
            )
        )
        .values_list("project_id", flat=True)
        .distinct()
    )


def load_projects_with_metrics(projects, ctx):
    """Metrics aggregate over the whole project, so they stay closed to a
    reader of only the resources granted with it."""
    project_ids = [project.pk for project in projects]
    granted = structure_serializers.project_read_only_only_ids(ctx, project_ids)
    return dict.fromkeys(
        projects_with_metrics([pid for pid in project_ids if pid not in granted]),
        True,
    )


# The project Metrics tab is shown only where this is true.
PROJECT_HAS_METRICS = contributions.Contribution(
    key="marketplace_metrics.has_metrics",
    load=load_projects_with_metrics,
    fields={
        "has_metrics": contributions.Projection(
            serializers.BooleanField(read_only=True), default=False
        )
    },
)


def create_default_retention_policy(sender, **kwargs):
    """The policy definitions without one fall back to.

    Created after every migrate rather than by a data migration, so a
    database built straight from the models gets it too. Skipped when the
    table is absent, as after migrating this app back to zero.
    """
    table = models.RetentionPolicy._meta.db_table
    if table not in connection.introspection.table_names():
        return
    name = MetricsSettings.load().default_retention_policy or "standard"
    if not models.RetentionPolicy.objects.filter(name=name).exists():
        models.RetentionPolicy.objects.create(name=name)
