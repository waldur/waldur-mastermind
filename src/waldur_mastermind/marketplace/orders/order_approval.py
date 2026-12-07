"""Pure auto-approval eligibility rules for marketplace orders.

State transitions live in ``waldur_mastermind.marketplace.orders.services``.
"""

from __future__ import annotations

import logging
from decimal import Decimal

from waldur_core.core.models import User
from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import services as _orders_services

logger = logging.getLogger(__name__)

AutoApprovalRule = (
    orders_models.ProjectOrderAutoApproval | orders_models.CustomerOrderAutoApproval
)


def estimated_monthly_cost(order: orders_models.Order) -> Decimal:
    """Recurring monthly cost of an order, excluding one-time and switch fees.

    TERMINATE orders are treated as zero — terminating a resource removes
    future recurring billing.
    """
    if order.type == OrderTypes.TERMINATE:
        return Decimal("0")
    if not order.plan:
        return Decimal("0")
    return Decimal(str(order.plan.get_estimate(order.limits)))


def _has_usage_component(order: orders_models.Order) -> bool:
    return billing_mode.resolve_for_order(order).is_usage_based


def effective_rule(project) -> AutoApprovalRule | None:
    """The enabled rule that decides auto-approval for ``project``'s orders.

    A project's own rule replaces its organization's, whatever either limit
    is: a disabled project rule turns auto-approval off for the project. Only
    a project without a rule falls back to the organization's.
    """
    project_rule = orders_models.ProjectOrderAutoApproval.objects.filter(
        project=project
    ).first()
    if project_rule is not None:
        return project_rule if project_rule.enabled else None
    return orders_models.CustomerOrderAutoApproval.objects.filter(
        customer_id=project.customer_id, enabled=True
    ).first()


def _monthly_cost(order: orders_models.Order) -> Decimal | None:
    """The order's estimated monthly cost, or None when it cannot be told."""
    try:
        return estimated_monthly_cost(order)
    except Exception as exc:
        logger.warning(
            "Auto-approval skipped for order %s: cost estimate failed (%s).",
            order.uuid,
            exc,
        )
        return None


def _eligible_rule(
    order: orders_models.Order,
) -> tuple[AutoApprovalRule | None, Decimal | None]:
    """The rule that would auto-approve ``order``, with the order's estimated
    monthly cost, or ``(None, None)``."""
    if order.state != OrderStates.PENDING_CONSUMER:
        return None, None
    if order.plan is None and order.type != OrderTypes.TERMINATE:
        return None, None
    if orders_permissions.order_is_held_for_purchase_order(order):
        return None, None
    if orders_permissions.order_autoapprove_is_disabled(order):
        return None, None

    rule = effective_rule(order.project)
    if rule is None:
        return None, None

    if _has_usage_component(order):
        return None, None

    monthly = _monthly_cost(order)
    if monthly is None or monthly > rule.monthly_cost_limit:
        return None, None

    if getattr(rule, "created_by_id", None) is None:
        return None, None

    return rule, monthly


def eligible_rule(
    order: orders_models.Order,
) -> tuple[AutoApprovalRule | None, Decimal | None]:
    return _eligible_rule(order)


def evaluate_auto_approval(
    order: orders_models.Order,
) -> AutoApprovalRule | None:
    """Return the rule that would auto-approve this order, or None.

    Pure function: makes no state changes. Locking and re-checks live in
    ``orders.services.try_apply_auto_approval``.
    """
    rule, _monthly = _eligible_rule(order)
    return rule


def confirm_pending_terminate_order(
    order: orders_models.Order, reviewer: User
) -> orders_models.Order:
    return _orders_services.confirm_pending_terminate_order(
        order=order, reviewer=reviewer
    )


def try_apply_auto_approval(order_pk: int) -> bool:
    return _orders_services.try_apply_auto_approval(order_pk)
