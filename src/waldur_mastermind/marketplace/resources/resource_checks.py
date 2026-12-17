"""Rules a ``Resource`` must keep.

``resources.services`` calls these inside its lock and transaction; a
serializer or a view's ``*_validators`` may call them too, for an early
refusal, but never as the only guard. A function here checks (``check_*``,
raises ``ValidationError``) or cleans (``clean_*``, returns the normalised
value); it never saves a row, calls a state transition, publishes an event or
registers an ``on_commit`` callback. Rules of one term of the glossary keep
their own module (``resources.limits``, ``orders.unique_options``), which these
call.
"""

from __future__ import annotations

import datetime
import re
from collections import defaultdict

from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from waldur_core.core import exceptions as core_exceptions
from waldur_core.core.permissions import has_staff_access
from waldur_core.core.validators import is_potentially_dangerous_regex
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.limits import (
    add_limit_values,
    apply_derived_limits,
    derived_limit_inputs,
    increase_only_components,
    validate_limit_increase_only,
)
from waldur_mastermind.marketplace.catalog.options import derived_limits
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import OfferingStates, ResourceStates
from waldur_mastermind.marketplace.option_registry import OptionSchema
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import queries as order_queries
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.utils import parse_date


def check_operations_allowed(resource: resources_models.Resource) -> None:
    """Refuse any change to a resource of an unavailable offering."""
    if resource.offering.state == OfferingStates.UNAVAILABLE:
        raise ValidationError(_("Offering is unavailable."))


def check_terminate_state(resource: resources_models.Resource) -> None:
    """Allow terminate on OK/ERRED resources and on TERMINATING with pending approval."""
    if resource.state in (ResourceStates.OK, ResourceStates.ERRED):
        return
    if (
        resource.state == ResourceStates.TERMINATING
        and orders_utils.get_pending_consumer_terminate_order(resource)
    ):
        return

    states_names = dict(ResourceStates.CHOICES)
    ok_or_erred = ", ".join(
        str(states_names[state]) for state in (ResourceStates.OK, ResourceStates.ERRED)
    )
    terminating_pending = str(states_names[ResourceStates.TERMINATING])
    raise core_exceptions.IncorrectStateException(
        _(
            "Valid states for operation: %(ok_or_erred)s, or %(terminating)s "
            "when a termination order is pending consumer approval."
        )
        % {"ok_or_erred": ok_or_erred, "terminating": terminating_pending}
    )


def check_pending_termination(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    pending_order: orders_models.Order,
) -> None:
    """Raise unless ``actor`` may confirm ``pending_order``, the termination
    of ``resource`` waiting for consumer approval.

    Confirming approves the pending order, so the caller is checked as
    ``approve_by_consumer`` checks it.
    """
    if not orders_permissions.user_can_approve_order_as_consumer(
        actor.request, pending_order
    ):
        raise ValidationError(_("Pending order for resource already exists."))
    check_operations_allowed(resource)
    structure_utils.check_customer_blocked_or_archived(pending_order.project.customer)


