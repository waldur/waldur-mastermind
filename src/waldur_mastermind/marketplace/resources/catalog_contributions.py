"""Resource-backed serializer contributions for ``catalog`` serializers.

Registered in ``MarketplaceConfig.ready()`` via ``waldur_core.core.contributions``
so ``catalog`` serializers and views do not import ``resources`` or call through
``catalog.offering_resources`` for read-only resource metadata and counts.
"""

from uuid import UUID

from django.db.models import Count, IntegerField, OuterRef, Q
from django.db.models.functions import Coalesce
from rest_framework import serializers
from rest_framework.reverse import reverse

from waldur_core.core import contributions, filter_contributions
from waldur_mastermind.marketplace.enums import ResourceStates
from waldur_mastermind.marketplace.resources import models as resources_models


def load_offering_scope_resources(offerings, ctx):
    """The marketplace resource sharing each offering's scope, on detail views.

    Matches the prior detail-only subquery annotation: list views leave these
    fields null rather than paying an extra lookup across every offering.
    """
    view = ctx.get("view")
    if not getattr(view, "detail", False):
        return {}
    scoped = [
        offering
        for offering in offerings
        if offering.content_type_id is not None and offering.object_id is not None
    ]
    if not scoped:
        return {}
    scope_q = Q()
    for offering in scoped:
        scope_q |= Q(
            content_type_id=offering.content_type_id,
            object_id=offering.object_id,
        )
    by_scope: dict[tuple[int, int], tuple[UUID, str]] = {}
    for (
        content_type_id,
        object_id,
        uuid,
        name,
    ) in resources_models.Resource.objects.filter(scope_q).values_list(
        "content_type_id", "object_id", "uuid", "name"
    ):
        by_scope.setdefault((content_type_id, object_id), (uuid, name))

    request = ctx.request
    loaded = {}
    for offering in scoped:
        match = by_scope.get((offering.content_type_id, offering.object_id))
        if match is None:
            continue
        uuid, name = match
        url = (
            reverse(
                "marketplace-resource-detail",
                kwargs={"uuid": uuid.hex},
                request=request,
            )
            if request is not None
            else None
        )
        loaded[offering.pk] = (url, uuid.hex, name)
    return loaded


OFFERING_SCOPE_RESOURCE = contributions.Contribution(
    key="resources.offering_scope_resource",
    load=load_offering_scope_resources,
    fields={
        "scope_resource": contributions.Projection(
            serializers.URLField(read_only=True, allow_null=True),
            get=lambda row: row[0],
            default=None,
        ),
        "scope_resource_uuid": contributions.Projection(
            serializers.CharField(read_only=True, allow_null=True),
            get=lambda row: row[1],
            default=None,
        ),
        "scope_resource_name": contributions.Projection(
            serializers.CharField(read_only=True, allow_null=True),
            get=lambda row: row[2],
            default=None,
        ),
    },
)


def load_plan_resource_counts(plans, ctx):
    """Number of resources (in any state) using each plan, in one grouped query."""
    return dict(
        resources_models.Resource.objects.filter(
            plan_id__in=[plan.pk for plan in plans]
        )
        .order_by()
        .values_list("plan_id")
        .annotate(count=Count("id"))
    )


PLAN_RESOURCES_COUNT = contributions.Contribution(
    key="resources.plan_resources_count",
    load=load_plan_resource_counts,
    fields={
        "resources_count": contributions.Projection(
            serializers.IntegerField(read_only=True),
            default=0,
        ),
    },
)


def load_offering_live_resource_counts(offerings, ctx):
    """Number of live (non-terminated) resources using each offering, in one query."""
    return dict(
        resources_models.Resource.objects.exclude(state=ResourceStates.TERMINATED)
        .filter(offering_id__in=[offering.pk for offering in offerings])
        .order_by()
        .values_list("offering_id")
        .annotate(count=Count("id"))
    )


OFFERING_RESOURCES_COUNT = contributions.Contribution(
    key="resources.offering_resources_count",
    load=load_offering_live_resource_counts,
    fields={
        "resources_count": contributions.Projection(
            serializers.IntegerField(read_only=True),
            default=0,
        ),
    },
)

_CONSUMER_STATES = (
    ResourceStates.OK,
    ResourceStates.UPDATING,
    ResourceStates.TERMINATING,
)


def _offering_extra_field_requested(ctx, field_name: str) -> bool:
    """Whether the caller asked for an expensive offering total.

    Computed on detail views, when explicitly listed in ``?field=...``, or when
    ordered by ``?o=...``; skipped on plain list requests so the value stays
    ``None``.
    """
    request = ctx.request
    if request is None:
        return False
    view = ctx.get("view")
    if getattr(view, "detail", False):
        return True
    ordering = request.query_params.get("o", "").split(",")
    return (
        field_name in ordering
        or f"-{field_name}" in ordering
        or field_name in request.query_params.getlist("field")
    )


def load_offering_total_customers(offerings, ctx):
    """Distinct customers with OK/updating/terminating resources per offering."""
    if not _offering_extra_field_requested(ctx, "total_customers"):
        return {}
    if offerings and all(hasattr(o, "total_customers") for o in offerings):
        return {o.pk: o.total_customers for o in offerings}
    counts = dict(
        resources_models.Resource.objects.filter(
            offering_id__in=[o.pk for o in offerings],
            state__in=_CONSUMER_STATES,
        )
        .order_by()
        .values_list("offering_id")
        .annotate(total=Count("project__customer_id", distinct=True))
    )
    return {o.pk: counts.get(o.pk, 0) for o in offerings}


OFFERING_TOTAL_CUSTOMERS = contributions.Contribution(
    key="resources.offering_total_customers",
    load=load_offering_total_customers,
    fields={
        "total_customers": contributions.Projection(
            serializers.IntegerField(read_only=True, allow_null=True),
            default=None,
        ),
    },
)


def _annotate_offering_total_customers(queryset, ctx):
    if ctx.user is None or ctx.user.is_anonymous:
        return None
    subquery = (
        resources_models.Resource.objects.filter(
            offering=OuterRef("pk"),
            state__in=_CONSUMER_STATES,
        )
        .order_by()
        .values("offering")
        .annotate(
            total=Count(
                "project__customer_id",
                distinct=True,
                output_field=IntegerField(),
            )
        )
        .values("total")
    )
    return queryset.annotate(total_customers=Coalesce(subquery, 0))


OFFERING_TOTAL_CUSTOMERS_ORDERING = filter_contributions.FilterContribution(
    key="resources.offering_total_customers",
    orderings={
        "total_customers": filter_contributions.OrderContribution(
            annotate=_annotate_offering_total_customers,
            label="Total customers",
        ),
    },
)
