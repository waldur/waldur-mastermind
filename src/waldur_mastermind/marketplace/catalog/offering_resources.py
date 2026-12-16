"""The resources of offerings, as catalog sees them.

catalog owns offerings and their plans; the resources created from them are
``resources``'. Some of catalog's own fields and filters still depend on them:
an offering's consumers see it and its access subnets, a plan shows how many
resources use it, and so on. catalog asks the questions below, and
``resources.offering_resources`` answers them, registered in
``MarketplaceConfig.ready()``, so catalog imports nothing of ``resources``.
What the resources refuse to have changed under them, they say through
``marketplace.dependents`` (``resources.offering_dependents``).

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

    def offering_ids_used_in_projects_of(self, user) -> Any:
        """The ids of the offerings whose live resources are in the projects
        ``user`` holds a role on, as a subquery."""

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

    # How much an offering or a plan is used

    def live_resource_count(self, offering) -> int:
        """How many live resources use the offering."""

    def offering_has_resources(self, offering) -> bool:
        """Whether any resource, in any state, uses the offering."""

    def plan_has_resources(self, plan) -> bool:
        """Whether any resource, in any state, uses the plan."""

    def plan_resource_count(self, plan) -> int:
        """How many resources, in any state, use the plan."""

    def plan_live_resource_count(self, plan) -> int:
        """How many live resources use the plan."""

    def plan_resource_count_subquery(self) -> Any:
        """A subquery counting, for a queryset of plans, the resources using
        each one."""

    def release_in_use(self, offering, version: str) -> bool:
        """Whether a live resource of the offering runs the release
        ``version``, or an order not yet finished asks for it."""

    # The offering's scope resource

    def annotate_scope_resource(self, queryset) -> Any:
        """Offerings annotated with ``scope_resource_uuid`` and
        ``scope_resource_name``: the resource whose scope is the offering's
        scope, if any."""

    def terminated_scope_exists(self, content_type_id, object_id) -> Any:
        """An ``Exists`` expression: a terminated resource has the scope
        (``content_type_id``, ``object_id``), such as the tenant of a
        per-tenant offering. Both are expressions, usually ``OuterRef``."""

    # A project's VPC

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
