import logging
from decimal import Decimal

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.marketplace import billing_mode
from waldur_mastermind.marketplace.enums import OrderStates, OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import utils as orders_utils

logger = logging.getLogger(__name__)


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


AutoApprovalRule = (
    orders_models.ProjectOrderAutoApproval | orders_models.CustomerOrderAutoApproval
)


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


def _eligible_rule(
    order: orders_models.Order,
) -> tuple[AutoApprovalRule | None, Decimal | None]:
    """The rule that would auto-approve ``order``, with the order's estimated
    monthly cost, or ``(None, None)``.

    Who may set a rule up is checked when it is saved (APPROVE_ORDER on its
    scope), not each time it approves an order. A rule still needs a user
    to approve as: one whose creator was deleted approves nothing.
    """
    if order.state != OrderStates.PENDING_CONSUMER:
        return None, None
    if order.plan is None and order.type != OrderTypes.TERMINATE:
        return None, None
    # Same question the consumer gate asks, asked the same way: an order still
    # owing a purchase order document is held at PENDING_CONSUMER, and a rule
    # must not be the thing that waves it through.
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

    if rule.created_by_id is None:
        return None, None

    return rule, monthly


def evaluate_auto_approval(
    order: orders_models.Order,
) -> AutoApprovalRule | None:
    """Return the rule that would auto-approve this order, or None.

    The rule is the project's or, for a project without one, the
    organization's (see ``effective_rule``).

    Pure function: makes no state changes. Locking and re-checks are the
    caller's responsibility (see try_apply_auto_approval).
    """
    rule, _monthly = _eligible_rule(order)
    return rule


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


def confirm_pending_terminate_order(
    order: orders_models.Order, reviewer
) -> orders_models.Order:
    """Approve an existing pending-consumer terminate order.

    Used when a user with consumer approval rights submits terminate for a
    resource that already has a pending termination request.
    """
    if order.type != OrderTypes.TERMINATE:
        raise serializers.ValidationError(_("Order is not a termination order."))
    if order.state != OrderStates.PENDING_CONSUMER:
        raise serializers.ValidationError(_("Order is not pending consumer review."))

    with transaction.atomic():
        order = (
            orders_models.Order.objects.select_for_update(of=("self",))
            .select_related("project", "offering", "plan")
            .get(pk=order.pk)
        )
        order.review_by_consumer(reviewer)
        transition_order_from_consumer_approval(order, reviewer)
    return order


def transition_order_from_consumer_approval(
    order: orders_models.Order, reviewer
) -> str:
    """Route a consumer-cleared order to its next state.

    Caller MUST have called order.review_by_consumer(reviewer) first and MUST
    hold a select_for_update lock on the order row inside an open atomic block.

    Returns one of: "pending_project", "pending_provider", "pending_start_date",
    "executing".
    """
    # Consumer approval is what the offering's new-order recipients wait for:
    # an order the consumer may still reject is not one the provider can act
    # on. Every way out of consumer review passes through here.
    orders_tasks.notify_about_new_order_on_commit(order)

    next_state = orders_utils.next_order_state(order)

    if next_state == OrderStates.PENDING_PROJECT:
        order.state = OrderStates.PENDING_PROJECT
        order.save(update_fields=["state"])
        return "pending_project"

    if next_state == OrderStates.PENDING_PROVIDER:
        order.state = OrderStates.PENDING_PROVIDER
        order.save(update_fields=["state"])
        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_pending_order.delay(order.uuid)
        )
        return "pending_provider"

    if next_state == OrderStates.PENDING_START_DATE:
        order.state = OrderStates.PENDING_START_DATE
        order.save(update_fields=["state"])
        logger.info(
            "Order %s (%s) is pending start date %s.",
            order,
            order.id,
            order.start_date,
        )
        return "pending_start_date"

    order.set_state_executing()
    order.save(update_fields=["state"])
    logger.info(
        "Processing order %s (%s) after consumer approval, resource %s",
        order,
        order.id,
        order.resource,
    )
    orders_tasks.process_order_on_commit(order, reviewer)
    return "executing"


def try_apply_auto_approval(order_pk: int) -> bool:
    """Lock the order and rule, re-check eligibility, transition if eligible.

    The rule is the project's or, for a project without one, the
    organization's.

    Designed to be invoked from a transaction.on_commit callback after order
    creation. Returns True if the order was auto-approved.
    """
    with transaction.atomic():
        try:
            order = (
                orders_models.Order.objects.select_for_update(of=("self",))
                .select_related("project", "project__customer", "offering", "plan")
                .get(pk=order_pk)
            )
        except orders_models.Order.DoesNotExist:
            return False

        if order.state != OrderStates.PENDING_CONSUMER:
            return False

        rule, monthly = _eligible_rule(order)
        if rule is None:
            return False

        # Re-lock the rule with select_for_update and re-check enabled. This
        # guards against deletion or toggle between the signal-fire and now.
        is_customer_rule = isinstance(rule, orders_models.CustomerOrderAutoApproval)
        rule = (
            type(rule)
            .objects.select_for_update(of=("self",))
            .select_related(
                "created_by", "customer" if is_customer_rule else "project__customer"
            )
            .filter(pk=rule.pk, enabled=True)
            .first()
        )
        if rule is None:
            return False

        # The rule was chosen before anything was locked. With it locked, ask
        # again: a project rule created meanwhile (a disabled one opts the
        # project out) replaces the organization's, and a limit lowered
        # meanwhile is the one that counts.
        current = effective_rule(order.project)
        if type(current) is not type(rule) or current.pk != rule.pk:
            return False
        if monthly > rule.monthly_cost_limit:
            return False
        # The order is approved as the rule's creator; one deleted meanwhile
        # leaves no one to approve as.
        if rule.created_by is None:
            return False

        if is_customer_rule:
            order.auto_approved_by_customer_rule = rule
        else:
            order.auto_approved_by_rule = rule
        order.auto_approved_cost_limit_snapshot = rule.monthly_cost_limit
        order.save(
            update_fields=[
                "auto_approved_by_rule",
                "auto_approved_by_customer_rule",
                "auto_approved_cost_limit_snapshot",
            ]
        )
        order.review_by_consumer(rule.created_by)
        transition_order_from_consumer_approval(order, rule.created_by)
        return True
