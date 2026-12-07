"""Extension points ``waldur_mastermind.marketplace`` calls into higher layers.

Higher-layer supporting and integration apps (``invoices``, ``policy``,
``proposal``, ``promotions``, ``support``, ``analytics``, the OpenStack and
site-agent integrations, ``waldur_freeipa`` and ``waldur_pid``) fill these
slots from ``AppConfig.ready()`` so ``waldur_mastermind.marketplace`` does not
import upward across layers::

    marketplace_hooks.invoices_billing.register(INVOICES_BILLING)

This module is for callbacks *marketplace* makes. Callbacks between two
higher-layer apps belong to the app that makes them (see ``invoices.hooks``).

How marketplace calls a slot:

- through the wrapper function below when the code has a sensible answer
  without the provider (``count_active_campaigns`` -> 0): the fallback is then
  written once, here;
- through ``<slot>.get()`` when the caller itself decides what "absent" means
  (hide an admin action, answer 404).

Every provider is registered by an app shipped in the same package, so an
empty slot whose app is installed means a broken ``ready()``, not an optional
feature: ``missing_providers()`` names them, and the ``waldur.marketplace.E001``
system check fails on it. The fallbacks only keep a partially configured
process (a test settings module without the app) working.

Callbacks whose arguments are easy to swap (two dates, a year and a month, two
projects) are typed as ``Protocol`` with named parameters and called by
keyword, so a provider that names them differently fails loudly.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Protocol

from waldur_core.core.slots import Slot, missing

if TYPE_CHECKING:
    from django.db.models import Model, QuerySet
    from rest_framework.request import Request

    from waldur_core.core.models import User

    # tach-ignore(type-only: hook signatures name tenancy models; nothing is imported at runtime)
    from waldur_core.structure.models import Customer, Project, ServiceSettings

    # tach-ignore(type-only: hook signatures name catalog models; nothing is imported at runtime)
    from waldur_mastermind.marketplace.catalog.models import (
        Offering,
        OfferingComponent,
        PlanComponent,
        ServiceProvider,
    )

    # tach-ignore(type-only: hook signatures name the order; nothing is imported at runtime)
    from waldur_mastermind.marketplace.orders.models import Order

    # tach-ignore(type-only: hook signatures name the resource; nothing is imported at runtime)
    from waldur_mastermind.marketplace.resources.models import Resource

    # tach-ignore(type-only: hook signatures name component usage; nothing is imported at runtime)
    from waldur_mastermind.marketplace.usage.models import ComponentUsage


# --- Providers ---------------------------------------------------------------


@dataclass(frozen=True)
class QuotaHistoryProvider:
    """Daily quota history persistence and queries (``analytics``)."""

    # [(scope, quota name, usage, day)]
    record_daily_quotas: Callable[[list[tuple[Model, str, int, date]]], None]
    # (scope, quota name) -> [{"date", "usage"}]
    get_daily_quota_history: Callable[[Model, str], list[dict[str, Any]]]


@dataclass(frozen=True)
class PidActionsProvider:
    """DataCite PID admin actions on offerings (``waldur_pid``)."""

    create_doi: Callable[[Offering], None]
    update_doi: Callable[[Offering], None]
    # Take the offering's serialized reference ("<app_label>.<model>:<uuid>").
    schedule_link_doi_with_collection: Callable[[str], None]
    schedule_update_referrable: Callable[[str], None]


@dataclass(frozen=True)
class OpenStackAdminProvider:
    """OpenStack-specific Django admin actions on resources."""

    get_restore_limits_executor: Callable[[], Any]
    schedule_create_lost_resources: Callable[[], None]


@dataclass(frozen=True)
class OpenStackInstanceReportProvider:
    """OpenStack instance list and aggregation reports (``waldur_openstack``)."""

    get_instance_queryset: Callable[[Request], QuerySet]
    # (the queryset or one page of it) -> rows
    serialize_instances: Callable[[Iterable[Any]], list[dict[str, Any]]]
    # (request, {offering uuid: offering info}) -> rows
    aggregate_instances: Callable[
        [Request, dict[str, dict[str, Any]]], list[dict[str, Any]]
    ]


@dataclass(frozen=True)
class SiteAgentProvider:
    """Site-agent messaging and config generation (``marketplace_site_agent``)."""

    # (offerings, validated request, Waldur API URL) -> the agent's config
    generate_agent_config: Callable[[list[Offering], dict[str, Any], str], Any]
    offering_agent_config: Callable[[Offering], dict[str, Any]]
    # (request, view, offering, validated request) -> the import's response data
    import_agent_configuration: Callable[
        [Request, Any, Offering, dict[str, Any]], dict[str, Any]
    ]
    # offering -> how many of its long-running agents are disconnected
    count_disconnected_agents: Callable[[Offering], int]


@dataclass(frozen=True)
class PolicyProvider:
    """SLURM periodic policy checks (``policy``)."""

    has_slurm_periodic_policy: Callable[[Offering], bool]


# Queryset in, queryset out: generic so that a custom queryset class (and its
# methods) survives the call.


class FilterOrdersFromAward(Protocol):
    """Keep the orders of an awarded proposal (``value``) or the others."""

    def __call__[QS: QuerySet](self, queryset: QS, value: bool) -> QS: ...


class AnnotateOfferings(Protocol):
    def __call__[QS: QuerySet](self, queryset: QS) -> QS: ...


@dataclass(frozen=True)
class ProposalProvider:
    """Proposal-based offering annotations and order award filters (``proposal``)."""

    filter_orders_from_award: FilterOrdersFromAward
    annotate_offerings_open_for_proposals: AnnotateOfferings
    is_offering_open_for_proposals: Callable[[Offering], bool]
    offering_ids_in_active_calls: Callable[[], Iterable[int]]
    offering_ids_open_for_proposals: Callable[[], Iterable[int]]


class MoveResourceInvoiceItems(Protocol):
    def __call__(
        self, resource: Resource, old_project: Project, target_project: Project
    ) -> None: ...


class HasMutableInvoiceForPeriod(Protocol):
    def __call__(self, customer: Customer, year: int, month: int) -> bool: ...


class GetHistoricalAllocatedForComponent(Protocol):
    def __call__(
        self, component: OfferingComponent, year: int, month: int
    ) -> Decimal: ...


class ListTerminatedResourceInvoiceItems(Protocol):
    """Invoice items of the month that bill resources already terminated."""

    def __call__(
        self, terminated_resource_ids: Iterable[int], year: int, month: int
    ) -> QuerySet: ...


@dataclass(frozen=True)
class InvoicesBillingProvider:
    """What marketplace's order, usage and resource flows need from billing
    (``invoices``): writes to invoices and the checks that guard them."""

    handle_resource_renewal: Callable[[Resource, Order], None]
    move_resource_invoice_items: MoveResourceInvoiceItems
    get_invoice_item_for_component_usage: Callable[[ComponentUsage], Any]
    has_recent_invoice_items: Callable[[Resource, date], bool]
    has_mutable_invoice_for_period: HasMutableInvoiceForPeriod
    get_historical_allocated_for_component: GetHistoricalAllocatedForComponent
    get_billed_resource_ids_for_months: Callable[[list[tuple[int, int]]], set[int]]
    get_charged_discount_percent: Callable[[Resource, PlanComponent], Decimal]
    get_oldest_invoice_item_year_month: Callable[[], tuple[int, int] | None]
    list_terminated_resource_invoice_items: ListTerminatedResourceInvoiceItems
    # (invoice items) -> (items deleted, invoices whose cache was refreshed)
    delete_invoice_items_and_update_cache: Callable[[QuerySet], tuple[int, int]]


class AnnotateOfferingsWithInvoiceCosts(Protocol):
    def __call__[QS: QuerySet](
        self,
        queryset: QS,
        include_total_cost: bool,
        include_total_cost_estimated: bool,
    ) -> QS: ...


class ExcludeCreditCompensation(Protocol):
    """Drop the lines that only move credit from invoice items."""

    def __call__[QS: QuerySet](self, invoice_items: QS) -> QS: ...


class GetOfferingInvoiceItems(Protocol):
    def __call__(
        self,
        offering: Offering,
        active_customers: QuerySet[Customer],
        start: date,
        end: date,
    ) -> QuerySet: ...


class GetTotalCostOfActiveResourcesPerOffering(Protocol):
    def __call__(self, start: date, end: date) -> Any: ...


class GetProviderTopCustomersByRevenue(Protocol):
    def __call__(
        self, customer: Customer, start_date: date, limit: int = 10
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class InvoicesReportingProvider:
    """Read-only revenue and cost figures for marketplace's statistics
    endpoints (``invoices``)."""

    get_service_provider_revenue: Callable[[Customer, date], Any]
    annotate_offerings_with_invoice_costs: AnnotateOfferingsWithInvoiceCosts
    get_offering_invoice_items: GetOfferingInvoiceItems
    exclude_credit_compensation: ExcludeCreditCompensation
    get_total_cost_of_active_resources_per_offering: (
        GetTotalCostOfActiveResourcesPerOffering
    )
    get_provider_top_customers_by_revenue: GetProviderTopCustomersByRevenue
    get_offering_revenue_since: Callable[[Offering, date], Any]


# --- Slots -------------------------------------------------------------------

unresolved_tickets_counter = Slot[Callable[["QuerySet[Resource]"], int]](
    "unresolved_tickets_counter", providing_app="waldur_mastermind.support"
)
quota_history = Slot[QuotaHistoryProvider](
    "quota_history", providing_app="waldur_mastermind.analytics"
)
active_campaigns_counter = Slot[Callable[["ServiceProvider", date], int]](
    "active_campaigns_counter", providing_app="waldur_mastermind.promotions"
)
freeipa_username_resolver = Slot[Callable[["User"], str]](
    "freeipa_username_resolver", providing_app="waldur_freeipa"
)
pid_actions = Slot[PidActionsProvider]("pid_actions", providing_app="waldur_pid")
openstack_admin = Slot[OpenStackAdminProvider](
    "openstack_admin", providing_app="waldur_mastermind.marketplace_openstack"
)
# () -> names of the component types measured in MB (e.g. OpenStack ram, disk)
mb_component_types_provider = Slot[Callable[[], frozenset[str]]](
    "mb_component_types_provider",
    providing_app="waldur_mastermind.marketplace_openstack",
)
# (service settings) -> flavors, each with uuid, name, cores, ram and disk
service_settings_flavors_provider = Slot[Callable[["ServiceSettings"], Iterable[Any]]](
    "service_settings_flavors_provider",
    providing_app="waldur_mastermind.marketplace_openstack",
)
# (tenant) -> [{"uuid", "name", "subnets": [{"uuid", "name", "cidr"}]}], hex UUIDs
tenant_networks_provider = Slot[Callable[["Model"], list[dict]]](
    "tenant_networks_provider",
    providing_app="waldur_mastermind.marketplace_openstack",
)
openstack_instance_report = Slot[OpenStackInstanceReportProvider](
    "openstack_instance_report", providing_app="waldur_openstack"
)
site_agent = Slot[SiteAgentProvider](
    "site_agent", providing_app="waldur_mastermind.marketplace_site_agent"
)
policy = Slot[PolicyProvider]("policy", providing_app="waldur_mastermind.policy")
proposal = Slot[ProposalProvider](
    "proposal", providing_app="waldur_mastermind.proposal"
)
invoices_billing = Slot[InvoicesBillingProvider](
    "invoices_billing", providing_app="waldur_mastermind.invoices"
)
invoices_reporting = Slot[InvoicesReportingProvider](
    "invoices_reporting", providing_app="waldur_mastermind.invoices"
)

SLOTS: tuple[Slot, ...] = (
    unresolved_tickets_counter,
    quota_history,
    active_campaigns_counter,
    freeipa_username_resolver,
    pid_actions,
    openstack_admin,
    mb_component_types_provider,
    service_settings_flavors_provider,
    tenant_networks_provider,
    openstack_instance_report,
    site_agent,
    policy,
    proposal,
    invoices_billing,
    invoices_reporting,
)


def missing_providers() -> list[tuple[str, str]]:
    """``(slot, app)`` for each slot whose app is installed but never filled it."""
    return [(slot.name, slot.providing_app) for slot in missing(SLOTS)]


# --- Calls with a fallback ---------------------------------------------------
# support


def count_unresolved_tickets(active_resources: QuerySet[Resource]) -> int:
    counter = unresolved_tickets_counter.get()
    return 0 if counter is None else counter(active_resources)


# analytics


def record_daily_quotas(entries: list[tuple[Model, str, int, date]]) -> None:
    if (provider := quota_history.get()) is not None:
        provider.record_daily_quotas(entries)


def get_daily_quota_history(scope: Model, name: str) -> list[dict[str, Any]]:
    if (provider := quota_history.get()) is None:
        return []
    return provider.get_daily_quota_history(scope, name)


# promotions


def count_active_campaigns(service_provider: ServiceProvider, today: date) -> int:
    counter = active_campaigns_counter.get()
    return 0 if counter is None else counter(service_provider, today)


# waldur_freeipa


def resolve_freeipa_username(user: User) -> str:
    resolver = freeipa_username_resolver.get()
    return "" if resolver is None else resolver(user)


# OpenStack


def get_mb_component_types() -> frozenset[str]:
    provider = mb_component_types_provider.get()
    return frozenset() if provider is None else provider()


def get_service_settings_flavors(service_settings: ServiceSettings) -> Iterable[Any]:
    """The flavors of a cloud; the Kubernetes site checks compare them across
    OpenStack sites."""
    provider = service_settings_flavors_provider.get()
    return [] if provider is None else provider(service_settings)


def get_tenant_networks(tenant: Model | None) -> list[dict]:
    """The internal networks of a VPC; a Kubernetes cluster ordered into an
    existing VPC is checked against them. A resource without a backend tenant
    has none."""
    provider = tenant_networks_provider.get()
    if provider is None or tenant is None:
        return []
    return provider(tenant)


# site agent


def count_disconnected_site_agents(offering: Offering) -> int:
    """How many of the offering's long-running site agents stopped reporting;
    none without the site-agent app."""
    provider = site_agent.get()
    return 0 if provider is None else provider.count_disconnected_agents(offering)


# policy


def has_slurm_periodic_policy(offering: Offering) -> bool:
    if (provider := policy.get()) is None:
        return False
    return provider.has_slurm_periodic_policy(offering)


# proposal


def filter_orders_from_award[QS: QuerySet](queryset: QS, value: bool) -> QS:
    if (provider := proposal.get()) is None:
        return queryset.none() if value else queryset
    return provider.filter_orders_from_award(queryset=queryset, value=value)


def annotate_offerings_open_for_proposals[QS: QuerySet](queryset: QS) -> QS:
    if (provider := proposal.get()) is None:
        return queryset
    return provider.annotate_offerings_open_for_proposals(queryset=queryset)


def is_offering_open_for_proposals(offering: Offering) -> bool:
    if (provider := proposal.get()) is None:
        return False
    return provider.is_offering_open_for_proposals(offering)


def offering_ids_in_active_calls() -> Iterable[int]:
    if (provider := proposal.get()) is None:
        return ()
    return provider.offering_ids_in_active_calls()


def offering_ids_open_for_proposals() -> Iterable[int]:
    if (provider := proposal.get()) is None:
        return ()
    return provider.offering_ids_open_for_proposals()


# invoices: billing


def handle_resource_renewal(resource: Resource, order: Order) -> None:
    if (provider := invoices_billing.get()) is not None:
        provider.handle_resource_renewal(resource, order)


def move_resource_invoice_items(
    resource: Resource, old_project: Project, target_project: Project
) -> None:
    if (provider := invoices_billing.get()) is not None:
        provider.move_resource_invoice_items(
            resource=resource, old_project=old_project, target_project=target_project
        )


def get_invoice_item_for_component_usage(component_usage: ComponentUsage) -> Any:
    if (provider := invoices_billing.get()) is None:
        return None
    return provider.get_invoice_item_for_component_usage(component_usage)


def has_recent_invoice_items(resource: Resource, since: date) -> bool:
    if (provider := invoices_billing.get()) is None:
        return False
    return provider.has_recent_invoice_items(resource, since)


def has_mutable_invoice_for_period(customer: Customer, year: int, month: int) -> bool:
    if (provider := invoices_billing.get()) is None:
        return False
    return provider.has_mutable_invoice_for_period(
        customer=customer, year=year, month=month
    )


def get_historical_allocated_for_component(
    component: OfferingComponent, year: int, month: int
) -> Decimal:
    if (provider := invoices_billing.get()) is None:
        return Decimal(0)
    return provider.get_historical_allocated_for_component(
        component=component, year=year, month=month
    )


def get_billed_resource_ids_for_months(months: list[tuple[int, int]]) -> set[int]:
    if (provider := invoices_billing.get()) is None:
        return set()
    return provider.get_billed_resource_ids_for_months(months)


def get_charged_discount_percent(
    resource: Resource, plan_component: PlanComponent
) -> Decimal:
    """The volume discount, in percent, the latest prepaid charge of
    ``plan_component`` on ``resource`` got on the invoice; 0 without invoices."""
    if (provider := invoices_billing.get()) is None:
        return Decimal(0)
    return provider.get_charged_discount_percent(resource, plan_component)


def get_oldest_invoice_item_year_month() -> tuple[int, int] | None:
    if (provider := invoices_billing.get()) is None:
        return None
    return provider.get_oldest_invoice_item_year_month()


def list_terminated_resource_invoice_items(
    terminated_resource_ids: Iterable[int], year: int, month: int
) -> QuerySet | None:
    if (provider := invoices_billing.get()) is None:
        return None
    return provider.list_terminated_resource_invoice_items(
        terminated_resource_ids=terminated_resource_ids, year=year, month=month
    )


def delete_invoice_items_and_update_cache(items: QuerySet) -> tuple[int, int]:
    if (provider := invoices_billing.get()) is None:
        return 0, 0
    return provider.delete_invoice_items_and_update_cache(items)


# invoices: reporting


def get_service_provider_revenue(customer: Customer, start: date) -> Any:
    if (provider := invoices_reporting.get()) is None:
        return []
    return provider.get_service_provider_revenue(customer, start)


def annotate_offerings_with_invoice_costs[QS: QuerySet](
    queryset: QS,
    include_total_cost: bool,
    include_total_cost_estimated: bool,
) -> QS:
    if (provider := invoices_reporting.get()) is None:
        return queryset
    return provider.annotate_offerings_with_invoice_costs(
        queryset=queryset,
        include_total_cost=include_total_cost,
        include_total_cost_estimated=include_total_cost_estimated,
    )


def get_offering_invoice_items(
    offering: Offering, active_customers: QuerySet[Customer], start: date, end: date
) -> QuerySet | None:
    if (provider := invoices_reporting.get()) is None:
        return None
    return provider.get_offering_invoice_items(
        offering=offering, active_customers=active_customers, start=start, end=end
    )


def exclude_credit_compensation[QS: QuerySet](invoice_items: QS) -> QS:
    if (provider := invoices_reporting.get()) is None:
        return invoice_items
    return provider.exclude_credit_compensation(invoice_items=invoice_items)


def get_total_cost_of_active_resources_per_offering(start: date, end: date) -> Any:
    if (provider := invoices_reporting.get()) is None:
        return []
    return provider.get_total_cost_of_active_resources_per_offering(
        start=start, end=end
    )


def get_provider_top_customers_by_revenue(
    customer: Customer, start_date: date, limit: int = 10
) -> list[dict[str, Any]]:
    if (provider := invoices_reporting.get()) is None:
        return []
    return provider.get_provider_top_customers_by_revenue(
        customer=customer, start_date=start_date, limit=limit
    )


def get_offering_revenue_since(offering: Offering, start_date: date) -> Any:
    if (provider := invoices_reporting.get()) is None:
        return 0
    return provider.get_offering_revenue_since(offering, start_date)
