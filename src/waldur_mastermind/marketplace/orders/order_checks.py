"""Rules an ``Order`` must keep.

``orders.services`` calls these inside its lock and transaction before an
``Order`` row is built, edited or approved by the provider; the order
serializers may call them too, for an early refusal, but never as the only
guard. A function here checks (``check_*``, raises ``ValidationError``) or
cleans (``clean_*``, returns the normalised value), and may read rows and lock
them (``lock_*``); it never saves a row, calls a state transition, logs an
event or registers an ``on_commit`` callback, which ``orders.services.settlement``
does. The one exception is ``check_quotas``, whose save is always rolled back.
"""

from __future__ import annotations

import copy
import dataclasses
import datetime
import enum
import logging
from typing import TYPE_CHECKING, Any, TypedDict

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.core import exceptions as django_exceptions
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError as DRFValidationError

from waldur_core.configuration import config
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import NAME_LENGTH
from waldur_core.core.permissions import has_support_access
from waldur_core.permissions import models as permission_models
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.common.exceptions import TransactionRollback
from waldur_mastermind.common.serializers import (
    get_hidden_options,
    get_submitted_secrets,
    strip_hidden_options,
    strip_non_input_options,
    validate_options,
)
from waldur_mastermind.marketplace import model_lists, plugins
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog.options import (
    derived_limits,
    k8s_sites,
    network_options,
)
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import queries as order_queries
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.orders.previews import Preview
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_references
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.usage import spending_limits as usage_spending_limits

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders.services import OrderActor

logger = logging.getLogger(__name__)


class OrderCheckSkip(enum.Flag):
    """Checks a caller of ``place_order`` has settled elsewhere."""

    NONE = 0
    AVAILABILITY = enum.auto()
    OFFERING_ACCESS = enum.auto()
    TERMS_OF_SERVICE = enum.auto()
    PROJECT_POLICY = enum.auto()
    ORDER_FORM = enum.auto()
    OFFERING_TYPE = enum.auto()
    QUOTAS = enum.auto()
    LIMIT_INCREASE_ONLY = enum.auto()

    DECIDED_ELSEWHERE = (
        AVAILABILITY
        | OFFERING_ACCESS
        | TERMS_OF_SERVICE
        | PROJECT_POLICY
        | ORDER_FORM
        | OFFERING_TYPE
        | QUOTAS
        | LIMIT_INCREASE_ONLY
    )


@dataclasses.dataclass(frozen=True)
class CheckedNewOrder:
    attributes: dict[str, Any]
    spending_limits: dict[str, Any] | None


@dataclasses.dataclass(frozen=True)
class CheckedOrderEdit:
    changes: dict[str, Any]
    secrets: dict[str, Any] | None


class PendingOrderEdit(TypedDict, total=False):
    attributes: dict[str, Any]
    limits: dict[str, Any]
    start_date: datetime.date | None


def check_prepaid_duration(
    duration_in_months: int, component: Any, field_name: str
) -> None:
    """Validate duration against a single component's min/max/step constraints."""
    min_dur = component.min_prepaid_duration
    max_dur = component.max_prepaid_duration
    step = component.prepaid_duration_step or 1

    if min_dur is not None and duration_in_months < min_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The selected duration of {d} months is less than the minimum "
                    "required duration of {min} months for component '{name}'."
                ).format(d=duration_in_months, min=min_dur, name=component.name)
            }
        )

    if max_dur is not None and duration_in_months > max_dur:
        raise serializers.ValidationError(
            {
                field_name: _(
                    "The selected duration of {d} months exceeds the maximum "
                    "allowed duration of {max} months for component '{name}'."
                ).format(d=duration_in_months, max=max_dur, name=component.name)
            }
        )

    if step > 1:
        base = min_dur or 0
        if (duration_in_months - base) % step != 0:
            raise serializers.ValidationError(
                {
                    field_name: _(
                        "The selected duration of {d} months is not valid for component '{name}'. "
                        "Valid durations start at {base} months with a step of {step} months "
                        "(e.g. {base}, {next}, ...)."
                    ).format(
                        d=duration_in_months,
                        name=component.name,
                        base=base,
                        step=step,
                        next=base + step,
                    )
                }
            )


# --------------------------------------------------------------------------
# Checks of a new resource's order
# --------------------------------------------------------------------------