def clean_end_date(
    offering: catalog_models.Offering,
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

    options = LifecyclePluginOptions.of(offering)

    is_required = options.is_resource_termination_date_required
    max_offset = options.max_resource_termination_offset_in_days
    default_offset = options.default_resource_termination_offset_in_days

    latest_date = parse_date(options.latest_date_for_resource_termination)
    today = timezone.localdate()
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


def clean_end_date_for_resource(resource: resources_models.Resource, end_date):
    """Validate a requested end date against the resource and its offering.

    Wraps clean_end_date with the arguments derived from the resource, so the
    request path and the approval path apply identical rules. Termination
    offsets are measured from the creation order's start date when provisioning
    was delayed, same as at order creation time.
    """
    if not end_date:
        raise serializers.ValidationError({"end_date": _("End date is required.")})

    creation_order = resource.creation_order
    return clean_end_date(
        offering=resource.offering,
        created_date=timezone.localdate(resource.created),
        end_date=end_date,
        start_date=creation_order.start_date if creation_order else None,
        project_end_date=resource.project.end_date if resource.project else None,
    )


def check_resource_is_prepaid(resource):
    if not resource.offering.components.filter(is_prepaid=True).exists():
        raise ValidationError(_("This action is only available for prepaid resources."))


def check_end_date_change_for_prepaid(resource, request):
    """For prepaid resources, only staff can manually change the end date."""
    if resource.offering.components.filter(
        is_prepaid=True
    ).exists() and not has_staff_access(request):
        raise ValidationError(
            _(
                "Only staff can manually change the termination date of a prepaid resource. "
                "Use the renewal action to extend the subscription period."
            )
        )


def check_backend_id_format(backend_id, offering):
    """Check backend_id against the offering's format regex. Raises ValidationError if invalid."""
    rules = offering.backend_id_rules or {}
    fmt = rules.get("format", {})
    regex = fmt.get("regex")
    if not regex:
        return

    if is_potentially_dangerous_regex(regex):
        # Skip validation for dangerous patterns
        return

    try:
        if not re.fullmatch(regex, backend_id):
            description = fmt.get("description", f"Must match pattern: {regex}")
            raise rf_exceptions.ValidationError(
                {"backend_id": f"Invalid format. {description}"}
            )
    except re.error:
        # Skip validation for invalid patterns
        return


def check_backend_id_unique(backend_id, offering, exclude_resource=None):
    """Check backend_id uniqueness per the offering's scope config. Raises ValidationError if not unique."""
    rules = offering.backend_id_rules or {}
    uniq = rules.get("uniqueness", {})
    scope = uniq.get("scope")
    if not scope:
        return

    include_terminated = uniq.get("include_terminated", True)

    queryset = resources_models.Resource.objects.filter(backend_id=backend_id)

    if not include_terminated:
        queryset = queryset.exclude(state=ResourceStates.TERMINATED)

    if scope == "offering":
        queryset = queryset.filter(offering=offering)
    elif scope == "offering_group":
        if offering.backend_id:
            queryset = queryset.filter(offering__backend_id=offering.backend_id)
        else:
            queryset = queryset.filter(offering=offering)
    elif scope == "service_provider":
        queryset = queryset.filter(offering__customer=offering.customer)
    elif scope == "service_provider_category":
        queryset = queryset.filter(
            offering__customer=offering.customer,
            offering__category=offering.category,
        )
    else:
        return

    if exclude_resource is not None:
        queryset = queryset.exclude(pk=exclude_resource.pk)

    if queryset.exists():
        raise rf_exceptions.ValidationError(
            {"backend_id": "This backend_id is already in use."}
        )


def check_backend_id(backend_id, offering, exclude_resource=None):
    """Run all backend_id validations. Skips if backend_id is empty."""
    if not backend_id:
        return
    check_backend_id_format(backend_id, offering)
    check_backend_id_unique(backend_id, offering, exclude_resource=exclude_resource)


def check_requested_limit_increase_only(resource, limits):
    """``validate_limit_increase_only`` for limits that have not been through
    ``validate_limits`` yet, such as a limit change request's: checked on the
    limits the server would derive from them, as an order would be."""
    limits = apply_derived_limits(
        limits or {},
        resource.offering,
        derived_limit_inputs(resource),
        plan=resource.plan,
        fallback=resource.limits,
    )
    validate_limit_increase_only(resource, limits)


def check_unique_option_changes(resource, values):
    """Refuse ``values`` among the resource's options that another resource
    of the offering already holds.

    Only values that change are checked, as at provider approval: a client may
    send the whole option set, and a value the resource already holds, even
    one it shares with another resource from before the option was made
    unique, must not block the change.
    """
    current = resource.options or {}
    orders_unique_options.validate_unique_options(
        resource.offering,
        OptionSchema.of_resource(resource.offering).options,
        {key: value for key, value in values.items() if current.get(key) != value},
        "options",
        exclude_resource=resource,
    )


def check_reallocation(
    source_resource,
    limits_to_reallocate,
    targets,
    target_resources,
    may_lower_increase_only=False,
):
    """
    Validate reallocation of resource limits from source to target resources.

    ``target_resources`` maps the UUIDs of the targets the caller may see to
    those resources, already authorized; any other UUID in ``targets`` is
    reported as missing, whether or not a resource has it.
    ``may_lower_increase_only`` lets the caller take capacity from a component
    whose limit may otherwise only grow (see validate_limit_increase_only).
    """

    if not limits_to_reallocate or not targets:
        error_validation("Limits to reallocate and targets cannot be empty.")

    source_limits = check_reallocation_source(source_resource)

    derived = derived_limits.derived_components(
        OptionSchema.of_order(source_resource.offering).options
    )
    increase_only = (
        set()
        if may_lower_increase_only
        else set(increase_only_components(source_resource))
    )
    for component, value in limits_to_reallocate.items():
        if component in increase_only:
            # Moving capacity away lowers the source's limit, which its
            # provider allows only to grow.
            error_validation(
                "The limit of %(component)s can only be increased and cannot "
                "be reallocated to other resources.",
                component=component,
            )
        if component in derived:
            # The server sets it from the resource's order options; moving it
            # would be undone on the target's next limit change.
            error_validation(
                "The limit of %(component)s is calculated from the order form "
                "and cannot be reallocated.",
                component=component,
            )
        check_reallocation_component(component, value, source_limits)

    target_resource_uuids = [target["resource_uuid"] for target in targets]

    if source_resource.uuid in target_resource_uuids:
        error_validation("Source resource cannot be a target resource.")

    for target_resource in target_resources.values():
        if target_resource.offering != source_resource.offering:
            error_validation(
                "Target resource %(name)s must be from the same offering as the source resource.",
                name=target_resource.name,
            )
        if target_resource.state != ResourceStates.OK:
            error_validation(
                "Target resource %(name)s must be in OK state.",
                name=target_resource.name,
            )

        if order_queries.has_pending_order(target_resource):
            error_validation(
                "Target resource %(name)s has pending orders.",
                name=target_resource.name,
            )
    found_uuids = set(target_resources)
    missing_uuids = set(target_resource_uuids) - found_uuids
    if missing_uuids:
        error_validation(
            "Target resources with UUIDs %(uuids)s do not exist.",
            uuids=", ".join(str(uuid) for uuid in missing_uuids),
        )

    total_allocated = defaultdict(int)

    for target_data in targets:
        target_uuid = target_data["resource_uuid"]
        target_resource = target_resources.get(target_uuid)
        if not target_resource:
            error_validation(
                "Target resource with UUID %(uuid)s not found.",
                uuid=target_uuid,
            )
        check_reallocation_target(
            target_data, target_resource, source_limits, total_allocated
        )

    # Validate total allocated matches what's being reallocated
    for component, total_to_reallocate in limits_to_reallocate.items():
        total_allocated_for_component = total_allocated.get(component, 0)
        if total_allocated_for_component > total_to_reallocate:
            error_validation(
                "Total allocated %(total)s for component %(component)s "
                "exceeds reallocated amount %(reallocated)s.",
                total=total_allocated_for_component,
                component=component,
                reallocated=total_to_reallocate,
            )
        if total_allocated_for_component < total_to_reallocate:
            error_validation(
                "Total allocated %(total)s for component %(component)s "
                "is less than reallocated amount %(reallocated)s. "
                "All allocated limits must sum to the reallocated amount.",
                total=total_allocated_for_component,
                component=component,
                reallocated=total_to_reallocate,
            )


def check_reallocation_source(source_resource):
    if source_resource.state != ResourceStates.OK:
        error_validation("Source resource must be in OK state to reallocate limits.")

    if order_queries.has_pending_order(source_resource):
        error_validation(
            "Source resource has pending orders. Cannot reallocate limits."
        )

    if not source_resource.limits:
        error_validation("Source resource has no limits to reallocate.")

    source_limits = source_resource.limits
    validate_limits(source_limits, source_resource.offering, source_resource)
    return source_limits


def check_reallocation_component(component, value, source_limits):
    if component not in source_limits:
        error_validation(
            "Component %(component)s is not present in source resource limits.",
            component=component,
        )

    if value <= 0:
        error_validation(
            "Reallocated limit for %(component)s must be positive.",
            component=component,
        )

    available = source_limits.get(component, 0)

    if value > available:
        error_validation(
            "Cannot reallocate %(value)s of %(component)s. "
            "Source resource only has %(available)s available.",
            value=value,
            component=component,
            available=available,
        )


def check_reallocation_target(
    target_data, target_resource, source_limits, total_allocated
):
    target_uuid = target_data["resource_uuid"]
    allocated_limits = target_data.get("allocated_limits", {})

    if not allocated_limits:
        error_validation(
            "Target resource %(uuid)s has no allocated limits specified.",
            uuid=target_uuid,
        )

    target_limits = target_resource.limits or {}
    validate_limits(target_limits, target_resource.offering, target_resource)

    if set(target_limits.keys()) != set(source_limits.keys()):
        error_validation(
            "Target resource %(name)s must have the same components as the source resource.",
            name=target_resource.name,
        )

    for component, allocated_value in allocated_limits.items():
        if allocated_value <= 0:
            error_validation(
                "Allocated limit for %(component)s in target %(name)s must be positive.",
                component=component,
                name=target_resource.name,
            )

        new_target_limits = target_limits.copy()
        new_target_limits[component] = add_limit_values(
            target_limits.get(component, 0), allocated_value
        )

        try:
            validate_limits(
                new_target_limits, target_resource.offering, target_resource
            )
        except serializers.ValidationError as e:
            error_validation(
                "Target resource %(name)s cannot accept allocated limits for %(component)s: %(error)s",
                name=target_resource.name,
                component=component,
                error=str(e),
            )

        total_allocated[component] = add_limit_values(
            total_allocated[component], allocated_value
        )


def error_validation(message, **params):
    raise serializers.ValidationError(_(message) % params)
