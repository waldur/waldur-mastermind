"""Validation, cleaning and resource-application rules for marketplace orders.

Pure and option-locking helpers called by ``orders.services`` before an
``Order`` row is constructed, edited, approved by the provider, or settled.
Nothing here constructs an ``Order`` or transitions ``Order.state``.
"""

from __future__ import annotations

import copy
import datetime
import logging
from typing import TYPE_CHECKING, Any

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.core import exceptions as django_exceptions
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.fields import get_error_detail

from waldur_core.configuration import config
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import NAME_LENGTH, User
from waldur_core.core.permissions import has_support_access
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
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
from waldur_mastermind.marketplace import billing_mode, model_lists, plugins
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
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import queries as order_queries
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.orders.previews import Preview
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_references
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.usage import spending_limits as usage_spending_limits
from waldur_mastermind.marketplace.utils import parse_date

if TYPE_CHECKING:
    from waldur_mastermind.marketplace.orders.services import (
        OrderActor,
        OrderCheckSkip,
    )

logger = logging.getLogger(__name__)


def validate_prepaid_duration_against_component(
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


def check_new_order_values(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    plan: catalog_models.Plan | None,
    attributes: dict[str, Any],
    spending_limits: dict[str, Any] | None,
    start_date: datetime.date | None,
    accepting_terms_of_service: bool,
    skip: OrderCheckSkip,
    skip_cls: type[OrderCheckSkip],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    options = (offering.options or {}).get("options")
    if not skip & skip_cls.ORDER_FORM:
        attributes = k8s_sites.check_k8s_clusters(options, attributes, project)
        attributes = option_references.check_resource_references(
            options,
            attributes,
            project,
            provider=offering.customer,
            user=actor.user,
        )
    if not skip & skip_cls.AVAILABILITY:
        refusal = plugins.manager.get_order_refusal(offering)
        if refusal:
            raise serializers.ValidationError({"offering": refusal})
    if not skip & skip_cls.ORDER_FORM:
        _check_resource_name(attributes)
    if not skip & skip_cls.TERMS_OF_SERVICE:
        _check_terms_of_service(actor, offering, accepting_terms_of_service)
    if not skip & skip_cls.AVAILABILITY and project.is_removed:
        raise serializers.ValidationError(
            _("Cannot create orders for terminated projects.")
        )
    if not skip & skip_cls.PROJECT_POLICY:
        _check_project_policy(project, offering, attributes)
    if not skip & skip_cls.ORDER_FORM:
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
    orders_utils.validate_unique_order_values(offering, attributes)
    return attributes, spending_limits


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
        validate_prepaid_duration_against_component(
            duration_in_months, component, duration_field
        )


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


def check_placed_order(
    order: orders_models.Order,
    actor: OrderActor,
    *,
    accepting_terms_of_service: bool,
    checks_limits: bool,
    skip: OrderCheckSkip,
    skip_cls: type[OrderCheckSkip],
    preview: Preview | None = None,
) -> None:
    if not skip & skip_cls.AVAILABILITY:
        check_availability(order)
    if not skip & skip_cls.OFFERING_ACCESS:
        plan = order_queries.new_plan(order)
        if plan is not None:
            orders_permissions.validate_plan_access(plan, order.project, actor.request)
        if order.offering.shared:
            orders_permissions.validate_public_offering(
                order.offering, order.project, actor.request
            )
        elif order.type != OrderTypes.TERMINATE:
            orders_permissions.validate_private_offering(
                order.offering, order.project, actor.request
            )
    if not skip & skip_cls.TERMS_OF_SERVICE and (
        config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
    ):
        confirm_offering_consent(
            order, actor, accepting_terms_of_service, preview=preview
        )
    if not skip & skip_cls.OFFERING_TYPE:
        orders_utils.validate_order(order, actor.request, preview=preview)
    if (
        not skip & skip_cls.LIMIT_INCREASE_ONLY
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
    if orders_utils.check_pending_order_exists(order.resource):
        raise serializers.ValidationError(
            _("Pending order for resource already exists.")
        )


def confirm_offering_consent(
    order: orders_models.Order,
    actor: OrderActor,
    accepting_terms_of_service: bool,
    preview: Preview | None = None,
) -> None:
    """Record the consent of a user who accepts the terms with the order (a
    remote offering pushes only consenting users). Only where the provider
    creates offering users is every order refused without it."""
    offering = order.offering
    if has_support_access(actor.request):
        return
    if not offering.has_terms_of_service():
        return
    if offering.check_user_consent(actor.user):
        return
    if not accepting_terms_of_service:
        if offering.plugin_options.get(
            "service_provider_can_create_offering_user", False
        ):
            raise serializers.ValidationError(
                _("You must accept Terms of Service before creating orders.")
            )
        return
    if preview is not None:
        # A preview records no consent; the order placed for real does.
        return
    active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
    version = active_tos.version if active_tos else ""
    # A revoked consent is given again, as in UserOfferingConsentCreateSerializer.
    catalog_models.UserOfferingConsent.objects.update_or_create(
        user=actor.user,
        offering=offering,
        defaults={"version": version, "revocation_date": None},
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
    changes: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any] | None]:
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
    return changes, secrets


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
    orders_utils.validate_order(edited, actor.request)


def check_pending_unique_options(order: orders_models.Order, attributes) -> None:
    if order.type != OrderTypes.CREATE:
        return
    orders_utils.validate_unique_order_values(
        order.offering,
        attributes,
        exclude_resource=order.resource,
        exclude_order=order,
    )


# --------------------------------------------------------------------------
# Provider-approval attribute checks & application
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
        _validate_unique_provider_create_values(order, attributes)
    return network_options.strip_secrets(order.offering, attributes)


def _validate_unique_provider_create_values(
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
    orders_utils.validate_unique_order_values(
        order.offering,
        {**current, **attributes},
        keys=changed,
        exclude_resource=order.resource,
        exclude_order=order,
    )


def apply_provider_approval_attributes(
    order: orders_models.Order, provider_attributes: dict[str, Any] | None
) -> None:
    """Validate and persist provider attributes, clusters, references and
    derived limits on a locked ``PENDING_PROVIDER`` order."""
    attributes: dict[str, Any] | None = None
    if provider_attributes:
        if not isinstance(provider_attributes, dict):
            raise serializers.ValidationError(
                {"attributes": _("Expected an object of attributes.")}
            )
        try:
            attributes = clean_submitted_provider_attributes(order, provider_attributes)
        except DRFValidationError as exc:
            # These checks ran as the approval serializer's validate_attributes
            # before #1490, and DRF reported them under "attributes"; callers
            # (Homeport, site agents) read them there.
            raise DRFValidationError({"attributes": exc.detail})
        except django_exceptions.ValidationError as exc:
            raise DRFValidationError({"attributes": get_error_detail(exc)})

    if order.type == OrderTypes.CREATE:
        attributes = _check_create_clusters_and_references_on_approval(
            order, attributes
        )

    if not attributes:
        return

    order.attributes.update(
        orders_utils.keep_renewal_order_attributes(order, attributes)
    )
    update_fields = ["attributes"]
    if order.type == OrderTypes.CREATE:
        limits = catalog_limits.apply_derived_limits(
            order.limits or {},
            order.offering,
            order.attributes,
            plan=order.plan,
        )
        if limits != (order.limits or {}):
            validate_limits(limits, order.offering, is_creation=True, plan=order.plan)
            order.limits = limits
            order.init_cost()
            update_fields += ["limits", "cost"]
        orders_utils.copy_order_options_to_resource(order)
        orders_utils.copy_order_attributes_to_resource(order)
    elif (
        order.type == OrderTypes.UPDATE
        and "old_limits" in order.attributes
        and order.attributes.get("new_options")
        and order.resource
    ):
        limits = validate_limits(
            order.limits or {},
            order.offering,
            order.resource,
            plan=order.plan,
            attributes=catalog_limits.derived_limit_inputs(
                order.resource, order.attributes["new_options"]
            ),
            fallback=order.resource.limits,
        )
        if limits != (order.limits or {}):
            order.limits = limits
            order.init_cost()
            update_fields += ["limits", "cost", "old_cost"]
    order.save(update_fields=update_fields)


def _check_create_clusters_and_references_on_approval(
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
# Resource application helpers for unified UPDATE order settlement
# --------------------------------------------------------------------------


def apply_new_options(
    resource: resources_models.Resource, new_options: dict[str, Any]
) -> None:
    """Merge an order's new option values into the resource's options."""
    current_options = dict(resource.options or {})
    current_options.update(new_options)
    resource_options = (resource.offering.resource_options or {}).get("options")
    if resource_options:
        current_options = strip_hidden_options(resource_options, current_options)
    setattr(resource, "options", current_options)


def prepare_resource_for_update_completion(
    resource: resources_models.Resource,
    order: orders_models.Order,
    actor: User | None = None,
) -> tuple[bool, list[dict[str, Any]] | None]:
    """Mutate ``resource`` in memory with ``order``'s options, end_date, plan,
    limits and renewal history entry, scheduling change emails on commit.

    Returns ``(limits_changed, renewal_history)`` so the caller can save the
    resource, invoke renewal billing, and update the final billed cost on the
    renewal history entry.
    """
    email_context: dict[str, Any] = {
        "resource_name": resource.name,
        "support_email": config.SITE_EMAIL,
        "support_phone": config.SITE_PHONE,
        "order_user": order.created_by.get_full_name() if order.created_by else "",
    }
    plan_changed = bool(order.plan and resource.plan != order.plan)
    limits_changed = bool(order.limits and resource.limits != order.limits)
    is_renewal = order.attributes.get("action") == "renew"

    new_options = order.attributes.get("new_options")
    if new_options:
        apply_new_options(resource, new_options)
        logger.info(
            "Updated options for resource %s (UUID: %s) from order %s",
            resource.name,
            resource.uuid.hex,
            order.uuid.hex,
        )

    new_end_date = (
        None
        if order.is_quoted_limit_change
        else parse_date(order.attributes.get("new_end_date"))
    )
    if new_end_date and resource.end_date != new_end_date:
        resource.end_date = new_end_date
        resource.end_date_requested_by = (
            actor or order.consumer_reviewed_by or order.created_by
        )
        logger.info(
            "Updated end date for resource %s (UUID: %s) to %s from order %s",
            resource.name,
            resource.uuid.hex,
            new_end_date,
            order.uuid.hex,
        )

    if plan_changed and order.plan is not None:
        _apply_plan_switch(resource, order.plan, email_context)

    if limits_changed:
        _apply_limit_change(resource, order, email_context)

    if plan_changed or limits_changed:
        resource.init_cost()

    renewal_history: list[dict[str, Any]] | None = None
    if is_renewal:
        renewal_history = list(resource.attributes.get("renewal_history", []))
        renewal_history.append(
            {
                "date": timezone.now().isoformat(),
                "type": "renewal",
                "order_uuid": order.uuid.hex,
                "old_limits": order.attributes.get("old_limits"),
                "new_limits": resource.limits,
                "old_end_date": order.attributes.get("old_end_date"),
                "new_end_date": order.attributes.get("new_end_date"),
                "cost": float(order.cost) if order.cost is not None else None,
            }
        )
        resource.attributes["renewal_history"] = renewal_history
    elif limits_changed:
        order.forget_quoted_end_date()

    return limits_changed, renewal_history


def _apply_plan_switch(
    resource: resources_models.Resource,
    new_plan: catalog_models.Plan,
    email_context: dict[str, Any],
) -> None:
    old_plan = resource.plan
    old_billing = billing_mode.describe_plan_billing(old_plan)
    new_billing = billing_mode.describe_plan_billing(new_plan)
    plan_ctx = {
        **email_context,
        "resource_old_plan": old_plan.name if old_plan else "",
        "resource_plan": new_plan.name,
        "billing_consequence": billing_mode.describe_switch_consequence(
            old_billing, new_billing
        ),
    }
    resource.plan = new_plan
    if old_plan is not None:
        resources_log.log_resource_plan_switched(
            resource, old_plan, new_plan, old_billing or "", new_billing or ""
        )
    resource_uuid = resource.uuid
    transaction.on_commit(
        lambda: resources_tasks.notify_about_resource_change.delay(
            "marketplace_resource_update_succeeded",
            plan_ctx,
            resource_uuid,
        )
    )


def _apply_limit_change(
    resource: resources_models.Resource,
    order: orders_models.Order,
    email_context: dict[str, Any],
) -> None:
    components_map = order.offering.get_limit_components(order.plan or resource.plan)
    limits_ctx = {
        **email_context,
        "resource_old_limits": orders_utils.format_limits_list(
            components_map, resource.limits
        ),
        "resource_limits": orders_utils.format_limits_list(
            components_map, order.limits
        ),
    }
    resource.limits = order.limits
    resource_uuid = resource.uuid
    transaction.on_commit(
        lambda: resources_tasks.notify_about_resource_change.delay(
            "marketplace_resource_update_limits_succeeded",
            limits_ctx,
            resource_uuid,
        )
    )


# --------------------------------------------------------------------------
# Settlement resource state, audit events and in-memory synchronization
# --------------------------------------------------------------------------

_ORDER_SYNC_FIELDS = (
    "state",
    "completed_at",
    "approved_at",
    "output",
    "output_updated_at",
    "error_message",
    "error_traceback",
    "error_updated_at",
    "consumer_reviewed_by",
    "consumer_reviewed_at",
    "provider_reviewed_by",
    "provider_reviewed_at",
    "consumer_rejection_comment",
    "provider_rejection_comment",
    "termination_comment",
    "provider_message",
    "provider_message_url",
    "provider_message_attachment",
    "provider_message_updated_at",
    "consumer_message",
    "consumer_message_attachment",
    "consumer_message_updated_at",
    "auto_approved_by_rule",
    "auto_approved_by_customer_rule",
    "auto_approved_cost_limit_snapshot",
    "attributes",
    "limits",
    "cost",
    "old_cost",
)

_RESOURCE_SYNC_FIELDS = (
    "state",
    "plan",
    "limits",
    "options",
    "attributes",
    "cost",
    "end_date",
    "end_date_requested_by",
    "error_message",
    "error_traceback",
)


def sync_order_in_memory(
    caller_order: orders_models.Order | None, locked_order: orders_models.Order | None
) -> None:
    if (
        caller_order is None
        or locked_order is None
        or caller_order is locked_order
        or caller_order.pk != locked_order.pk
    ):
        return
    for field in _ORDER_SYNC_FIELDS:
        setattr(caller_order, field, getattr(locked_order, field))
    caller_order.tracker.set_saved_fields()


def sync_resource_in_memory(
    caller_resource: resources_models.Resource | None,
    locked_resource: resources_models.Resource | None,
) -> None:
    if (
        caller_resource is None
        or locked_resource is None
        or caller_resource is locked_resource
        or caller_resource.pk != locked_resource.pk
    ):
        return
    for field in _RESOURCE_SYNC_FIELDS:
        setattr(caller_resource, field, getattr(locked_resource, field))
    caller_resource.tracker.set_saved_fields()


_FAILURE_EVENTS = {
    OrderTypes.CREATE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        "Resource {resource_name} creation has failed.",
    ),
    OrderTypes.RESTORE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_FAILED,
        "Resource {resource_name} restoration has failed.",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_FAILED,
        "Resource {resource_name} update has failed.",
    ),
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_FAILED,
        "Resource {resource_name} deletion has failed.",
    ),
}

_CANCELED_EVENTS = {
    OrderTypes.CREATE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        "Resource {resource_name} creation has been canceled.",
        "info",
    ),
    OrderTypes.RESTORE: (
        EventType.MARKETPLACE_RESOURCE_CREATE_CANCELED,
        "Resource {resource_name} restoration has been canceled.",
        "info",
    ),
    OrderTypes.UPDATE: (
        EventType.MARKETPLACE_RESOURCE_UPDATE_CANCELED,
        "Resource {resource_name} update has canceled.",
        "error",
    ),
    OrderTypes.TERMINATE: (
        EventType.MARKETPLACE_RESOURCE_TERMINATE_CANCELED,
        "Resource {resource_name} terminate has canceled.",
        "error",
    ),
}