def clean_new_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    plan: catalog_models.Plan | None,
    attributes: dict[str, Any],
    spending_limits: dict[str, Any] | None,
    start_date: datetime.date | None,
    accepting_terms_of_service: bool,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> CheckedNewOrder:
    """The order form values and spending limits of a new resource, checked
    against its project, offering and plan, with its release settled."""
    options = (offering.options or {}).get("options")
    if not skip & OrderCheckSkip.ORDER_FORM:
        attributes = k8s_sites.check_k8s_clusters(options, attributes, project)
        attributes = option_references.check_resource_references(
            options,
            attributes,
            project,
            provider=offering.customer,
            user=actor.user,
        )
    if not skip & OrderCheckSkip.AVAILABILITY:
        refusal = plugins.manager.get_order_refusal(offering)
        if refusal:
            raise serializers.ValidationError({"offering": refusal})
    if not skip & OrderCheckSkip.ORDER_FORM:
        _check_resource_name(attributes)
    if not skip & OrderCheckSkip.TERMS_OF_SERVICE:
        _check_terms_of_service(actor, offering, accepting_terms_of_service)
    if not skip & OrderCheckSkip.AVAILABILITY and project.is_removed:
        raise serializers.ValidationError(
            _("Cannot create orders for terminated projects.")
        )
    if not skip & OrderCheckSkip.PROJECT_POLICY:
        _check_project_policy(project, offering, attributes)
    if not skip & OrderCheckSkip.ORDER_FORM:
        if offering.shared and not plan:
            raise serializers.ValidationError(
                {"plan": _("Plan is required when creating resources.")}
            )
        try:
            spending_limits = usage_spending_limits.validate_resource_limits(
                spending_limits, offering, plan
            )
        except serializers.ValidationError as error:
            raise serializers.ValidationError({"spending_limits": error.detail})
        prepaid_components = offering.components.filter(is_prepaid=True)
        if prepaid_components.exists():
            _check_prepaid_term(attributes, prepaid_components, start_date)
        _check_start_date(project, offering, start_date)
    check_unique_order_values(offering, attributes)
    # A caller that settled the order form elsewhere may leave the release out.
    release_version = catalog_releases.release_of(attributes)
    if release_version or not skip & OrderCheckSkip.ORDER_FORM:
        attributes = catalog_releases.with_new_order_release(offering, attributes)
    return CheckedNewOrder(attributes, spending_limits)


def offering_requires_start_date(offering: catalog_models.Offering) -> bool:
    """Orders for new resources of the offering must carry a start date."""
    return bool(
        config.ENABLE_ORDER_START_DATE
        and (offering.plugin_options or {}).get("is_order_start_date_required")
    )


def _check_resource_name(attributes: dict[str, Any]) -> None:
    name = attributes.get("name") or ""
    if len(name) > NAME_LENGTH:
        raise serializers.ValidationError(
            {
                "attributes.name": _(
                    "Name is too long. Maximum number of symbols is %s"
                )
                % NAME_LENGTH
            }
        )


def _check_terms_of_service(
    actor: OrderActor,
    offering: catalog_models.Offering,
    accepting_terms_of_service: bool,
) -> None:
    if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
        return
    if not offering.has_terms_of_service():
        return
    if has_support_access(actor.request):
        return
    if not accepting_terms_of_service and not offering.check_user_consent(actor.user):
        raise serializers.ValidationError(
            _("Terms of service for offering '%s' have not been accepted.") % offering
        )


def _check_project_policy(
    project: structure_models.Project,
    offering: catalog_models.Offering,
    attributes: dict[str, Any] | None = None,
) -> None:
    _check_minimal_team_count(project, offering)
    _check_required_team_role(project, offering)
    _check_maximal_resource_count(project, offering)
    if attributes is not None:
        _check_unique_resource_per_attribute(project, offering, attributes)


def _check_minimal_team_count(project, offering) -> None:
    min_count_setting = offering.plugin_options.get(
        "minimal_team_count_for_provisioning"
    )
    if not min_count_setting:
        return
    try:
        min_count = int(min_count_setting)
    except (ValueError, TypeError):
        raise serializers.ValidationError(
            "Invalid configuration: minimal_team_count_for_provisioning must be an integer."
        )
    project_user_count = project.get_users().count()
    if project_user_count < min_count:
        raise serializers.ValidationError(
            _(
                "Project '%(project)s' does not meet the minimal team size "
                "required by this offering. Required: %(required)s, Actual: %(actual)s."
            )
            % {
                "project": project.name,
                "required": min_count,
                "actual": project_user_count,
            }
        )


