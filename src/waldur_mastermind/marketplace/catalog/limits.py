"""The limit rules an offering sets on its components: precision, bounds,
derived limits and increase-only components."""

import decimal

from django.utils.translation import gettext_lazy as _
from rest_framework import serializers

from waldur_mastermind.marketplace import (
    billing_mode,
    plugins,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.options import derived_limits
from waldur_mastermind.marketplace.shared.fields import (
    narrow_limit_value,
)


def validate_min_max_limit(value, component):
    # min_value is nullable, so None is "unset" and 0 is a real bound: a
    # truthiness test made min_value=0 no bound at all, which left a negative
    # limit orderable. max_value deliberately keeps the truthiness test —
    # existing rows hold 0 meaning "no maximum", and the frontend agrees
    # (offerings/store/limits.ts), so tightening it here would 400 orders the
    # UI still offers. Changing that is a data-migration question of its own.
    if component.max_value and value > component.max_value:
        raise serializers.ValidationError(
            _("The limit %s value cannot be more than %s.")
            % (value, component.max_value)
        )
    if component.min_value is not None and value < component.min_value:
        raise serializers.ValidationError(
            _("The limit %s value cannot be less than %s.")
            % (value, component.min_value)
        )


def add_limit_values(*values):
    """Add limit values exactly, returning a JSON-native result.

    Limits live in JSONFields, so they arrive as int or float, and adding
    floats directly leaves binary-expansion noise: 1.1 + 0.3 is
    1.4000000000000001, which validate_limit_precision then rejects for a
    request that is arithmetically valid, and which reallocation would store as
    a limit nobody asked for. Sum in Decimal and narrow back the way
    LimitValueField does, so whole numbers stay int.
    """
    total = sum((decimal.Decimal(str(value)) for value in values), decimal.Decimal(0))
    return narrow_limit_value(total)


def validate_component_precision_is_supported(offering_type, limit_decimal_places):
    """Refuse a fractional component on a backend that cannot express one.

    Without this a provider could set a precision the plugin then truncates at
    the far end — the customer is billed for 0.1 and given 0. Plugins that map a
    limit onto an integer quota declare ``max_limit_decimal_places=0``; a plugin
    that declares nothing is uncapped, because for a backend Waldur cannot
    introspect the operator owns the decision.
    """
    if not limit_decimal_places:
        return
    cap = plugins.manager.get_max_limit_decimal_places(offering_type)
    if cap is not None and limit_decimal_places > cap:
        raise serializers.ValidationError(
            {
                "limit_decimal_places": _(
                    "Offerings of type %(type)s accept at most %(cap)s decimal "
                    "places on a component limit."
                )
                % {"type": offering_type, "cap": cap}
            }
        )


def validate_limit_precision(value, component):
    """Reject a limit finer than the component was configured to accept.

    The serializers parse a limit as a number without deciding whether one is
    allowed, because that answer belongs to the component: most backends map a
    limit onto an integer quota and would truncate a fraction silently at the
    far end. Enforcing it here covers every route into `limits` at once —
    ordering, updating, renewing, reallocating, a limit change request and a
    proposal resource template.
    """
    places = component.limit_decimal_places or 0
    exponent = decimal.Decimal(1).scaleb(-places)
    amount = decimal.Decimal(str(value))
    try:
        truncated = amount.quantize(exponent, rounding=decimal.ROUND_DOWN)
    except decimal.InvalidOperation:
        # More digits than the decimal context can hold. Nothing legitimate
        # reaches this, and letting it through would be an uncaught 500.
        raise serializers.ValidationError(
            _("The limit %s value is out of range.") % value
        )
    if amount != truncated:
        if places == 0:
            message = _("The limit %s value must be a whole number.") % value
        else:
            message = _(
                "The limit %(value)s value cannot have more than "
                "%(places)s decimal places."
            ) % {"value": value, "places": places}
        raise serializers.ValidationError(message)


def get_components_map(limits, offering: catalog_models.Offering, plan=None):
    """Pair each limit key with the component it belongs to.

    Only components whose quantity is a user-requested limit under ``plan``
    (or under the stored component types when no plan is given) are valid
    keys; anything else is rejected.
    """
    components_map = (
        billing_mode.resolve_plan(plan).limit_components
        if plan is not None
        else billing_mode.resolve_offering(offering).limit_components
    )

    invalid_types = set(limits.keys()) - set(components_map)
    if invalid_types:
        raise serializers.ValidationError(
            {"limits": _("Invalid types: %s") % ", ".join(sorted(invalid_types))}
        )

    result = []
    for key, value in limits.items():
        component = components_map.get(key)
        if component:
            result.append((component, value))
    return result


def derived_limit_inputs(resource, new_options=None):
    """The inputs a resource's derived limits are calculated from.

    Ordered values live in the resource's attributes; a paired
    ``component_formula`` resource option holds the value as changed since,
    and wins, and ``new_options`` -- an order's option changes -- win over
    both. Other resource options never do, even with the same name: they can
    be edited without an order.
    """
    offering = resource.offering
    paired = derived_limits.paired_resource_options(
        offering.resource_options, (offering.options or {}).get("options")
    )
    inputs = dict(resource.attributes or {})
    for options in (resource.options or {}, new_options or {}):
        inputs.update({name: options[name] for name in paired if name in options})
    return inputs


def changed_derived_inputs(resource, new_options):
    """Names of the formula inputs that ``new_options`` would change on ``resource``."""
    offering = resource.offering
    paired = derived_limits.paired_resource_options(
        offering.resource_options, (offering.options or {}).get("options")
    )
    current = derived_limit_inputs(resource)
    return {
        name
        for name in paired
        if name in (new_options or {})
        and str(new_options[name]) != str(current.get(name))
    }


def apply_derived_limits(limits, offering, attributes, plan=None, fallback=None):
    """Return ``limits`` with the offering's derived limits set by the server.

    Derived limits come from ``component_formula`` and ``component_sum`` order
    options (see ``derived_limits``). ``attributes`` holds the formula inputs;
    ``fallback`` is what to keep for a derived limit that cannot be calculated,
    normally the resource's current limits.
    """
    options = (offering.options or {}).get("options")
    if not derived_limits.derived_components(options):
        return limits
    components = (
        billing_mode.resolve_plan(plan)
        if plan is not None
        else billing_mode.resolve_offering(offering)
    ).limit_components
    return derived_limits.compute_derived_limits(
        options, attributes, limits, components, fallback=fallback
    )


def _increase_only_limit_value(value):
    """A limit as an exact number for comparison, or None if it is not one.

    A checkbox component may hold a boolean and a legacy limit a string; one
    that is not a number cannot be compared, and is left to validate_limits.
    """
    if isinstance(value, bool):
        return decimal.Decimal(int(value))
    try:
        number = decimal.Decimal(str(value))
    except (decimal.InvalidOperation, TypeError, ValueError):
        return None
    return number if number.is_finite() else None


def increase_only_components(resource, plan=None):
    """The components of ``resource`` taking a limit that may only grow.

    Under ``plan`` when given, as for a plan switch, else under the
    resource's own plan.
    """
    resolved = (
        billing_mode.resolve_plan(plan)
        if plan is not None
        else billing_mode.resolve_for_resource(resource)
    )
    return {
        component_type: component
        for component_type, component in resolved.limit_components.items()
        if component.limit_increase_only
    }


def validate_limit_increase_only(resource, limits, plan=None):
    """Refuse limits that lower a component its provider allows only to grow.

    Applies to the components of ``resource``'s offering with
    ``limit_increase_only`` set, and only to changes the consumer makes: the
    provider, staff, the site agent and awards must still be able to lower a
    limit, so it is not part of ``validate_limits``. Callers pass the limits
    ``validate_limits`` returned, so that a derived limit is checked on its
    calculated value. A component the resource holds no limit for has nothing
    to protect; one left out of ``limits`` would be dropped from the resource,
    and is refused as well.
    """
    current = resource.limits or {}
    if not current:
        return
    limits = limits or {}
    errors = []
    for component_type, component in sorted(
        increase_only_components(resource, plan).items()
    ):
        old_value = current.get(component_type)
        if old_value is None:
            continue
        old_number = _increase_only_limit_value(old_value)
        if old_number is None:
            continue
        new_value = limits.get(component_type)
        if new_value is None:
            errors.append(
                _(
                    "The limit of %(component)s can only be increased: it is "
                    "%(current)s now and was left out of the request; send "
                    "every limit."
                )
                % {
                    "component": component.name or component_type,
                    "current": old_value,
                }
            )
            continue
        new_number = _increase_only_limit_value(new_value)
        if new_number is None:
            continue
        if new_number < old_number:
            errors.append(
                _(
                    "The limit of %(component)s can only be increased: it is "
                    "%(current)s now, and %(requested)s was requested."
                )
                % {
                    "component": component.name or component_type,
                    "current": old_value,
                    "requested": new_value,
                }
            )
    if errors:
        raise serializers.ValidationError({"limits": errors})
