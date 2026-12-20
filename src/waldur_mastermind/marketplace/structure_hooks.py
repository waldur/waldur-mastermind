"""Hooks registered by ``waldur_mastermind.marketplace`` into ``waldur_core.structure``.

Keeping these registrations in ``marketplace`` allows ``waldur_core.structure``
to remain decoupled from ``waldur_mastermind.marketplace``.
"""

from django.db.models import Count, Exists, OuterRef, Sum
from django.utils.translation import gettext_lazy as _
from drf_spectacular.utils import extend_schema
from rest_framework import exceptions
from rest_framework import serializers as rf_serializers

from waldur_core.core import contributions
from waldur_core.core import utils as core_utils
from waldur_core.structure import data_access as structure_data_access
from waldur_core.structure import hooks as structure_hooks
from waldur_core.structure import managers as structure_managers
from waldur_core.structure import serializers as structure_serializers
from waldur_core.structure import views as structure_views
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.resources import filters as resources_filters
from waldur_mastermind.marketplace.usage import utils as usage_utils

from . import enums, managers, models


def _resolve_resource_customer_ids(resource_ids: list[int]):
    return models.Resource.objects.filter(id__in=resource_ids).values_list(
        "project__customer_id", flat=True
    )


def _resolve_resource_project_customer_ids(resource_project_ids: list[int]):
    return models.ResourceProject.objects.filter(
        id__in=resource_project_ids
    ).values_list("resource__project__customer_id", flat=True)


def _get_resource_role_project_ids(user):
    return managers.get_user_resource_descended_project_ids(user)


def _get_resource_role_customer_ids(user):
    return managers.get_user_resource_descended_customer_ids(user)


def _get_service_provider_manager_customer_ids(user):
    return managers.get_user_managed_service_provider_customer_ids(user)


def _get_service_provider_accessors(target_user, include_team: bool = False):
    consents = models.UserOfferingConsent.objects.filter(
        user=target_user,
        revocation_date__isnull=True,
    ).select_related("offering", "offering__customer")

    result = []
    for consent in consents:
        offering = consent.offering
        exposed_fields = (
            models.OfferingUserAttributeConfig.get_exposed_fields_for_offering(offering)
        )
        provider_data = {
            "offering_uuid": str(offering.uuid),
            "offering_name": offering.name,
            "provider_name": offering.customer.name if offering.customer else None,
            "provider_uuid": str(offering.customer.uuid) if offering.customer else None,
            "exposed_fields": exposed_fields,
            "consent_date": consent.agreement_date.isoformat()
            if consent.agreement_date
            else None,
            "consent_version": consent.version,
        }
        if include_team and offering.customer:
            provider_data["provider_team"] = structure_data_access.get_provider_team(
                offering.customer
            )
        result.append(provider_data)
    return result


def _get_marketplace_uuid_for_scope(scope) -> str | None:
    try:
        return models.Resource.objects.get(scope=scope).uuid.hex
    except (models.Resource.DoesNotExist, models.Resource.MultipleObjectsReturned):
        return None


def _project_has_active_resources(project) -> bool:
    return (
        models.Resource.objects.filter(project=project)
        .exclude(state=enums.ResourceStates.TERMINATED)
        .exists()
    )


def _has_shared_offering_for_service_settings(service_settings) -> bool:
    return models.Offering.objects.filter(scope=service_settings, shared=True).exists()


def _get_components_usage_data_from_resources(
    resources,
    for_current_month: bool = False,
    include_terminated: bool = False,
):
    resources = usage_utils.filter_resources_for_usage_stats(
        resources, include_terminated, for_current_month
    )
    return usage_utils.get_components_usage_data(resources, for_current_month)


def _count_project_non_terminated_resources(project) -> int:
    return (
        models.Resource.objects.filter(project=project)
        .exclude(state=enums.ResourceStates.TERMINATED)
        .count()
    )


def _active_resource_counts(project_ids) -> dict[int, int]:
    return dict(
        models.Resource.objects.filter(
            project_id__in=project_ids,
            state__in=(enums.ResourceStates.OK, enums.ResourceStates.UPDATING),
        )
        .values("project_id")
        .annotate(count=Count("*"))
        .values_list("project_id", "count")
    )


def _category_resource_counts(project_ids) -> dict[int, dict[str, int]]:
    category_counts: dict[int, dict[str, int]] = {}
    for item in (
        models.Resource.objects.order_by()
        .exclude(state=enums.ResourceStates.TERMINATED)
        .filter(project_id__in=project_ids)
        .values("project_id", "offering__category__uuid")
        .annotate(count=Count("*"))
    ):
        category_counts.setdefault(item["project_id"], {})[
            str(item["offering__category__uuid"])
        ] = item["count"]
    return category_counts