def _check_required_team_role(project, offering) -> None:
    required_role_name = offering.plugin_options.get(
        "required_team_role_for_provisioning"
    )
    if not required_role_name:
        return
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    role = permission_models.Role.objects.filter(
        name=required_role_name,
        content_type=project_ct,
        is_active=True,
    ).first()
    if not role:
        raise serializers.ValidationError(
            _("Configuration Error: The required project role '%s' does not exist.")
            % required_role_name
        )
    if not project.get_users(role).exists():
        raise serializers.ValidationError(
            _(
                "Project '%(project)s' must have at least one user with the role '%(role)s' "
                "to provision this offering."
            )
            % {"project": project.name, "role": required_role_name}
        )


def _check_maximal_resource_count(project, offering) -> None:
    max_count_setting = offering.plugin_options.get(
        "maximal_resource_count_per_project"
    )
    if max_count_setting is None:
        return
    try:
        limit = int(max_count_setting)
    except (ValueError, TypeError):
        raise serializers.ValidationError(
            "Invalid configuration: maximal_resource_count_per_project must be an integer."
        )
    current_count = (
        resources_models.Resource.objects.filter(project=project, offering=offering)
        .exclude(state=resources_models.Resource.States.TERMINATED)
        .count()
    )
    if current_count >= limit:
        raise serializers.ValidationError(
            _(
                "Project '%(project)s' has reached the maximum number of resources (%(limit)s) "
                "allowed for this offering."
            )
            % {"project": project.name, "limit": limit}
        )


def _check_unique_resource_per_attribute(project, offering, attributes) -> None:
    unique_attr = offering.plugin_options.get("unique_resource_per_attribute")
    if not unique_attr:
        return
    new_attr_value = attributes.get(unique_attr)
    if not new_attr_value:
        return
    existing = (
        resources_models.Resource.objects.filter(project=project, offering=offering)
        .exclude(state=resources_models.Resource.States.TERMINATED)
        .filter(attributes__contains={unique_attr: new_attr_value})
        .exists()
    )
    if existing:
        raise serializers.ValidationError(
            _(
                "Project '%(project)s' already has a resource with %(attr)s='%(value)s' "
                "for this offering. Only one resource per %(attr)s value is allowed."
            )
            % {
                "project": project.name,
                "attr": unique_attr,
                "value": new_attr_value,
            }
        )


def _check_prepaid_term(
    attributes: dict[str, Any],
    prepaid_components,
    order_start_date: datetime.date | None = None,
) -> None:
    end_date_str = attributes.get("end_date")
    if not end_date_str:
        raise serializers.ValidationError(
            {"attributes.end_date": _("This field is required for prepaid offerings.")}
        )
    try:
        end_date = datetime.date.fromisoformat(end_date_str)
    except (ValueError, TypeError):
        raise serializers.ValidationError(
            {"attributes.end_date": _("Invalid date format. Use YYYY-MM-DD.")}
        )
    if end_date <= timezone.localdate():
        raise serializers.ValidationError(
            {"attributes.end_date": _("End date must be in the future.")}
        )
    if order_start_date and end_date <= order_start_date:
        raise serializers.ValidationError(
            {"attributes.end_date": _("End date must be after the order's start date.")}
        )

    if "prepaid_duration_months" in attributes:
        duration_in_months = attributes["prepaid_duration_months"]
        if (
            isinstance(duration_in_months, bool)
            or not isinstance(duration_in_months, int)
            or duration_in_months < 1
        ):
            raise serializers.ValidationError(
                {
                    "attributes.prepaid_duration_months": _(
                        "A whole number of months, at least 1."
                    )
                }
            )
        duration_field = "attributes.prepaid_duration_months"
        if order_start_date:
            expected = order_start_date + relativedelta(months=duration_in_months)
            if abs((end_date - expected).days) > 1:
                raise serializers.ValidationError(
                    {
                        "attributes.prepaid_duration_months": _(
                            "The stated length does not match the months "
                            "from the start date to the end date."
                        )
                    }
                )
    else:
        start_date = order_start_date or timezone.localdate()
        delta = relativedelta(end_date, start_date)
        duration_in_months = delta.years * 12 + delta.months
        if delta.days > 0:
            duration_in_months += 1
        duration_field = "attributes.end_date"

    for component in prepaid_components:
        check_prepaid_duration(duration_in_months, component, duration_field)


