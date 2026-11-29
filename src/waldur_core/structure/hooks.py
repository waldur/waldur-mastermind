"""Extension registries for higher-layer apps integrating with ``waldur_core.structure``.

Apps such as ``waldur_mastermind.billing``, ``waldur_mastermind.invoices``,
``waldur_mastermind.marketplace``, ``waldur_mastermind.marketplace_metrics``,
``waldur_mastermind.marketplace_remote``, and ``waldur_mastermind.proposal``
register their bulk fetchers, visibility contributors, queryset expressions,
VAT explainers, and domain providers here from ``AppConfig.ready()`` so
``waldur_core.structure`` does not import higher-layer apps directly.
"""

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions


@dataclass(frozen=True)
class ProjectBulkFetcher:
    """Bulk data fetcher contributing one key to ``ProjectListSerializer`` context."""

    field_name: str
    bulk_key: str
    default_factory: Callable[[], Any]
    fetcher: Callable[[Any, list[int]], Any]


@dataclass(frozen=True)
class CustomerBulkFetcher:
    """Bulk data fetcher contributing one or more keys to ``CustomerListSerializer`` context."""

    name: str
    field_names: tuple[str, ...]
    defaults: dict[str, Callable[[], Any]]
    fetcher: Callable[[dict, list[int]], dict[str, Any]]


@dataclass(frozen=True)
class CustomerRoleScopeSource:
    """Additional ``UserRole`` scope model that confers customer visibility."""

    model: type[Any]
    resolve_customer_ids: Callable[[list[int]], Iterable[int]]


@dataclass(frozen=True)
class MarketplaceProvider:
    """Hook surface implemented by ``waldur_mastermind.marketplace`` for structure."""

    # Visibility querysets (structure.managers)
    get_resource_role_project_ids: Callable[[Any], Any]
    get_resource_role_customer_ids: Callable[[Any], Any]
    get_service_provider_manager_customer_ids: Callable[[Any], Any]

    # User data access (structure.data_access)
    get_service_provider_accessors: Callable[[Any, bool], list[dict[str, Any]]]

    # Model / utils lookups (structure.models, structure.utils)
    get_marketplace_uuid_for_scope: Callable[[Any], str | None]
    project_has_active_resources: Callable[[Any], bool]
    has_shared_offering_for_service_settings: Callable[[Any], bool]
    get_components_usage_data_from_resources: Callable[
        [Any, bool, bool], list[dict[str, Any]]
    ]

    # Serializer counts (structure.serializers)
    count_project_non_terminated_resources: Callable[[Any], int]
    count_project_active_resources: Callable[[Any], int]
    get_granted_resource_counts: Callable[
        [Iterable[int], Any], tuple[dict[int, int], dict[int, dict[str, int]]]
    ]

    # Access subnet offering scopes (structure.filters, serializers, views)
    filter_access_subnets_by_offering: Callable[[Any, Any], Any]
    get_access_subnet_offering_exists_subquery: Callable[[str], Any]
    get_access_subnet_offering_representation: Callable[
        [Any], tuple[list[str], list[dict[str, Any]]]
    ]
    resolve_access_subnet_offerings: Callable[[Any, Any, list[Any]], list[Any]]
    sync_access_subnet_offerings: Callable[[Any, list[Any]], None]
    get_access_subnet_resource_impact: Callable[
        [Any, Any, str | None], list[dict[str, Any]]
    ]

    # View actions (structure.views)
    get_customer_usage_stats: Callable[
        [Any, Any, Any, bool, bool], list[dict[str, Any]]
    ]
    get_project_usage_stats: Callable[
        [Any, Any, Any, bool, bool, bool], list[dict[str, Any]]
    ]
    get_customer_providers: Callable[[Any, Any, Any], tuple[Any, Any]]
    validate_project_slug_change: Callable[[Any], None]
    get_affiliated_org_resource_stats: Callable[[Any, Any, Any], tuple[int, Any]]
    get_projects_resource_summary: Callable[[Any], tuple[int, Any]]


_project_bulk_fetchers: dict[str, ProjectBulkFetcher] = {}
_customer_bulk_fetchers: dict[str, CustomerBulkFetcher] = {}
_customer_role_scope_sources: dict[str, CustomerRoleScopeSource] = {}
_visible_customer_ids_providers: dict[str, Callable[[Any], Iterable[Any]]] = {}
_customer_permission_query_builders: dict[str, Callable[[Any], Q]] = {}
_marketplace_provider: MarketplaceProvider | None = None
_customer_vat_explainer: Callable[[Any, dict], tuple[Any, str | None] | None] | None = (
    None
)
_project_estimated_cost_subquery: Callable[[], Any] | None = None
_remote_project_sync_handler: Callable[[list[str]], Any] | None = None
_remote_project_clean_handler: Callable[[], Any] | None = None


