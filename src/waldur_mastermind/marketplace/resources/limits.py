"""The limits a resource may set within what is allocated to it: amounts
against its quotas and what its project and organization still have free."""

import decimal
import math

from django.db.models import (
    Sum,
)
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_core.core import utils as core_utils
from waldur_mastermind.common.utils import mb_to_gb
from waldur_mastermind.marketplace import (
    plugins,
)
from waldur_mastermind.marketplace.catalog.limits import (
    apply_derived_limits,
    derived_limit_inputs,
    get_components_map,
    validate_limit_precision,
    validate_min_max_limit,
)
from waldur_mastermind.marketplace.enums import (
    LimitPeriods,
)
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.shared.fields import (
    narrow_limit_value,
)
from waldur_mastermind.marketplace.usage import models as usage_models


def validate_limit_amount(value, component):
    if not component.limit_amount:
        return

    # `current` is summed from ComponentQuota.limit and limit_amount is a
    # Decimal column, but the requested value comes out of a JSONField as int
    # or float. Adding a float to a Decimal raises TypeError, which surfaced as
    # a bare HTTP 500. Coerce via str() so 0.1 becomes Decimal("0.1") rather
    # than its binary expansion.
    value = decimal.Decimal(str(value))

    if component.limit_period == LimitPeriods.MONTH:
        current = (
            (
                usage_models.ComponentQuota.objects.filter(
                    component=component,
                    modified__year=timezone.now().year,
                    modified__month=timezone.now().month,
                )
                .exclude(limit=-1)
                .aggregate(sum=Sum("limit"))["sum"]
            )
            or 0
        )
        if current + value > component.limit_amount:
            raise serializers.ValidationError(
                _("Monthly limit exceeds threshold %s.") % component.limit_amount
            )

    elif component.limit_period == LimitPeriods.QUARTERLY:
        quarter_start = core_utils.get_current_quarter_start()
        quarter_end = core_utils.get_current_quarter_end()
        current = (
            (
                usage_models.ComponentQuota.objects.filter(
                    component=component,
                    modified__gte=quarter_start,
                    modified__lte=quarter_end,
                )
                .exclude(limit=-1)
                .aggregate(sum=Sum("limit"))["sum"]
            )
            or 0
        )
        if current + value > component.limit_amount:
            raise serializers.ValidationError(
                _("Quarterly limit exceeds threshold %s.") % component.limit_amount
            )

    elif component.limit_period == LimitPeriods.ANNUAL:
        current = (
            (
                usage_models.ComponentQuota.objects.filter(
                    component=component,
                    modified__year=timezone.now().year,
                )
                .exclude(limit=-1)
                .aggregate(sum=Sum("limit"))["sum"]
            )
            or 0
        )
        if current + value > component.limit_amount:
            raise serializers.ValidationError(
                _("Annual limit exceeds threshold %s.") % component.limit_amount
            )

    elif component.limit_period == LimitPeriods.TOTAL:
        current = (
            (
                usage_models.ComponentQuota.objects.filter(
                    component=component,
                )
                .exclude(limit=-1)
                .aggregate(sum=Sum("limit"))["sum"]
            )
            or 0
        )
        if current + value > component.limit_amount:
            raise serializers.ValidationError(
                _("Total limit exceeds threshold %s.") % component.limit_amount
            )


def get_allocated_limit_total(component, resource=None):
    """Sum of ``component``'s limit over the offering's other resources.

    ``resource`` is the one being changed, so its own stored limit is left out
    of the total the new value is weighed against.
    """
    all_offering_resources = resources_models.Resource.objects.filter(
        offering=component.offering
    ).exclude(limits={})

    if resource:
        all_offering_resources = all_offering_resources.exclude(id=resource.id)

    # max_available_limit is a Decimal column while the limits it is compared
    # against come out of a JSONField as int or float. Comparing the two is
    # fine, but subtracting is a TypeError, so the running total is carried as
    # Decimal from the start.
    return sum(
        (
            decimal.Decimal(str(item["limits"].get(component.type, 0)))
            for item in all_offering_resources.values("limits")
        ),
        decimal.Decimal(0),
    )


def validate_maximum_available_limit(value, component, resource=None):
    if not component.max_available_limit:
        return

    current_total_limits = get_allocated_limit_total(component, resource)

    if (
        current_total_limits + decimal.Decimal(str(value))
        >= component.max_available_limit
    ):
        error_message = "Requested %s cannot be provisioned due to offering safety limit. You can allocate up to %s of %s."
        if component.type == "cores":
            value = component.max_available_limit - current_total_limits - 1
        else:
            value = math.floor(
                mb_to_gb(component.max_available_limit - current_total_limits)
            )

        raise serializers.ValidationError(
            _(error_message)
            % (
                component.type,
                value,
                component.type,
            )
        )