def _check_start_date(
    project: structure_models.Project,
    offering: catalog_models.Offering,
    start_date: datetime.date | None,
) -> None:
    if not start_date:
        if offering_requires_start_date(offering):
            raise serializers.ValidationError(
                {"start_date": _("Start date is required.")}
            )
        return
    if start_date < timezone.localdate():
        raise serializers.ValidationError(
            {"start_date": _("Start date cannot be in the past.")}
        )
    if project.start_date and start_date < project.start_date:
        raise serializers.ValidationError(
            {
                "start_date": _(
                    "Order start date cannot be earlier than the project start date (%(project_start_date)s)."
                )
                % {"project_start_date": project.start_date}
            }
        )
    if project.end_date and start_date > project.end_date:
        raise serializers.ValidationError(
            {
                "start_date": _(
                    "Order start date cannot be later than the project end date (%(project_end_date)s)."
                )
                % {"project_end_date": project.end_date}
            }
        )


# --------------------------------------------------------------------------
# Checks of every placed order
# --------------------------------------------------------------------------


def check_order_access(
    order: orders_models.Order,
    actor: OrderActor,
    *,
    skip: OrderCheckSkip,
) -> None:
    """The organization, project and offering take the order, and the
    project's organization may order the offering and its plan."""
    if not skip & OrderCheckSkip.AVAILABILITY:
        check_availability(order)
    if not skip & OrderCheckSkip.OFFERING_ACCESS:
        plan = order_queries.new_plan(order)
        if plan is not None:
            orders_permissions.check_plan_permission(plan, order.project, actor.request)
        if order.offering.shared:
            orders_permissions.check_public_offering_permission(
                order.offering, order.project, actor.request
            )
        elif order.type != OrderTypes.TERMINATE:
            orders_permissions.check_private_offering_permission(
                order.offering, order.project, actor.request
            )


def check_order_rules(
    order: orders_models.Order,
    actor: OrderActor,
    *,
    checks_limits: bool,
    skip: OrderCheckSkip,
    preview: Preview | None = None,
) -> None:
    """The offering type's own validation of the order, and the
    increase-only limits of an update order."""
    if not skip & OrderCheckSkip.OFFERING_TYPE:
        check_offering_type_rules(order, actor.request, preview=preview)
    if (
        not skip & OrderCheckSkip.LIMIT_INCREASE_ONLY
        and order.type == OrderTypes.UPDATE
        and checks_limits
        and order.resource is not None
    ):
        if not orders_permissions.may_lower_increase_only_limits(
            actor.request, order.resource, plan=order.plan
        ):
            catalog_limits.validate_limit_increase_only(
                order.resource, order.limits, plan=order.plan
            )


def check_availability(order: orders_models.Order) -> None:
    structure_utils.check_customer_blocked_or_archived(order.project.customer)
    if order.offering.state == OfferingStates.UNAVAILABLE:
        raise serializers.ValidationError(_("Offering is not available."))
    problem = order_queries.archived_plan_problem(
        order.offering, order_queries.new_plan(order)
    )
    if problem:
        raise serializers.ValidationError({"plan": problem})
    if order.type != OrderTypes.TERMINATE:
        structure_utils.check_project_end_date(order.project)
        if order.offering.state not in order_queries.ORDERABLE_OFFERING_STATES:
            raise serializers.ValidationError(_("Offering is not available."))
    if order_queries.has_pending_order(order.resource):
        raise serializers.ValidationError(
            _("Pending order for resource already exists.")
        )


def check_quotas(
    order: orders_models.Order,
    actor: OrderActor,
    plugin_manager: Any = None,
    preview: Preview | None = None,
) -> None:
    try:
        if not order.offering.scope:
            return
    except AttributeError:
        return
    mgr = plugin_manager if plugin_manager is not None else plugins.manager
    processor_class = mgr.get_processor(
        order.offering.type, "create_resource_processor"
    )
    if not processor_class or not issubclass(processor_class, CreateResourceProcessor):
        return
    processor = processor_class(order, preview=preview)
    serializer_class = processor.get_serializer_class()
    if not serializer_class:
        return
    request = actor.request
    context: dict[str, Any] = {"request": request}
    view = (getattr(request, "parser_context", None) or {}).get("view")
    if view is not None:
        context["view"] = view
    serializer = serializer_class(data=processor.get_post_data(), context=context)
    serializer.is_valid(raise_exception=True)
    try:
        with transaction.atomic():
            serializer.save()
            raise TransactionRollback()
    except TransactionRollback:
        pass