def register_project_bulk_fetcher(
    field_name: str,
    bulk_key: str,
    default_factory: Callable[[], Any],
    fetcher: Callable[[Any, list[int]], Any],
) -> None:
    """Register a bulk data loader for ``ProjectListSerializer``."""
    _project_bulk_fetchers[bulk_key] = ProjectBulkFetcher(
        field_name=field_name,
        bulk_key=bulk_key,
        default_factory=default_factory,
        fetcher=fetcher,
    )


def get_project_bulk_fetchers() -> tuple[ProjectBulkFetcher, ...]:
    return tuple(_project_bulk_fetchers.values())


def register_customer_bulk_fetcher(
    name: str,
    field_names: tuple[str, ...],
    defaults: dict[str, Callable[[], Any]],
    fetcher: Callable[[dict, list[int]], dict[str, Any]],
) -> None:
    """Register a bulk data loader for ``CustomerListSerializer``."""
    _customer_bulk_fetchers[name] = CustomerBulkFetcher(
        name=name,
        field_names=field_names,
        defaults=defaults,
        fetcher=fetcher,
    )


def get_customer_bulk_fetchers() -> tuple[CustomerBulkFetcher, ...]:
    return tuple(_customer_bulk_fetchers.values())


def register_customer_vat_explainer(
    explainer: Callable[[Any, dict], tuple[Any, str | None] | None],
) -> None:
    """Register ``explainer(customer, serializer_context) -> (percent, rule_label) | None``."""
    global _customer_vat_explainer
    _customer_vat_explainer = explainer


def explain_customer_vat(customer: Any, context: dict) -> tuple[Any, str | None] | None:
    if _customer_vat_explainer is None:
        return None
    return _customer_vat_explainer(customer, context)


def register_project_estimated_cost_subquery(provider: Callable[[], Any]) -> None:
    """Register a callable returning a Django Subquery for a project's estimated cost."""
    global _project_estimated_cost_subquery
    _project_estimated_cost_subquery = provider


def get_project_estimated_cost_subquery() -> Any:
    if _project_estimated_cost_subquery is None:
        return None
    return _project_estimated_cost_subquery()


def register_remote_project_sync_handler(handler: Callable[[list[str]], Any]) -> None:
    """Register a handler scheduling remote synchronization for serialized projects."""
    global _remote_project_sync_handler
    _remote_project_sync_handler = handler


def schedule_remote_project_sync(serialized_projects: list[str]) -> bool:
    if _remote_project_sync_handler is None:
        return False
    _remote_project_sync_handler(serialized_projects)
    return True


def register_remote_project_clean_handler(handler: Callable[[], Any]) -> None:
    """Register a handler scheduling cleanup of stale remote projects."""
    global _remote_project_clean_handler
    _remote_project_clean_handler = handler


def schedule_remote_projects_cleanup() -> bool:
    if _remote_project_clean_handler is None:
        return False
    _remote_project_clean_handler()
    return True


def register_customer_role_scope_source(
    name: str,
    source: CustomerRoleScopeSource,
) -> None:
    """Register an additional ``UserRole`` scope model that grants customer visibility."""
    _customer_role_scope_sources[name] = source


def get_customer_role_scope_sources() -> tuple[CustomerRoleScopeSource, ...]:
    return tuple(_customer_role_scope_sources.values())


def register_visible_customer_ids_provider(
    name: str,
    provider: Callable[[Any], Iterable[Any]],
) -> None:
    """Register ``provider(user) -> iterable[QuerySet]`` of visible customer ID querysets."""
    _visible_customer_ids_providers[name] = provider


def iter_visible_customer_ids_querysets(user: Any) -> list[Any]:
    querysets: list[Any] = []
    for provider in _visible_customer_ids_providers.values():
        querysets.extend(provider(user))
    return querysets


def register_customer_permission_query_builder(
    name: str,
    builder: Callable[[Any], Q],
) -> None:
    """Register ``builder(user) -> Q`` contributing extra customer visibility filters."""
    _customer_permission_query_builders[name] = builder


def build_customer_permission_query(user: Any) -> Q:
    """Combine all registered customer permission ``Q`` objects; fail-closed if none."""
    combined: Q | None = None
    for builder in _customer_permission_query_builders.values():
        q_obj = builder(user)
        combined = q_obj if combined is None else (combined | q_obj)
    return combined if combined is not None else Q(pk__in=[])


def register_marketplace_provider(provider: MarketplaceProvider) -> None:
    """Register the marketplace capability provider for ``waldur_core.structure``."""
    global _marketplace_provider
    _marketplace_provider = provider


def get_marketplace_provider() -> MarketplaceProvider | None:
    return _marketplace_provider


def get_resource_role_project_ids(user: Any) -> Any:
    if _marketplace_provider is None:
        return None
    return _marketplace_provider.get_resource_role_project_ids(user)


def get_resource_role_customer_ids(user: Any) -> Any:
    if _marketplace_provider is None:
        return None
    return _marketplace_provider.get_resource_role_customer_ids(user)


def get_service_provider_manager_customer_ids(user: Any) -> Any:
    if _marketplace_provider is None:
        return None
    return _marketplace_provider.get_service_provider_manager_customer_ids(user)