def _granted_resource_counts(user, project_ids):
    """The counts over only the resources ``user`` is granted read-only access
    to: for projects they read solely through such a grant, the grant opens the
    project record, not everything in it."""
    resources_count = dict.fromkeys(project_ids, 0)
    category_counts = {project_id: {} for project_id in project_ids}
    granted_q = structure_managers.get_read_only_resource_q(user)
    if not granted_q:
        return resources_count, category_counts
    resources = (
        models.Resource.objects.order_by()
        .filter(project_id__in=project_ids)
        .filter(granted_q)
    )
    for item in (
        resources.filter(
            state__in=(enums.ResourceStates.OK, enums.ResourceStates.UPDATING)
        )
        .values("project_id")
        .annotate(count=Count("*"))
    ):
        resources_count[item["project_id"]] = item["count"]
    for item in (
        resources.exclude(state=enums.ResourceStates.TERMINATED)
        .values("project_id", "offering__category__uuid")
        .annotate(count=Count("*"))
    ):
        category_counts[item["project_id"]][str(item["offering__category__uuid"])] = (
            item["count"]
        )
    return resources_count, category_counts


def _counts_loader(count, granted_index):
    """A loader of one of the two counts: over all of a project's resources,
    or over the granted ones for a project read solely through a grant."""

    def load(projects, ctx):
        project_ids = [project.pk for project in projects]
        granted = structure_serializers.project_read_only_only_ids(ctx, project_ids)
        counts = count([pid for pid in project_ids if pid not in granted])
        if granted:
            counts.update(_granted_resource_counts(ctx.user, granted)[granted_index])
        return counts

    return load


# How many resources a project has, shown on the project.
PROJECT_RESOURCES_COUNT = contributions.Contribution(
    key="marketplace.resources_count",
    load=_counts_loader(_active_resource_counts, 0),
    fields={
        "resources_count": contributions.Projection(
            rf_serializers.IntegerField(
                read_only=True,
                help_text="Number of active resources in this project",
            ),
            default=0,
        )
    },
)

PROJECT_RESOURCE_COUNT_BY_CATEGORY = contributions.Contribution(
    key="marketplace.resource_count_by_category",
    load=_counts_loader(_category_resource_counts, 1),
    fields={
        "marketplace_resource_count": contributions.Projection(
            contributions.ValueField(
                schema=rf_serializers.DictField(child=rf_serializers.IntegerField())
            ),
            default={},
        )
    },
)


def _filter_access_subnets_by_offering(queryset, offering_uuid):
    return queryset.filter(
        id__in=models.AccessSubnetOfferingScope.objects.filter(
            offering__uuid=offering_uuid
        ).values("access_subnet_id")
    )


def _get_access_subnet_offering_exists_subquery(offering_uuid: str) -> Exists:
    return Exists(
        models.AccessSubnetOfferingScope.objects.filter(
            access_subnet=OuterRef("pk"),
            offering__uuid=offering_uuid,
        )
    )


