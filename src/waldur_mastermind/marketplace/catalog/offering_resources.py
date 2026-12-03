"""The resources of offerings, as catalog sees them.

catalog owns offerings and their plans; the resources created from them are
``resources``'. Some of catalog's own rules still depend on them: an offering
with live resources is not deleted, a plan that resources use keeps its unit,
an offering's consumers see it and its access subnets, and so on. catalog asks
the questions below, and ``resources.offering_resources`` answers them,
registered in ``MarketplaceConfig.ready()``, so catalog imports nothing of
``resources``.

Where an answer feeds a queryset (a filter or an annotation), it is a subquery
or an expression; elsewhere it is a plain value. A *live* resource is one that
is not terminated.
"""

import dataclasses
from typing import Any, Protocol

from django.core.exceptions import ImproperlyConfigured


@dataclasses.dataclass(frozen=True)
class ProjectVpc:
    """A project's VPC, as a Kubernetes cluster ordered into it sees it."""

    pk: int
    uuid: Any
    name: str
    backend_id: str
    scope: Any
    content_type_id: int | None
    object_id: int | None
    offering: Any


class OfferingResources(Protocol):
    # Who uses offerings

    def offering_ids_used_by(self, *, customer_uuid=None, project_uuid=None) -> Any:
        """The ids of the offerings the customer's or the project's live
        resources use, as a subquery."""

    def offering_ids_visible_to(self, user) -> Any:
        """The ids of the offerings of the resources ``user`` sees, as a
        subquery."""

    def consumer_customer_ids(self, provider_customer_uuid) -> Any:
        """The ids of the customers with resources, in any state, of the
        provider organization's offerings, as a subquery."""

    def live_consumer_customer_ids(self, offering_uuids=None) -> Any:
        """The ids of the customers with live resources of the offerings
        (every offering when None), as a subquery."""

    def live_consumer_project_ids(self, offering_ids) -> Any:
        """The ids of the projects with live resources of the offerings, as a
        subquery."""

    def live_use_exists(self, customer_id, offering_id) -> Any:
        """An ``Exists`` expression: the customer has a live resource of the
        offering. Both are expressions, usually ``OuterRef``."""

    def consumer_count(self, offering_id) -> Any:
        """A subquery counting the distinct customers with resources that are
        OK, updating or terminating of the offering ``offering_id`` (an
        expression, usually ``OuterRef``); empty when there are none."""

    # Whether an offering or a plan is in use

    def has_resources(self, offering) -> bool:
        """Whether any resource, in any state, uses the offering."""

    def has_live_resources(self, offering) -> bool:
        """Whether a live resource uses the offering."""

    def has_billed_resources(self, offering) -> bool:
        """Whether a resource beyond creation and not terminated uses the
        offering."""

    def live_resource_count(self, offering) -> int:
        """How many live resources use the offering."""

    def plan_has_resources(self, plan) -> bool:
        """Whether any resource, in any state, uses the plan."""

    def plan_resource_count(self, plan) -> int:
        """How many resources, in any state, use the plan."""

    def plan_live_resource_count(self, plan) -> int:
        """How many live resources use the plan."""

    def plan_resource_count_subquery(self) -> Any:
        """A subquery counting, for a queryset of plans, the resources using
        each one."""

    def count_changed_since_order(self, offering, name) -> int:
        """How many live resources of the offering hold a value of the option
        ``name`` that differs from the one they were ordered with."""

    # The offering's scope resource

    def annotate_scope_resource(self, queryset) -> Any:
        """Offerings annotated with ``scope_resource_uuid`` and
        ``scope_resource_name``: the resource whose scope is the offering's
        scope, if any."""

    def terminated_scope_exists(self, content_type_id, object_id) -> Any:
        """An ``Exists`` expression: a terminated resource has the scope
        (``content_type_id``, ``object_id``), such as the tenant of a
        per-tenant offering. Both are expressions, usually ``OuterRef``."""

    # Option values the offering defines for its resources

    def fill_missing_options(self, offering, values_for) -> None:
        """Give each live resource of the offering the option values it lacks.
        ``values_for(attributes)`` says the values a resource ordered with
        those attributes should hold; values already set are kept."""

    def project_vpc(self, uuid, project) -> ProjectVpc | None:
        """The project's VPC ``uuid``: an OpenStack tenant resource that is
        OK."""


_resources: OfferingResources | None = None


def register(resources: OfferingResources) -> None:
    global _resources
    _resources = resources


def get() -> OfferingResources:
    if _resources is None:
        raise ImproperlyConfigured(
            "No offering resources are registered: "
            "MarketplaceConfig.ready() registers the resources ones."
        )
    return _resources