# --------------------------------------------------------------------------
# Pending-order edit validation
# --------------------------------------------------------------------------


def clean_pending_order_edit(
    *,
    order: orders_models.Order,
    actor: OrderActor,
    edit: PendingOrderEdit,
) -> CheckedOrderEdit:
    """The changes ``actor`` asks of a pending ``order``, checked as the
    order was placed, and the secrets submitted with them."""
    changes: dict[str, Any] = dict(edit)
    secrets = None
    if (
        "start_date" in changes
        and not changes["start_date"]
        and order.type == OrderTypes.CREATE
        and offering_requires_start_date(order.offering)
    ):
        raise serializers.ValidationError({"start_date": _("Start date is required.")})
    options = (order.offering.options or {}).get("options")
    if "attributes" in changes:
        if options:
            changes["attributes"], secrets = _clean_edited_attributes(
                order, actor, options, changes["attributes"]
            )
        if order.type == OrderTypes.CREATE:
            changes["attributes"] = catalog_releases.with_edited_order_release(
                order.offering, order.attributes, changes["attributes"]
            )
        changes["attributes"] = network_options.strip_secrets(
            order.offering, changes["attributes"]
        )
        changes["attributes"] = orders_utils.keep_renewal_order_attributes(
            order, changes["attributes"]
        )
        if order.type == OrderTypes.UPDATE:
            changes["attributes"] = _clean_option_change(
                order, actor, changes["attributes"]
            )
    _clean_edited_limits(order, options, changes)
    if options and "attributes" in changes:
        check_pending_unique_options(order, changes["attributes"])
    _check_limits_editable(order, changes)
    _check_pending_limit_increase_only(order, actor, changes)
    _check_as_placed(order, actor, changes)
    return CheckedOrderEdit(changes=changes, secrets=secrets)


def _clean_edited_attributes(order, actor, options, attributes):
    if order.type != OrderTypes.CREATE:
        return (
            strip_non_input_options(options, strip_hidden_options(options, attributes)),
            None,
        )
    submitted = attributes
    attributes = validate_options(
        model_lists.selection_options(order.offering, options),
        attributes,
        optional=True,
        stored=order.attributes,
    )
    model_lists.validate_selection(order.offering, attributes)
    attributes = k8s_sites.check_k8s_clusters(options, attributes, order.project)
    attributes = option_references.check_resource_references(
        options,
        attributes,
        order.project,
        provider=order.offering.customer,
        user=actor.user,
        stored=order.attributes,
    )
    secrets = get_submitted_secrets(options, submitted)
    return attributes, secrets


def _clean_edited_limits(order, options, changes) -> None:
    attributes = changes.get("attributes", order.attributes) or {}
    if (
        options
        and order.type == OrderTypes.UPDATE
        and "old_limits" in attributes
        and attributes.get("new_options")
        and order.resource
        and ("limits" in changes or "attributes" in changes)
    ):
        resource = order.resource
        changes["limits"] = validate_limits(
            changes.get("limits", order.limits) or {},
            order.offering,
            resource,
            plan=order.plan,
            attributes=catalog_limits.derived_limit_inputs(
                resource, attributes["new_options"]
            ),
            fallback=resource.limits,
        )
    elif (
        options
        and order.type == OrderTypes.CREATE
        and ("limits" in changes or "attributes" in changes)
        and derived_limits.derived_components(options)
    ):
        changes["limits"] = validate_limits(
            changes.get("limits", order.limits) or {},
            order.offering,
            order.resource,
            is_creation=True,
            plan=order.plan,
            attributes=changes.get("attributes", order.attributes),
        )
    elif changes.get("limits"):
        changes["limits"] = validate_limits(
            changes["limits"], order.offering, order.resource, plan=order.plan
        )


def _check_limits_editable(order, changes) -> None:
    stored = order.attributes or {}
    if "limits" not in changes or changes["limits"] == order.limits:
        return
    if stored.get("action") == "renew":
        raise serializers.ValidationError(
            {
                "limits": _(
                    "A renewal's limits are part of its quote. "
                    "Place a new renewal to change them."
                )
            }
        )
    if order.type == OrderTypes.UPDATE and "old_limits" not in stored:
        raise serializers.ValidationError(
            {
                "limits": _(
                    "This order does not change limits. Change them "
                    "through update_limits."
                )
            }
        )


