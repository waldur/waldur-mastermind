"""The resources side of what catalog asks about the resources of offerings.

catalog declares the questions in
``waldur_mastermind.marketplace.catalog.offering_resources``; this is the
answer, registered in ``MarketplaceConfig.ready()``.
"""

import logging

from django.db.models import Count, Exists, IntegerField, OuterRef, Q, Subquery

from waldur_core.structure.managers import get_connected_projects
from waldur_mastermind.marketplace.catalog.offering_resources import ProjectVpc
from waldur_mastermind.marketplace.enums import (
    OPENSTACK_TENANT_OFFERING,
    OrderStates,
    ResourceStates,
)
from waldur_mastermind.marketplace.resources import models as resources_models

Resource = resources_models.Resource

logger = logging.getLogger(__name__)


def _live():
    return Resource.objects.exclude(state=ResourceStates.TERMINATED)


class ResourcesOfferingResources:
    def offering_ids_used_by(self, *, customer_uuid=None, project_uuid=None):
        resources = _live()
        if customer_uuid is not None:
            resources = resources.filter(project__customer__uuid=customer_uuid)
        if project_uuid is not None:
            resources = resources.filter(project__uuid=project_uuid)
        return resources.values("offering_id")

    def offering_ids_visible_to(self, user):
        return Resource.objects.all().filter_for_user(user).values("offering_id")

    def offering_ids_used_in_projects_of(self, user):
        return (
            _live()
            .filter(project_id__in=get_connected_projects(user))
            .values("offering_id")
        )

    def consumer_customer_ids(self, provider_customer_uuid):
        return Resource.objects.filter(
            offering__customer__uuid=provider_customer_uuid
        ).values_list("project__customer_id", flat=True)

    def live_consumer_customer_ids(self, offering_uuids=None):
        resources = _live()
        if offering_uuids is not None:
            resources = resources.filter(offering__uuid__in=offering_uuids)
        return resources.values_list("project__customer_id", flat=True).distinct()

    def live_consumer_project_ids(self, offering_ids):
        return (
            _live()
            .filter(offering_id__in=offering_ids)
            .values_list("project_id", flat=True)
        )

    def live_use_exists(self, customer_id, offering_id):
        return Exists(
            _live().filter(project__customer_id=customer_id, offering_id=offering_id)
        )

    def consumer_count(self, offering_id):
        resources = (
            Resource.objects.filter(
                offering=offering_id,
                state__in=(
                    ResourceStates.OK,
                    ResourceStates.UPDATING,
                    ResourceStates.TERMINATING,
                ),
            )
            .order_by()
            .values("offering")
        )
        return resources.annotate(
            total=Count(
                "project__customer_id",
                distinct=True,
                output_field=IntegerField(),
            )
        ).values("total")

    def live_resource_count(self, offering) -> int:
        return _live().filter(offering=offering).count()

    def offering_has_resources(self, offering) -> bool:
        return Resource.objects.filter(offering=offering).exists()

    def plan_has_resources(self, plan) -> bool:
        return Resource.objects.filter(plan=plan).exists()

    def plan_resource_count(self, plan) -> int:
        return Resource.objects.filter(plan=plan).count()

    def plan_live_resource_count(self, plan) -> int:
        return _live().filter(plan=plan).count()

    def release_in_use(self, offering, version: str) -> bool:
        return (
            _live()
            .filter(offering=offering)
            .filter(
                Q(options__release_version=version)
                | Q(
                    Q(order__attributes__release_version=version)
                    | Q(order__attributes__new_options__release_version=version),
                    order__state__in=(
                        *OrderStates.PENDING_STATES,
                        OrderStates.EXECUTING,
                    ),
                )
            )
            .exists()
        )

    def plan_resource_count_subquery(self):
        return (
            Resource.objects.filter(plan=OuterRef("pk"))
            .order_by()
            .values("plan")
            .annotate(total=Count("*"))
            .values("total")
        )

    def annotate_scope_resource(self, queryset):
        scope_resources = Resource.objects.filter(
            content_type=OuterRef("content_type"), object_id=OuterRef("object_id")
        )
        return queryset.annotate(
            scope_resource_uuid=Subquery(scope_resources.values("uuid")[:1]),
            scope_resource_name=Subquery(scope_resources.values("name")[:1]),
        )

    def terminated_scope_exists(self, content_type_id, object_id):
        return Exists(
            Resource.objects.filter(
                content_type_id=content_type_id,
                object_id=object_id,
                state=ResourceStates.TERMINATED,
            )
        )

    def project_vpc(self, uuid, project) -> ProjectVpc | None:
        vpc = (
            Resource.objects.filter(
                uuid=uuid,
                project=project,
                offering__type=OPENSTACK_TENANT_OFFERING,
                state=ResourceStates.OK,
            )
            .select_related("offering", "project")
            .first()
        )
        if vpc is None:
            return None
        return ProjectVpc(
            pk=vpc.pk,
            uuid=vpc.uuid,
            name=vpc.name,
            backend_id=vpc.backend_id,
            scope=vpc.scope,
            content_type_id=vpc.content_type_id,
            object_id=vpc.object_id,
            offering=vpc.offering,
        )


def rename_component_type(offering, old_type: str, new_type: str) -> None:
    """Carry a component type rename into the limits and spending limits of the
    offering's resources. Registered with ``dependents.register_component_renamer``,
    so it runs in the transaction that renames the component."""
    for resource in Resource.objects.filter(offering=offering):
        if old_type in resource.limits:
            old_value = resource.limits[old_type]
            resource.limits[new_type] = resource.limits.pop(old_type)
            resource.save(update_fields=["limits"])
            logger.info(
                f"Updated Resource {resource.uuid}: {old_type}={old_value} -> {new_type}={old_value}"
            )
        # Spending limits are keyed by type too; left behind, they would
        # silently stop being enforced.
        if old_type in (resource.spending_limits or {}):
            resource.spending_limits[new_type] = resource.spending_limits.pop(old_type)
            resource.save(update_fields=["spending_limits"])
            logger.info(
                f"Updated Resource {resource.uuid}: spending limits of "
                f"{old_type} moved to {new_type}"
            )
