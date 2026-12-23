"""Whether an order prepared ahead of time could still be placed.

Features that prepare orders before anyone places them -- proposal
allocation, infosystem estimates -- check here the rules an offering, a plan
and a set of limits are held to. ``order_problem`` covers a new resource and
``change_problem`` an update order on an existing one.

Of the marketplace's own order validation, these apply the offering's state
and the shape of the limits: their keys, bounds and precision. They add two
rules the order endpoint does not enforce, on purpose: a new resource is not
placed with a blocked or archived provider, and no resource is moved onto an
archived plan. An existing resource keeps its archived plan, and may still be
resized on it.

They do not check what depends on who orders, or on everything else ordered
by then, and leave it to the order itself: the plan's ``max_amount``,
organization-group and private-offering access, a blocked or archived
consumer, the project's end date, the plugin's limits validator, the
component's ``limit_amount`` and ``max_available_limit``, and derived limits.
"""

import decimal
from typing import Any, cast

from django.utils.translation import gettext as _
from django.utils.translation import gettext_lazy
from rest_framework import serializers

from waldur_core.core.permissions import has_staff_access
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models

# The offering states an order may still be placed in, as the marketplace's
# own order validation has them.
ORDERABLE_OFFERING_STATES = (OfferingStates.ACTIVE, OfferingStates.PAUSED)


def error_text(error) -> str:
    """A validation error's messages as one line."""
    detail = getattr(error, "detail", error)
    if isinstance(detail, dict):
        return " ".join(error_text(value) for value in detail.values())
    if isinstance(detail, list):
        return " ".join(error_text(value) for value in detail)
    return str(detail)


def validate_orderable_limits(limits, offering, plan) -> None:
    """Hold ``limits`` to what the offering's components accept, as the order
    placing them would.

    The keys must be the limit components of ``plan`` (or of the offering
    where there is no plan), and each value inside the component's bounds and
    precision. The running total against ``max_available_limit`` is left to
    the order that allocation places. Raises a ``ValidationError`` on
    ``limits``.
    """
    try:
        for component, value in catalog_limits.get_components_map(
            limits or {}, offering, plan
        ):
            catalog_limits.validate_limit_precision(value, component)
            catalog_limits.validate_min_max_limit(value, component)
    except serializers.ValidationError as exc:
        detail = exc.detail
        if isinstance(detail, dict) and "limits" in detail:
            detail = cast("dict[str, Any]", detail)["limits"]
        raise serializers.ValidationError({"limits": detail})
    except (TypeError, ValueError, decimal.InvalidOperation):
        # A value stored before limits were typed (null, "") is no amount.
        raise serializers.ValidationError(
            {"limits": gettext_lazy("Every limit must be a number.")}
        )


def _offering_problem(offering) -> str:
    if offering.state not in ORDERABLE_OFFERING_STATES:
        return _("The offering %(offering)s is %(state)s and takes no orders.") % {
            "offering": offering.name,
            "state": offering.get_state_display().lower(),
        }
    return ""


def new_plan(order):
    """The plan ``order`` moves its resource to: a create order's plan, or the
    new plan of a plan switch. Other orders keep the resource's plan, which
    may have been archived or closed to the organization since."""
    if order.type == OrderTypes.CREATE:
        return order.plan
    if order.type == OrderTypes.UPDATE and order.old_plan not in (None, order.plan):
        return order.plan
    return None


def plans_open_to(plans, project, request):
    """Those of ``plans`` the project's organization may order on: those with
    no organization groups, or one of its own (the catalogue's
    ``PlanQuerySet.filter_for_customer``). Staff may order on any."""
    if has_staff_access(request):
        return plans
    return plans.filter_for_customer(project.customer.uuid)


def orderable_plans(offering, project, request):
    """The plans of ``offering`` an order in ``project`` may move to: not
    archived, and open to the project's organization, as the order's checks
    hold it (``order_checks.check_order_access``)."""
    plans = catalog_models.Plan.objects.filter(offering=offering, archived=False)
    return plans_open_to(plans, project, request).distinct()


def archived_plan_problem(offering, plan) -> str:
    """Why ``plan`` of ``offering`` takes no new orders, or '': it is archived.
    A resource keeps an archived plan it already has."""
    if plan is not None and plan.archived:
        return _("The plan %(plan)s of %(offering)s is archived.") % {
            "plan": plan.name,
            "offering": offering.name,
        }
    return ""


def _limits_problem(offering, plan, limits) -> str:
    try:
        validate_orderable_limits(limits, offering, plan)
    except serializers.ValidationError as error:
        return _("%(offering)s does not accept the limits: %(reason)s") % {
            "offering": offering.name,
            "reason": error_text(error),
        }
    return ""


def order_problem(offering, plan=None, limits=None) -> str:
    """Why a new resource of ``offering`` on ``plan`` with ``limits`` could not
    be ordered, or ''.

    The offering takes orders, its provider is neither blocked nor archived,
    the plan is not archived, and the limits fit the components. ``limits``
    of None are not checked; an empty dict is.
    """
    problem = _offering_problem(offering)
    if problem:
        return problem
    customer = offering.customer
    if customer is not None and customer.blocked:
        return _("The provider of %(offering)s, %(provider)s, is blocked.") % {
            "offering": offering.name,
            "provider": customer.name,
        }
    if customer is not None and customer.archived:
        return _("The provider of %(offering)s, %(provider)s, is archived.") % {
            "offering": offering.name,
            "provider": customer.name,
        }
    problem = archived_plan_problem(offering, plan)
    if problem:
        return problem
    if limits is not None:
        return _limits_problem(offering, plan, limits)
    return ""


def change_problem(resource, plan=None, limits=None) -> str:
    """Why an update order on ``resource`` -- a switch to ``plan``, new
    ``limits``, or both -- could not be placed, or ''.

    The offering takes orders, as the marketplace requires of every update.
    A switch must stay within the resource's offering, as ``switch_plan``
    requires, and may not move onto an archived plan; the resource's own plan
    may be archived, as an archived plan keeps the resources it has. New limits
    need an offering type that takes limit updates, and must fit the
    components of the plan the resource ends up on, as the update order holds
    them. The provider's state does not stop a change to an existing
    resource.
    """
    offering = resource.offering
    problem = _offering_problem(offering)
    if problem:
        return problem
    if plan is not None and plan != resource.plan:
        if plan.offering_id != offering.id:
            return _("The plan %(plan)s does not belong to %(offering)s.") % {
                "plan": plan.name,
                "offering": offering.name,
            }
        problem = archived_plan_problem(offering, plan)
        if problem:
            return problem
    if limits is None:
        return ""
    if not plugins.manager.can_update_limits(offering.type):
        return _("The limits of %(offering)s resources cannot be changed.") % {
            "offering": offering.name
        }
    return _limits_problem(offering, plan or resource.plan, limits)


def has_pending_order(resource) -> bool:
    """Whether ``resource`` has an order waiting for review or executing."""
    if resource is not None and resource.pk is None:
        # A resource an order is about to create has no orders yet, and an
        # unsaved instance cannot be used in a query.
        return False
    states = (
        OrderStates.PENDING_CONSUMER,
        OrderStates.PENDING_PROVIDER,
        OrderStates.EXECUTING,
    )
    # A subset of PENDING_ORDER_STATES, so the page-wide prefetch of
    # pending orders made by list views answers it without a query.
    prefetched = getattr(resource, "prefetched_pending_orders", None)
    if prefetched is not None:
        return any(order.state in states for order in prefetched)
    return orders_models.Order.objects.filter(
        resource=resource, state__in=states
    ).exists()