def get_service_provider_accessors(
    target_user: Any, include_team: bool = False
) -> list[dict[str, Any]]:
    if _marketplace_provider is None:
        return []
    return _marketplace_provider.get_service_provider_accessors(
        target_user, include_team
    )


def get_marketplace_uuid_for_scope(scope: Any) -> str | None:
    if _marketplace_provider is None:
        return None
    return _marketplace_provider.get_marketplace_uuid_for_scope(scope)


def project_has_active_resources(project: Any) -> bool:
    if _marketplace_provider is None:
        return False
    return _marketplace_provider.project_has_active_resources(project)


def has_shared_offering_for_service_settings(service_settings: Any) -> bool:
    if _marketplace_provider is None:
        return False
    return _marketplace_provider.has_shared_offering_for_service_settings(
        service_settings
    )


def get_components_usage_data_from_resources(
    resources: Any,
    for_current_month: bool = False,
    include_terminated: bool = False,
) -> list[dict[str, Any]]:
    if _marketplace_provider is None:
        return []
    return _marketplace_provider.get_components_usage_data_from_resources(
        resources, for_current_month, include_terminated
    )


def count_project_non_terminated_resources(project: Any) -> int:
    if _marketplace_provider is None:
        return 0
    return _marketplace_provider.count_project_non_terminated_resources(project)


def count_project_active_resources(project: Any) -> int:
    if _marketplace_provider is None:
        return 0
    return _marketplace_provider.count_project_active_resources(project)


def get_granted_resource_counts(
    project_ids: Iterable[int], granted_q: Any
) -> tuple[dict[int, int], dict[int, dict[str, int]]]:
    if _marketplace_provider is None:
        project_id_list = list(project_ids)
        return (
            dict.fromkeys(project_id_list, 0),
            {project_id: {} for project_id in project_id_list},
        )
    return _marketplace_provider.get_granted_resource_counts(project_ids, granted_q)


def filter_access_subnets_by_offering(queryset: Any, offering_uuid: Any) -> Any:
    if _marketplace_provider is None:
        return queryset.none()
    return _marketplace_provider.filter_access_subnets_by_offering(
        queryset, offering_uuid
    )


def get_access_subnet_offering_exists_subquery(offering_uuid: str) -> Any:
    if _marketplace_provider is None:
        return None
    return _marketplace_provider.get_access_subnet_offering_exists_subquery(
        offering_uuid
    )


def get_access_subnet_offering_representation(
    access_subnet: Any,
) -> tuple[list[str], list[dict[str, Any]]]:
    if _marketplace_provider is None:
        return [], []
    return _marketplace_provider.get_access_subnet_offering_representation(
        access_subnet
    )


def resolve_access_subnet_offerings(
    access_subnet: Any, customer: Any, uuids: list[Any]
) -> list[Any]:
    if _marketplace_provider is None:
        if uuids:
            raise exceptions.ValidationError(
                {"offerings": _("Offering scoping is not available.")}
            )
        return []
    return _marketplace_provider.resolve_access_subnet_offerings(
        access_subnet, customer, uuids
    )


def sync_access_subnet_offerings(access_subnet: Any, offerings: list[Any]) -> None:
    if _marketplace_provider is None:
        return
    _marketplace_provider.sync_access_subnet_offerings(access_subnet, offerings)


def get_access_subnet_resource_impact(
    customer: Any, request: Any, subnet_uuid: str | None
) -> list[dict[str, Any]]:
    if _marketplace_provider is None:
        return []
    return _marketplace_provider.get_access_subnet_resource_impact(
        customer, request, subnet_uuid
    )


def get_customer_usage_stats(
    customer: Any,
    request: Any,
    view: Any,
    for_current_month: bool,
    include_terminated: bool,
) -> list[dict[str, Any]]:
    if _marketplace_provider is None:
        return []
    return _marketplace_provider.get_customer_usage_stats(
        customer, request, view, for_current_month, include_terminated
    )


def get_project_usage_stats(
    project: Any,
    request: Any,
    view: Any,
    read_only: bool,
    for_current_month: bool,
    include_terminated: bool,
) -> list[dict[str, Any]]:
    if _marketplace_provider is None:
        return []
    return _marketplace_provider.get_project_usage_stats(
        project, request, view, read_only, for_current_month, include_terminated
    )


def get_customer_providers(customer: Any, request: Any, view: Any) -> tuple[Any, Any]:
    if _marketplace_provider is None:
        return None, None
    return _marketplace_provider.get_customer_providers(customer, request, view)


def validate_project_slug_change(project: Any) -> None:
    if _marketplace_provider is None:
        return
    _marketplace_provider.validate_project_slug_change(project)


def get_affiliated_org_resource_stats(
    projects: Any, request: Any, view: Any
) -> tuple[int, Any]:
    if _marketplace_provider is None:
        return 0, 0
    return _marketplace_provider.get_affiliated_org_resource_stats(
        projects, request, view
    )


def get_projects_resource_summary(projects: Any) -> tuple[int, Any]:
    if _marketplace_provider is None:
        return 0, 0
    return _marketplace_provider.get_projects_resource_summary(projects)
