"""Whether an offering, a plan and a set of limits could still be ordered.

Features that prepare orders ahead of time — proposal allocation, infosystem
estimates — check here what the order endpoint would refuse: the offering no
longer takes orders, its provider is blocked, the plan is archived, or the
limits do not fit the offering's components.
"""

import decimal

from django.utils.translation import gettext_lazy
from rest_framework import serializers

from waldur_mastermind.marketplace import utils as marketplace_utils
from waldur_mastermind.marketplace.enums import OfferingStates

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
        for component, value in marketplace_utils.get_components_map(
            limits or {}, offering, plan
        ):
            marketplace_utils.validate_limit_precision(value, component)
            marketplace_utils.validate_min_max_limit(value, component)
    except serializers.ValidationError as exc:
        detail = exc.detail
        if isinstance(detail, dict) and "limits" in detail:
            detail = detail["limits"]
        raise serializers.ValidationError({"limits": detail})
    except (TypeError, ValueError, decimal.InvalidOperation):
        # A value stored before limits were typed (null, "") is no amount.
        raise serializers.ValidationError(
            {"limits": gettext_lazy("Every limit must be a number.")}
        )


def order_problem(offering, plan=None, limits=None) -> str:
    """Why the marketplace would refuse an order on ``offering`` and ``plan``
    with ``limits``, or ''."""
    if offering.state not in ORDERABLE_OFFERING_STATES:
        return (
            f"The offering {offering.name} is "
            f"{offering.get_state_display().lower()} and takes no orders."
        )
    customer = offering.customer
    if customer is not None and (customer.blocked or customer.archived):
        return f"The provider of {offering.name}, {customer.name}, is blocked."
    if plan is not None and plan.archived:
        return f"The plan {plan.name} of {offering.name} is archived."
    if limits is not None:
        try:
            validate_orderable_limits(limits, offering, plan)
        except serializers.ValidationError as error:
            return f"{offering.name} does not accept the limits: {error_text(error)}"
    return ""