def settle_failed_resource_state(
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    terminate_never_provisioned: bool,
    force_erred: bool,
) -> None:
    if force_erred:
        if resource.state != ResourceStates.ERRED:
            resource.set_state_erred()
            resource.save(update_fields=["state"])
        return
    if resolved_type == OrderTypes.TERMINATE:
        if resource.state not in (ResourceStates.OK, ResourceStates.TERMINATED):
            resource.set_state_ok()
            resource.save(update_fields=["state"])
        return
    if terminate_never_provisioned and resource.state == ResourceStates.TERMINATED:
        return
    if resource.state != ResourceStates.ERRED:
        resource.set_state_erred()
        resource.save(update_fields=["state"])


def emit_failure_event(
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    reason: str | None = None,
    limit_update: bool = False,
) -> None:
    if limit_update:
        event_logger.emit(
            "Updating limits of resource {resource_name} has failed.",
            event_type=EventType.MARKETPLACE_RESOURCE_UPDATE_LIMITS_FAILED,
            event_context={"resource": resource},
            scopes=resources_log.get_resource_scopes(resource),
        )
        return
    event_info = _FAILURE_EVENTS.get(resolved_type)
    if not event_info:
        return
    event_type, message = event_info
    context: dict[str, Any] = {"resource": resource}
    if reason:
        message = f"{message.rstrip('.')}: {{error_message}}"
        context["error_message"] = reason
    event_logger.emit(
        message,
        event_type=event_type,
        event_context=context,
        scopes=resources_log.get_resource_scopes(resource),
        level="error",
    )


def emit_canceled_event(
    resource: resources_models.Resource, resolved_type: int
) -> None:
    event_info = _CANCELED_EVENTS.get(resolved_type)
    if not event_info:
        return
    event_type, message, level = event_info
    emit_kwargs: dict[str, Any] = {
        "event_type": event_type,
        "event_context": {"resource": resource},
        "scopes": resources_log.get_resource_scopes(resource),
    }
    if level != "info":
        emit_kwargs["level"] = level
    event_logger.emit(message, **emit_kwargs)


def resource_erred_on_backend(resource: resources_models.Resource) -> None:
    if resource.state == ResourceStates.ERRED:
        return
    resource.set_state_erred()
    resource.save(update_fields=["state"])
    event_logger.emit(
        "Resource {resource_name} got error on backend.",
        event_type=EventType.MARKETPLACE_RESOURCE_ERRED_ON_BACKEND,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )


def resource_recovered_on_backend(resource: resources_models.Resource) -> None:
    if resource.state != ResourceStates.ERRED:
        return
    resource.set_state_ok()
    resource.save(update_fields=["state"])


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