def _get_access_subnet_offering_representation(access_subnet):
    scopes = models.AccessSubnetOfferingScope.objects.filter(
        access_subnet=access_subnet
    ).select_related("offering")
    offering_uuids = [scope.offering.uuid.hex for scope in scopes]
    scoped_offerings = [
        {
            "uuid": scope.offering.uuid.hex,
            "name": scope.offering.name,
            "has_live_resources": models.Resource.objects.filter(
                project__customer_id=access_subnet.customer_id,
                offering_id=scope.offering_id,
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .exists(),
        }
        for scope in scopes
    ]
    return offering_uuids, scoped_offerings


def _resolve_access_subnet_offerings(access_subnet, customer, uuids):
    if not uuids:
        return []
    offerings = list(models.Offering.objects.filter(uuid__in=uuids).distinct())
    found = {offering.uuid.hex for offering in offerings}
    missing = {str(value).replace("-", "") for value in uuids} - found
    if missing:
        raise exceptions.ValidationError(
            {"offerings": _("Offerings not found: %s") % ", ".join(sorted(missing))}
        )
    already_scoped = (
        set()
        if access_subnet is None
        else set(
            models.AccessSubnetOfferingScope.objects.filter(
                access_subnet=access_subnet
            ).values_list("offering_id", flat=True)
        )
    )
    for offering in offerings:
        if offering.id in already_scoped:
            continue
        if not LifecyclePluginOptions.of(offering).enable_resource_access_subnets:
            raise exceptions.ValidationError(
                {
                    "offerings": _("Access subnets are not enabled for offering %s.")
                    % offering.name
                }
            )
        if (
            not models.Resource.objects.filter(
                project__customer=customer, offering=offering
            )
            .exclude(state=models.Resource.States.TERMINATED)
            .exists()
        ):
            raise exceptions.ValidationError(
                {
                    "offerings": _("This organization has no resources of offering %s.")
                    % offering.name
                }
            )
    return offerings


def _sync_access_subnet_offerings(access_subnet, offerings) -> None:
    scope_model = models.AccessSubnetOfferingScope
    wanted = {offering.id for offering in offerings}
    existing = scope_model.objects.filter(access_subnet=access_subnet)
    # Delete individually rather than with a bulk queryset delete so the
    # post_delete audit handler fires for each removed scope.
    for scope in existing.exclude(offering_id__in=wanted):
        scope.delete()
    present = set(existing.values_list("offering_id", flat=True))
    for offering in offerings:
        if offering.id not in present:
            scope_model.objects.create(access_subnet=access_subnet, offering=offering)


def _get_access_subnet_resource_impact(customer, request, subnet_uuid):
    # Only offerings that opted into access subnets. A resource whose
    # offering does not support them has no allow-list to report and none
    # that could be built, so listing it says nothing the reader can act on
    # — it just buries the resources whose exposure is actually in question.
    resources = models.Resource.objects.filter(
        project__customer=customer,
        offering__plugin_options__has_key="enable_resource_access_subnets",
        offering__plugin_options__enable_resource_access_subnets=True,
    ).exclude(state=models.Resource.States.TERMINATED)
    # The network rules of the consumer resource list. The portal networks
    # already admitted the caller above; an offering that conceals
    # subnet-restricted resources still hides them from callers outside
    # the resource's own networks, which the portal networks do not cover.
    resources = (
        resources_filters.filter_resources_by_network(resources, request)
        .select_related("offering", "project")
        .order_by("offering__name", "name")
    )

    # Gather per offering once rather than per resource: every resource of an
    # offering shares the same address list by construction.
    scopes = models.AccessSubnetOfferingScope.objects.filter(
        access_subnet__customer=customer,
        access_subnet__inet__isnull=False,
    ).select_related("access_subnet")
    if subnet_uuid:
        scopes = scopes.filter(access_subnet__uuid=subnet_uuid)
    org_addresses: dict[int, list] = {}
    for scope in scopes:
        org_addresses.setdefault(scope.offering_id, []).append(scope.access_subnet)

    defaults: dict[int, list] = {}
    for default in models.OfferingAccessSubnet.objects.filter(
        offering__in=resources.values("offering_id"),
        inet__isnull=False,
    ):
        defaults.setdefault(default.offering_id, []).append(default)

    rows = []
    for resource in resources:
        offering = resource.offering
        lifecycle_options = LifecyclePluginOptions.of(offering)
        own = org_addresses.get(offering.id, [])
        provider = defaults.get(offering.id, [])

        # Narrowing to one address should not imply the other offerings'
        # resources are unreachable — they are simply not being asked about.
        if subnet_uuid and not own:
            continue

        addresses = [
            {
                "inet": str(subnet.inet),
                "description": subnet.description,
                "source": "organization",
                "is_staff_managed": subnet.is_staff_managed,
            }
            for subnet in own
        ] + [
            {
                "inet": str(default.inet),
                "description": default.description,
                "source": "provider_default",
                "is_staff_managed": False,
            }
            for default in provider
        ]
        packed = [
            str(network)
            for network in core_utils.merge_access_subnets(
                [subnet.inet for subnet in own] + [d.inet for d in provider]
            )
        ]
        rows.append(
            {
                "resource_uuid": resource.uuid.hex,
                "resource_name": resource.name,
                "project_name": resource.project.name,
                "offering_uuid": offering.uuid.hex,
                "offering_name": offering.name,
                "concealment_enabled": lifecycle_options.conceal_subnet_restricted_resources,
                "unrestricted": not addresses,
                "addresses": addresses,
                "packed": packed,
            }
        )
    return rows


def _get_customer_usage_stats(
    customer, request, view, for_current_month: bool, include_terminated: bool
):
    resources = models.Resource.objects.filter(project__customer=customer)
    resources = resources_filters.filter_resources_for_consumer(
        resources, request, view
    )
    return _get_components_usage_data_from_resources(
        resources,
        for_current_month=for_current_month,
        include_terminated=include_terminated,
    )


def _get_project_usage_stats(
    project,
    request,
    view,
    read_only: bool,
    for_current_month: bool,
    include_terminated: bool,
):
    resources = models.Resource.objects.filter(project=project)
    resources = resources_filters.filter_resources_for_consumer(
        resources, request, view, read_only=read_only
    )
    return _get_components_usage_data_from_resources(
        resources,
        for_current_month=for_current_month,
        include_terminated=include_terminated,
    )


def _get_customer_providers(customer, request, view):
    resources = models.Resource.objects.filter(project__customer=customer).exclude(
        state=enums.ResourceStates.TERMINATED
    )
    resources = resources_filters.filter_resources_for_consumer(
        resources, request, view
    )
    provider_customer_ids = resources.values_list(
        "offering__customer_id", flat=True
    ).distinct()
    providers = models.ServiceProvider.objects.filter(
        customer_id__in=provider_customer_ids
    ).order_by("customer__name")
    return providers, catalog_serializers.ServiceProviderSerializer


def _validate_project_slug_change(project) -> None:
    live_resources = models.Resource.objects.filter(project=project).exclude(
        state=models.Resource.States.TERMINATED
    )
    # Lock the resources and their creation orders, so an agent
    # cannot set a backend_id or an order start executing between
    # this check and the save.
    list(live_resources.select_for_update().values_list("pk", flat=True))
    list(
        models.Order.objects.select_for_update()
        .filter(resource__in=live_resources, type=enums.OrderTypes.CREATE)
        .values_list("pk", flat=True)
    )
    if live_resources.filter(models.slug_locked_q()).exists():
        raise rf_serializers.ValidationError(
            {
                "slug": _(
                    "The slug cannot be changed: a resource of this "
                    "project is being or has been provisioned with a "
                    "backend account named after it."
                )
            }
        )


def _get_affiliated_org_resource_stats(projects, request, view):
    resources = resources_filters.filter_resources_for_consumer(
        models.Resource.objects.filter(project__in=projects).exclude(
            state=enums.ResourceStates.TERMINATED
        ),
        request,
        view,
    )
    stats = resources.aggregate(count=Count("id"), total=Sum("cost"))
    return stats["count"], stats["total"] or 0


def _get_projects_resource_summary(projects):
    resources = models.Resource.objects.filter(project__in=projects).exclude(
        state=enums.ResourceStates.TERMINATED
    )
    stats = resources.aggregate(count=Count("id"), total=Sum("cost"))
    return stats["count"], stats["total"] or 0


MARKETPLACE_STRUCTURE_PROVIDER = structure_hooks.MarketplaceProvider(
    get_resource_role_project_ids=_get_resource_role_project_ids,
    get_resource_role_customer_ids=_get_resource_role_customer_ids,
    get_service_provider_manager_customer_ids=_get_service_provider_manager_customer_ids,
    get_service_provider_accessors=_get_service_provider_accessors,
    get_marketplace_uuid_for_scope=_get_marketplace_uuid_for_scope,
    project_has_active_resources=_project_has_active_resources,
    has_shared_offering_for_service_settings=_has_shared_offering_for_service_settings,
    get_components_usage_data_from_resources=_get_components_usage_data_from_resources,
    count_project_non_terminated_resources=_count_project_non_terminated_resources,
    filter_access_subnets_by_offering=_filter_access_subnets_by_offering,
    get_access_subnet_offering_exists_subquery=_get_access_subnet_offering_exists_subquery,
    get_access_subnet_offering_representation=_get_access_subnet_offering_representation,
    resolve_access_subnet_offerings=_resolve_access_subnet_offerings,
    sync_access_subnet_offerings=_sync_access_subnet_offerings,
    get_access_subnet_resource_impact=_get_access_subnet_resource_impact,
    get_customer_usage_stats=_get_customer_usage_stats,
    get_project_usage_stats=_get_project_usage_stats,
    get_customer_providers=_get_customer_providers,
    validate_project_slug_change=_validate_project_slug_change,
    get_affiliated_org_resource_stats=_get_affiliated_org_resource_stats,
    get_projects_resource_summary=_get_projects_resource_summary,
)


def register_structure_hooks() -> None:
    """Register marketplace providers, scope sources, project fields, and schema hints."""
    structure_hooks.register_customer_role_scope_source(
        "marketplace.resource",
        structure_hooks.CustomerRoleScopeSource(
            model=models.Resource,
            resolve_customer_ids=_resolve_resource_customer_ids,
        ),
    )
    structure_hooks.register_customer_role_scope_source(
        "marketplace.resource_project",
        structure_hooks.CustomerRoleScopeSource(
            model=models.ResourceProject,
            resolve_customer_ids=_resolve_resource_project_customer_ids,
        ),
    )
    contributions.register(
        structure_serializers.ProjectSerializer,
        PROJECT_RESOURCES_COUNT,
        PROJECT_RESOURCE_COUNT_BY_CATEGORY,
    )
    structure_hooks.register_marketplace_provider(MARKETPLACE_STRUCTURE_PROVIDER)
    # Attach the concrete ServiceProviderSerializer response schema to
    # CustomerViewSet.providers without duplicating summary/description or
    # stacking decorators across repeated ready() / registration calls.
    providers_action = structure_views.CustomerViewSet.providers
    if not getattr(providers_action, "_marketplace_providers_schema_applied", False):
        extend_schema(
            responses=catalog_serializers.ServiceProviderSerializer(many=True),
        )(providers_action)
        providers_action._marketplace_providers_schema_applied = True