def _clean_option_change(order, actor, attributes):
    stored = order.attributes or {}
    attributes = dict(attributes or {})
    if "old_options" in stored:
        attributes["old_options"] = stored["old_options"]
    else:
        attributes.pop("old_options", None)
    if "new_options" not in stored:
        if attributes.pop("new_options", None) is not None:
            raise serializers.ValidationError(
                {
                    "attributes": _(
                        "This order does not change options. Change them "
                        "through update_options."
                    )
                }
            )
        return attributes
    new_options = attributes.get("new_options")
    if new_options is None:
        attributes["new_options"] = stored["new_options"]
        return attributes
    if new_options != stored["new_options"]:
        attributes["new_options"] = clean_option_change(
            order, new_options, lock=False, user=actor.user
        )
        _check_derived_inputs(order, attributes["new_options"])
    return attributes


def _check_derived_inputs(order, new_options) -> None:
    resource = order.resource
    if resource is None:
        return
    changed = catalog_limits.changed_derived_inputs(resource, new_options)
    if bool(changed) == ("old_limits" in (order.attributes or {})):
        return
    raise serializers.ValidationError(
        {
            "attributes": _(
                "This edit changes which options set limits. Cancel the "
                "order and change the options through update_options."
            )
        }
    )


def _check_pending_limit_increase_only(order, actor, changes) -> None:
    if (
        order.type != OrderTypes.UPDATE
        or order.resource is None
        or "limits" not in changes
        or changes["limits"] == order.limits
    ):
        return
    if orders_permissions.may_lower_increase_only_limits(
        actor.request, order.resource, plan=order.plan
    ):
        return
    edited = changes["limits"] or {}
    stored = order.limits or {}
    checked = dict(order.resource.limits or {})
    for component_type in set(edited) | set(stored):
        if component_type not in edited:
            checked.pop(component_type, None)
        elif edited[component_type] != stored.get(component_type):
            checked[component_type] = edited[component_type]
    catalog_limits.validate_limit_increase_only(
        order.resource, checked, plan=order.plan
    )


def _check_as_placed(order, actor, changes) -> None:
    if order.type not in (OrderTypes.CREATE, OrderTypes.RESTORE):
        return
    if "attributes" not in changes and "limits" not in changes:
        return
    edited = copy.copy(order)
    edited.attributes = changes.get("attributes", order.attributes)
    edited.limits = changes.get("limits", order.limits)
    check_offering_type_rules(edited, actor.request)


def check_pending_unique_options(order: orders_models.Order, attributes) -> None:
    if order.type != OrderTypes.CREATE:
        return
    check_unique_order_values(
        order.offering,
        attributes,
        exclude_resource=order.resource,
        exclude_order=order,
    )


# --------------------------------------------------------------------------
# Provider-approval attribute checks
# --------------------------------------------------------------------------


def clean_submitted_provider_attributes(
    order: orders_models.Order, attributes: dict[str, Any]
) -> dict[str, Any]:
    """Validate and clean attributes submitted by a provider during approval.

    Caller must hold an active ``transaction.atomic()`` so option locks are
    held until the order and resource are saved.
    """
    attributes = dict(attributes)
    new_options = attributes.get("new_options")
    if new_options:
        attributes["new_options"] = clean_option_change(order, new_options)
    if order.type == OrderTypes.CREATE:
        options = (order.offering.options or {}).get("options")
        if options:
            hidden = get_hidden_options(
                options, {**(order.attributes or {}), **attributes}
            )
            attributes = validate_options(
                model_lists.selection_options(order.offering, options),
                attributes,
                optional=True,
                hidden=hidden,
                stored=order.attributes,
            )
            model_lists.validate_selection(order.offering, attributes)
            attributes = k8s_sites.check_k8s_clusters(
                options, attributes, order.project
            )
            attributes = option_references.check_resource_references(
                options,
                attributes,
                order.project,
                provider=order.offering.customer,
                stored=order.attributes,
            )
        cleared = catalog_releases.RELEASE_ATTRIBUTE in attributes
        attributes = catalog_releases.with_edited_order_release(
            order.offering, order.attributes, attributes
        )
        release = catalog_releases.release_of(attributes)
        # Merged into the order's attributes: a cleared release must stay.
        if cleared and not release:
            attributes[catalog_releases.RELEASE_ATTRIBUTE] = ""
        catalog_releases.lock_release(order.offering, release)
        _check_unique_provider_create_values(order, attributes)
    return network_options.strip_secrets(order.offering, attributes)