def clamp_limit_value(value, component, resource=None, stored_value=None):
    """Narrow a limit to the nearest value the component accepts.

    ``validate_limits`` rejects a limit outside the component's bounds, which
    is the right answer when a person is ordering: the request stops and they
    correct it. The site agent has no such recourse — it has no error handling
    for a ``set_limits`` 4xx and marks the resource as ERRED — so that route
    narrows the value instead and logs the divergence, which is the signal that
    the agent's limit reporting needs fixing.

    ``stored_value`` is the limit the resource already holds. A clamp may
    refuse the request, wholly or in part, but never moves the limit against
    the direction the request asked for, so the result always lies between the
    stored limit and the requested one.

    Returns a ``(value, reason)`` pair. ``reason`` is None when the value was
    already acceptable, otherwise it names the bound that moved it. A None
    value means the component's own configuration leaves nothing to narrow to,
    so the caller keeps whatever it had.
    """
    places = component.limit_decimal_places or 0
    step = decimal.Decimal(1).scaleb(-places)

    def truncate(amount):
        # ROUND_FLOOR rather than ROUND_DOWN: the latter rounds toward zero, so
        # it would raise a negative limit instead of narrowing it.
        return amount.quantize(step, rounding=decimal.ROUND_FLOOR)

    try:
        amount = decimal.Decimal(str(value))
        truncated = truncate(amount)
    except (decimal.InvalidOperation, ValueError, TypeError):
        # Not a number, or more digits than the decimal context can hold.
        # Nothing legitimate reaches this and there is no nearest value to
        # narrow it to.
        return None, "precision"

    reason = None
    raw = amount

    if truncated != amount:
        amount = truncated
        reason = "precision"

    requested = amount

    stored = None
    if stored_value is not None:
        try:
            # Left as stored, not truncated: it is the direction boundary, not
            # a value being proposed. A limit written before this route checked
            # precision may be finer than the component accepts, and truncating
            # it here would turn "refuse the request" into "shave the existing
            # allocation".
            stored = decimal.Decimal(str(stored_value))
        except (decimal.InvalidOperation, ValueError, TypeError):
            stored = None

    # max_value keeps the truthiness test validate_min_max_limit uses: 0 in
    # that column means "no maximum".
    if component.max_value and amount > component.max_value:
        amount = truncate(decimal.Decimal(component.max_value))
        reason = "max_value"

    if component.min_value is not None and amount < component.min_value:
        # The bound is rounded up, since truncating it would land back below
        # the minimum it is meant to enforce.
        amount = decimal.Decimal(component.min_value).quantize(
            step, rounding=decimal.ROUND_CEILING
        )
        reason = "min_value"
        if component.max_value and amount > component.max_value:
            return None, reason

    # The offering-wide cap bounds the total the offering hands out, and a
    # value at or below the stored limit adds nothing to that total. Weighing a
    # shrink against it would refuse to let an allocation that already exceeds
    # a lowered cap give anything back, and keep billing for capacity the
    # backend has released.
    if component.max_available_limit and (stored is None or amount > stored):
        remaining = component.max_available_limit - get_allocated_limit_total(
            component, resource
        )
        # The offering-wide cap is exclusive (validate_maximum_available_limit
        # rejects a total that merely reaches it), so the ceiling is the
        # largest step strictly below what is left.
        ceiling = truncate(remaining)
        if ceiling == remaining:
            ceiling -= step
        if amount > ceiling:
            if ceiling < 0 or (
                component.min_value is not None and ceiling < component.min_value
            ):
                return None, "max_available_limit"
            amount = ceiling
            reason = "max_available_limit"

    if stored is not None:
        # A bound may refuse what the request asks for, but it may not reverse
        # it. A provider can lower a maximum or raise a minimum long after the
        # resource was allocated, and the agent then reports a value moving the
        # other way; clamping to the bound there would resize a working
        # resource — and bill the customer for it — in the opposite direction
        # from the one anybody asked for. Keeping the result between the stored
        # limit and the requested one means the worst outcome is a refused
        # request, with the resource holding on to what it had. The
        # offering-wide ceiling relies on this too: growth is capped, while an
        # allocation that already exceeds what is left is not taken away.
        if requested < stored < raw:
            # Truncation alone carried a growth request below the stored
            # limit, so the interval below would accept a shrink. The request
            # asks for a step the component does not have: refuse it.
            amount = stored
        else:
            low, high = min(stored, requested), max(stored, requested)
            if amount < low:
                amount = low
            elif amount > high:
                amount = high

    if reason is None:
        return value, None

    return narrow_limit_value(amount), reason


def validate_limits(
    limits,
    offering,
    resource=None,
    is_creation=False,
    plan=None,
    attributes=None,
    fallback=None,
):
    """Validate requested limits and return them with derived limits applied.

    Every change to a resource's limits passes through here, so this is where
    the server sets the limits it derives from order options: a derived limit
    sent by the client is replaced, one left out is put back, and a sum is
    recalculated when a component it adds up changes. Callers must use the
    returned limits.

    @param limits Maximum/Minimum limit-based components values and maximum available limit
    @param offering The offering being created
    @param resource Passing the resource if the limits of the resource are being updated.
    @param is_creation If True, skip the can_update_limits check (it only applies to updates).
    @param plan The plan the limits are requested under; decides which components take limits.
    @param attributes The order options that derived limits are calculated
        from, when the caller holds them (creating, editing or approving an
        order). Omitted for a change to an existing resource, whose own
        options are used; there a derived limit that cannot be calculated
        keeps its current value.
    @param fallback With ``attributes``: values to keep for derived limits that
        cannot be calculated from them.
    """
    if not is_creation and not plugins.manager.can_update_limits(offering.type):
        raise serializers.ValidationError(
            {"limits": _("Limits update is not supported for this resource.")}
        )

    if plan is None and resource is not None:
        plan = resource.plan

    if attributes is not None:
        limits = apply_derived_limits(
            limits, offering, attributes, plan=plan, fallback=fallback
        )
    elif resource is not None:
        limits = apply_derived_limits(
            limits,
            offering,
            derived_limit_inputs(resource),
            plan=plan,
            fallback=resource.limits,
        )

    limits_validator = plugins.manager.get_limits_validator(offering.type)
    if limits_validator:
        limits_validator(limits)

    for component, value in get_components_map(limits, offering, plan):
        validate_limit_precision(value, component)

        validate_min_max_limit(value, component)

        validate_limit_amount(value, component)

        validate_maximum_available_limit(value, component, resource)

    return limits
