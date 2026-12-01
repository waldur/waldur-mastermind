import datetime
import decimal
import logging
import math
from enum import Enum
from functools import lru_cache
from typing import cast
from urllib.parse import urlparse

from django.db.models import (
    Sum,
)
from django.urls import get_resolver
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers

from waldur_core.core import utils as core_utils
from waldur_mastermind.common.utils import mb_to_gb
from waldur_mastermind.marketplace import (
    billing_mode,
)
from waldur_mastermind.marketplace.catalog.options import derived_limits
from waldur_mastermind.marketplace.enums import (
    LimitPeriods,
)
from waldur_mastermind.marketplace.shared.fields import (  # noqa: F401
    narrow_limit_value,
)

from . import models, plugins

logger = logging.getLogger(__name__)


class UsernameGenerationPolicy(Enum):
    SERVICE_PROVIDER = (
        "service_provider"  # SP should manually submit username for the offering users
    )
    # Usernames are <prefix><posix uid>, e.g. "anonym_9001", or a per-offering
    # counter ("anonym_00001") when no POSIX UID resolves. The prefix comes from
    # the "username_anonymized_prefix" account setting (offering, else provider).
    ANONYMIZED = "anonymized"
    FULL_NAME = "full_name"  # Usernames are constructed using first and last name of users with numerical suffix, e.g. "john_doe_01"
    WALDUR_USERNAME = "waldur_username"  # Using username field of User model
    FREEIPA = "freeipa"  # Using username field of waldur_freeipa.Profile model
    IDENTITY_CLAIM = "identity_claim"  # Using username from external IDP system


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
                models.ComponentQuota.objects.filter(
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
                models.ComponentQuota.objects.filter(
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
                models.ComponentQuota.objects.filter(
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
                models.ComponentQuota.objects.filter(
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
    all_offering_resources = models.Resource.objects.filter(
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


def get_components_map(limits, offering: models.Offering, plan=None):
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


def parse_date(date_str: str | int | None) -> datetime.date | None:
    if not isinstance(date_str, str):
        return None
    try:
        return datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except (TypeError, ValueError):
        raise serializers.ValidationError(
            {"end_date": _("Invalid date format. Use YYYY-MM-DD.")}
        )


def validate_end_date(
    offering: models.Offering,
    created_date: datetime.date,
    end_date: datetime.date | None = None,
    *,
    start_date: datetime.date | None = None,
    project_end_date: datetime.date | None = None,
) -> None | datetime.date:
    """
    Validate or compute the resource end date based on plugin options.

    Offset base is order ``start_date`` when it is later than ``created_date``
    (delayed provisioning), otherwise ``created_date``. Max and default
    dates are also capped by ``latest_date_for_resource_termination`` and
    ``project_end_date`` when set.

    Raises ValidationError if constraints are violated or configuration is invalid.
    """

    options = cast(dict[str, int | str | None], offering.plugin_options)

    is_required = options.get("is_resource_termination_date_required")
    max_offset = options.get("max_resource_termination_offset_in_days")
    default_offset = options.get("default_resource_termination_offset_in_days")

    latest_date = parse_date(options.get("latest_date_for_resource_termination"))
    today = timezone.now().date()
    offset_base = (
        start_date if start_date and start_date > created_date else created_date
    )

    if end_date:
        if end_date < today:
            raise serializers.ValidationError(
                {"end_date": _("Cannot be earlier than the current date.")}
            )

        if start_date and end_date < start_date:
            raise serializers.ValidationError(
                {"end_date": _("End date cannot be earlier than the start date.")}
            )

        if latest_date and end_date > latest_date:
            raise serializers.ValidationError(
                {"end_date": _("End date exceeds global termination limit.")}
            )
        if project_end_date and end_date > project_end_date:
            raise serializers.ValidationError(
                {
                    "end_date": _(
                        "End date cannot be later than the project end date (%(project_end_date)s)."
                    )
                    % {"project_end_date": project_end_date}
                }
            )
        if isinstance(max_offset, int):
            if end_date > offset_base + datetime.timedelta(days=max_offset):
                raise serializers.ValidationError(
                    {"end_date": _("End date exceeds maximum allowed offset.")}
                )
        return end_date

    if not is_required:
        return

    if not isinstance(default_offset, int):
        raise serializers.ValidationError(
            {"end_date": _("Missing default termination offset configuration.")}
        )

    termination_date = offset_base + datetime.timedelta(days=default_offset)
    caps = [d for d in (latest_date, project_end_date) if d]
    return min([termination_date, *caps]) if caps else termination_date


def get_viewset_from_basename(basename):
    """
    Resolve a router basename to its viewset class
    """
    resolver = get_resolver()

    # DRF router creates URLs with basename + action suffix
    # We'll look for the list action
    url_name = f"{basename}-list"

    # Get the URL pattern
    for pattern in resolver.url_patterns:
        if hasattr(pattern, "name") and pattern.name == url_name:
            return pattern.callback.cls

    # If not found directly, search in included patterns
    for pattern in resolver.url_patterns:
        if hasattr(pattern, "url_patterns"):
            for sub_pattern in pattern.url_patterns:
                if hasattr(sub_pattern, "name") and sub_pattern.name == url_name:
                    return sub_pattern.callback.cls

    return None


@lru_cache(maxsize=1)
def get_model_serializer(model: type):
    """
    Retrieve the serializer class associated with a model's viewset.

    This function resolves a model's URL basename to its corresponding DRF viewset
    and returns the serializer class used by that viewset.

    Args:
        model (Type): A model class that implements `get_url_name()` method,
                     which returns the DRF router basename for the model.

    Returns:
        Type[serializers.Serializer] | None: The serializer class associated with
                                             the model's viewset, or None if:
                                             - The model doesn't have get_url_name()
                                             - No viewset is registered for the basename
                                             - The viewset doesn't have serializer_class

    Example:
        >>> from waldur_openstack.models import Instance
        >>> serializer = get_model_serializer(Instance)
        >>> print(serializer)
        <class 'waldur_openstack.serializers.OpenStackInstanceSerializer'>

    Note:
        This function only retrieves the static `serializer_class` attribute.
        If the viewset uses dynamic serializer selection via `get_serializer_class()`,
        this function will return the default serializer class or None.
    """

    try:
        base_url = model.get_url_name()
        view = get_viewset_from_basename(base_url)
        return getattr(view, "serializer_class", None)
    except (AttributeError, KeyError, TypeError):
        logger.debug("Unable to resolve model serializer %s", model)
        return None


def validate_endpoint_domain(offering: models.Offering, url: str) -> None:
    """Refuse an endpoint URL outside the service provider's allowed domains.

    Applies to an offering's endpoints and to a resource's alike: HomePort sends
    a revealed API key to a resource's endpoint, so it is held to the same list.
    """
    try:
        service_provider = offering.customer.serviceprovider
    except models.ServiceProvider.DoesNotExist:
        return

    allowed_domains = service_provider.allowed_domains
    if not allowed_domains:
        return

    hostname = (urlparse(url).hostname or "").lower()
    for domain in allowed_domains:
        if hostname == domain.lower() or hostname.endswith("." + domain.lower()):
            return

    raise rf_exceptions.ValidationError(
        _(
            "Endpoint URL domain '%(hostname)s' is not in the list of allowed domains "
            "for this service provider. Allowed domains: %(domains)s."
        )
        % {
            "hostname": hostname,
            "domains": ", ".join(allowed_domains),
        }
    )