def _check_unique_provider_create_values(
    order: orders_models.Order, attributes: dict[str, Any]
) -> None:
    current = order.attributes or {}
    changed = {key for key, value in attributes.items() if current.get(key) != value}
    if not changed:
        return
    orders_unique_options.lock_offering_for_unique_options(
        order.offering,
        (order.offering.options or {}).get("options"),
        (order.offering.resource_options or {}).get("options"),
    )
    check_unique_order_values(
        order.offering,
        {**current, **attributes},
        keys=changed,
        exclude_resource=order.resource,
        exclude_order=order,
    )


def clean_references_on_approval(
    order: orders_models.Order, attributes: dict[str, Any] | None
) -> dict[str, Any] | None:
    options = (order.offering.options or {}).get("options")
    merged = {**(order.attributes or {}), **(attributes or {})}
    k8s_sites.check_k8s_clusters(
        options,
        merged,
        order.project,
        enforce_limits=False,
    )
    checked = option_references.check_resource_references(
        options,
        merged,
        order.project,
        provider=order.offering.customer,
    )
    described = {
        name: checked[name]
        for name in option_references.get_resource_reference_options(options)
        if name in checked and checked[name] != (order.attributes or {}).get(name)
    }
    if described:
        return {**(attributes or {}), **described}
    return attributes


# --------------------------------------------------------------------------
# Row locks
# --------------------------------------------------------------------------


def lock_resource_then_order(
    order: orders_models.Order, related: tuple[str, ...] = ()
) -> tuple[orders_models.Order, resources_models.Resource | None]:
    """Lock ``order``'s ``Resource`` row, then its ``Order`` row.

    Settlement (``lock_resource_and_executing_order``) locks in this order. A
    command that locked the order alone and then wrote the resource -- directly
    (``copy_order_options_to_resource``) or through an ``Order`` save receiver
    such as ``update_resource_state_on_order_rejection_error_or_cancellation``
    -- would deadlock against it.

    The resource is read from ``order`` before anything is locked; an order
    whose resource changed meanwhile is refused rather than locked out of order.
    """
    resource_pk = getattr(order, "resource_id")
    locked_resource = None
    if resource_pk is not None:
        locked_resource = resources_models.Resource.objects.select_for_update(
            of=("self",)
        ).get(pk=resource_pk)
    locked = (
        orders_models.Order.objects.select_for_update(of=("self",))
        .select_related(*related)
        .get(pk=order.pk)
    )
    if getattr(locked, "resource_id") != resource_pk:
        raise IncorrectStateException(
            _("The order has changed. Reload it and try again.")
        )
    return locked, locked_resource


def lock_resource_and_executing_order(
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None,
    validate: bool,
    *,
    allow_pending_order: bool = False,
    skip_finished: bool = False,
) -> tuple[resources_models.Resource, orders_models.Order | None, int]:
    """Lock ``Resource`` first and ``Order`` second in fixed order.

    With ``allow_pending_order`` an order that is already finished is refused
    with ``IncorrectStateException``, unless ``skip_finished`` is set, in which
    case it is returned as ``None`` for the caller to leave alone.
    """
    if isinstance(order_or_resource, orders_models.Order):
        locked_resource = (
            resources_models.Resource.objects.select_for_update(of=("self",))
            .select_related("offering", "project", "project__customer", "plan")
            .get(pk=order_or_resource.resource.pk)
        )
        locked_order = (
            orders_models.Order.objects.select_for_update(of=("self",))
            .select_related("offering", "plan", "created_by", "consumer_reviewed_by")
            .get(pk=order_or_resource.pk)
        )
        resolved_type = order_type if order_type is not None else locked_order.type
        allowed_states = (
            OrderStates.PENDING_STATES
            if allow_pending_order
            else (OrderStates.EXECUTING,)
        )
        if locked_order.state not in allowed_states:
            if allow_pending_order and skip_finished:
                return locked_resource, None, resolved_type
            if allow_pending_order or validate:
                raise IncorrectStateException(
                    _("Order is already finished and cannot be settled.")
                )
            return locked_resource, None, resolved_type
        return locked_resource, locked_order, resolved_type

    if order_type is None:
        raise ValueError("order_type is required when settling by Resource.")
    locked_resource = (
        resources_models.Resource.objects.select_for_update(of=("self",))
        .select_related("offering", "project", "project__customer", "plan")
        .get(pk=order_or_resource.pk)
    )
    locked_order = find_executing_order(
        locked_resource, order_type, validate=validate, lock=True
    )
    return locked_resource, locked_order, order_type


def find_executing_order(
    resource: resources_models.Resource,
    order_type: int,
    validate: bool = False,
    *,
    lock: bool = False,
) -> orders_models.Order | None:
    qs = orders_models.Order.objects.select_related(
        "offering", "plan", "created_by", "consumer_reviewed_by"
    )
    if lock:
        qs = qs.select_for_update(of=("self",))
    try:
        return qs.get(
            resource=resource,
            type=order_type,
            state=OrderStates.EXECUTING,
        )
    except django_exceptions.ObjectDoesNotExist:
        if validate:
            raise DRFValidationError(
                _("Unable to complete action because related order is not found.")
            )
    except django_exceptions.MultipleObjectsReturned:
        if validate:
            raise DRFValidationError(
                _(
                    "Unable to complete action because multiple related orders are found."
                )
            )
    return None


def flatten_refusal_text(detail: Any, prefix: str = "") -> str:
    def flatten(item: Any, cur_prefix: str = ""):
        if isinstance(item, dict):
            for key, value in item.items():
                yield from flatten(value, f"{cur_prefix}{key}: ")
        elif isinstance(item, list):
            for sub in item:
                yield from flatten(sub, cur_prefix)
        else:
            yield f"{cur_prefix}{item}"

    return "; ".join(flatten(detail, prefix))


# --------------------------------------------------------------------------
# The offering type's rules and unique order values
# --------------------------------------------------------------------------


def check_offering_type_rules(order, request, preview=None):
    """Run the offering type's own validation of ``order``; ``preview`` is
    the ``orders.previews.Preview`` when the order is only previewed."""
    processor = orders_utils.get_order_processor(order)
    if processor:
        try:
            processor(order, preview=preview).validate_order(request)
        except NotImplementedError:
            # It is okay if validation is not implemented yet
            pass


def check_unique_order_values(
    offering, attributes, keys=None, exclude_resource=None, exclude_order=None
):
    """Check the values of a create order against the offering's unique options.

    The order form values are checked against unique order options. The ones
    that also name a resource option are copied to the resource's options (see
    copy_order_options_to_resource), so they are checked against unique
    resource options too. `keys` limits the check to those option names, for
    callers that change only some values.
    """
    attributes = attributes or {}
    options = (offering.options or {}).get("options")
    resource_options = (offering.resource_options or {}).get("options") or {}
    copied = strip_hidden_options(
        resource_options,
        {key: attributes[key] for key in resource_options if key in attributes},
    )
    if keys is not None:
        attributes = {key: value for key, value in attributes.items() if key in keys}
        copied = {key: value for key, value in copied.items() if key in keys}
    orders_unique_options.validate_unique_options(
        offering,
        options,
        attributes,
        "attributes",
        exclude_resource=exclude_resource,
        exclude_order=exclude_order,
    )
    orders_unique_options.validate_unique_options(
        offering,
        resource_options,
        copied,
        "options",
        exclude_resource=exclude_resource,
    )


# --------------------------------------------------------------------------
# A creation taken out of review
# --------------------------------------------------------------------------


def check_creation_end_date_not_reached(
    order: orders_models.Order,
    resource: resources_models.Resource | None,
) -> None:
    """Refuse to provision a resource whose end date has already passed.

    Called under the ``lock_resource_then_order`` lock by every command that
    takes a creation out of pending review: ``approve_by_provider``, and
    ``start_order_execution`` for the site agent's ``set_state_executing`` and
    the start-date release. The consumer side
    refuses through ``check_project_end_date``, which cannot be used here: it
    would also refuse the terminate orders the end-date sweeps place in expired
    projects, which a provider has to approve. So only creation is checked,
    against the date the sweeps terminate on, which is also when they cancel
    the order. Restore keeps the end date the resource was terminated for, so
    it is not refused.
    """
    if order.type != OrderTypes.CREATE or resource is None:
        return
    end = resource.effective_end_date
    if end and end <= timezone.localdate():
        raise serializers.ValidationError(
            _(
                "The end date of this resource or its project passed on "
                "%(date)s, so it can no longer be provisioned."
            )
            % {"date": end}
        )
