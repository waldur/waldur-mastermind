"""The one way to place, edit and record marketplace orders.

Every ``Order`` row is built here (``scripts/marketplace_metrics.py``, M1,
fails CI on any other). There are four entry points, one per intent:

``place_order``
    A live order: checked, priced and saved, so that the approval and
    processing handlers take it from there. The order API, resource actions,
    policies, proposals and provisioning rules all place orders through it;
    a caller that has settled some check elsewhere names it in ``skip``.
``draft_order``
    The same order on an existing resource, checked and priced but not saved:
    what a preview shows.
``update_pending_order``
    An edit of an order that still waits for approval.
``record_executed_order``
    An order that records a change already made somewhere else: an imported
    or synchronised resource, a mirrored remote order, a migration, a dry run.
    Nothing checks or prices it, and it is saved in the state it is given.

``order_preview`` builds the unsaved order a permission or routing check
reads, for code that asks what would happen to an order without placing one.

The checks read who places the order from an ``OrderActor``. One built from a
request keeps it, because what a personal access token may do is a property
of the call and not of the user; a system actor has no call, so a check that
needs one cannot run for it and has to be skipped.
"""

import copy
import dataclasses
import datetime
import enum
import logging
from decimal import Decimal
from typing import Any, TypedDict, cast

from dateutil.relativedelta import relativedelta
from django.contrib.contenttypes.models import ContentType
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import serializers
from rest_framework.request import Request

from waldur_core.configuration import config
from waldur_core.core.models import NAME_LENGTH, User
from waldur_core.core.permissions import has_support_access
from waldur_core.permissions import models as permission_models
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.common.exceptions import TransactionRollback
from waldur_mastermind.common.serializers import (
    get_submitted_secrets,
    strip_hidden_options,
    strip_non_input_options,
    validate_options,
)
from waldur_mastermind.marketplace import model_lists, plugins
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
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
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.orders.processors import CreateResourceProcessor
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_references
from waldur_mastermind.marketplace.resources import option_secrets as resource_secrets
from waldur_mastermind.marketplace.resources.limits import validate_limits
from waldur_mastermind.marketplace.resources.utils import validate_end_date
from waldur_mastermind.marketplace.usage import spending_limits as usage_spending_limits
from waldur_mastermind.marketplace.utils import parse_date


def validate_prepaid_duration_against_component(
    duration_in_months: int, component, field_name: str
):
    """
    Validate duration against a single component's min/max/step constraints.
    Raises serializers.ValidationError if invalid.
    """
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


logger = logging.getLogger(__name__)


@dataclasses.dataclass(frozen=True)
class OrderActor:
    """Who places or edits an order.

    ``from_request`` keeps the call: staff and support exemptions, a personal
    access token's scopes and bindings, and the offering type's own checks
    are all read from it. ``system`` is an actor without a call, such as a
    policy or a periodic task acting as a robot.
    """

    user: User
    call: Request | None = None

    @classmethod
    def from_request(cls, request: Request) -> "OrderActor":
        return cls(user=cast(User, request.user), call=request)

    @classmethod
    def system(cls, user: User) -> "OrderActor":
        return cls(user=user)

    @property
    def request(self) -> Request:
        """The call, for checks written against one.

        A system actor has none: the caller skips such checks instead of
        passing them with a request nobody made.
        """
        if self.call is None:
            raise RuntimeError(
                "A check that reads the caller's request ran for a system "
                "actor. Skip it (OrderCheckSkip) where the order is placed."
            )
        return self.call


class OrderCheckSkip(enum.Flag):
    """Checks a caller of ``place_order`` has settled elsewhere.

    Each flag is one group of checks, so every bypass is named at its call.
    The unique-option lock and pricing always run.
    """

    NONE = 0
    #: The organization is not blocked, the project not removed or past its
    #: end date, the offering takes orders, and no order is pending on the
    #: resource.
    AVAILABILITY = enum.auto()
    #: The project's organization may order the offering: its organization
    #: groups, or for a private offering the provider's own organization.
    OFFERING_ACCESS = enum.auto()
    #: The orderer accepted the offering's terms of service.
    TERMS_OF_SERVICE = enum.auto()
    #: The offering's rules on the project (new resources only): team size,
    #: a required role, at most so many resources, one per attribute value.
    PROJECT_POLICY = enum.auto()
    #: What a person fills in (new resources only): the name's length, a plan,
    #: references and clusters, spending limits, the prepaid term and the
    #: start date.
    ORDER_FORM = enum.auto()
    #: The offering type's own ``validate_order``, which also derives the
    #: limits of an update order.
    OFFERING_TYPE = enum.auto()
    #: The quotas of the offering's scope (new resources only).
    QUOTAS = enum.auto()
    #: Limits that may only grow are not lowered (update orders).
    LIMIT_INCREASE_ONLY = enum.auto()

    #: An order the system places on a decision taken elsewhere -- a policy,
    #: a provisioning rule, an awarded proposal -- where nobody filled in a
    #: form: only the unique-option lock and pricing apply.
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


class EndDate(enum.Enum):
    """Where a new resource's end date comes from, when not given as a date."""

    #: The ``end_date`` attribute, checked against the offering's termination
    #: rules, which may also set a default one.
    FROM_ATTRIBUTES = "from-attributes"


@dataclasses.dataclass(frozen=True)
class CheckedNewOrder:
    """An order for a new resource that ``check_new_order`` passed: its
    attributes and spending limits as stored. ``place_order`` takes it in
    place of checking the order again, so a caller that checks first -- the
    order serializer, when it validates the request -- answers with what
    those checks refuse at that point."""

    attributes: dict[str, Any]
    spending_limits: dict[str, Any] | None


@dataclasses.dataclass(frozen=True)
class CheckedOrderEdit:
    """An edit of a pending order that ``check_pending_order_edit`` passed:
    the changes as stored, and the secrets sent with them."""

    changes: dict[str, Any]
    secrets: dict[str, Any] | None


class PendingOrderEdit(TypedDict, total=False):
    """What an edit of a pending order changes; a key left out is kept."""

    attributes: dict[str, Any]
    limits: dict[str, Any]
    start_date: datetime.date | None


# --------------------------------------------------------------------------
# Placing


def place_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    type: int = OrderTypes.CREATE,
    plan: catalog_models.Plan | None = None,
    old_plan: catalog_models.Plan | None = None,
    resource: resources_models.Resource | None = None,
    attributes: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    spending_limits: dict[str, Any] | None = None,
    start_date: datetime.date | None = None,
    request_comment: str | None = None,
    attachment: Any = None,
    accepting_terms_of_service: bool = False,
    created_by: User | None = None,
    placed_automatically: bool = False,
    consumer_reviewed_by: User | None = None,
    state: int | None = None,
    cost: Decimal | None = None,
    resource_name: str | None = None,
    resource_slug: str = "",
    end_date: datetime.date | None | EndDate = EndDate.FROM_ATTRIBUTES,
    option_secrets: dict[str, Any] | None = None,
    checked: CheckedNewOrder | None = None,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> orders_models.Order:
    """Check, price and save an order, with the resource it creates.

    Without ``resource`` the order creates one: it is built from the order
    (``resource_name``, ``resource_slug`` and ``end_date`` override what the
    attributes give; an ``end_date`` of None leaves the resource open) and
    saved first, under the unique-option lock. With one, the order changes
    that resource.

    ``created_by`` names whom the order is for when that is not the actor,
    and ``placed_automatically`` says so. ``consumer_reviewed_by`` records a
    consumer decision taken elsewhere, unless a purchase order is still owed.
    ``state`` places the order past approval, as a system rule does. ``cost``
    replaces the computed one: a renewal costs its fee.

    ``checked`` is what ``check_new_order`` returned for this order, when
    the caller checked it first; its attributes replace ``attributes``.

    Composes with an outer ``transaction.atomic()``: a caller placing several
    orders at once keeps them or none.
    """
    attributes = dict(attributes or {})
    with transaction.atomic():
        if resource is None:
            if type != OrderTypes.CREATE:
                raise ValueError("Only a create order builds its resource.")
            if checked is None:
                checked = check_new_order(
                    project=project,
                    offering=offering,
                    actor=actor,
                    plan=plan,
                    attributes=attributes,
                    spending_limits=spending_limits,
                    start_date=start_date,
                    accepting_terms_of_service=accepting_terms_of_service,
                    skip=skip,
                )
            attributes = dict(checked.attributes)
            spending_limits = checked.spending_limits
            # Re-checked under the lock, which the transaction holds until the
            # resource is written: another order may have taken a unique value.
            orders_unique_options.lock_offering_for_unique_options(
                offering,
                (offering.options or {}).get("options"),
                (offering.resource_options or {}).get("options"),
            )
            orders_utils.validate_unique_order_values(offering, attributes)
            resource = build_new_resource(
                project=project,
                offering=offering,
                actor=actor,
                plan=plan,
                attributes=attributes,
                limits=limits,
                spending_limits=spending_limits,
                start_date=start_date,
                name=resource_name,
                slug=resource_slug,
                end_date=end_date,
            )
            resource.save()
            builds_resource = True
        else:
            builds_resource = False

        order = build_order(
            project=project,
            offering=offering,
            actor=actor,
            type=type,
            plan=plan,
            old_plan=old_plan,
            resource=resource,
            attributes=attributes,
            limits=limits,
            start_date=start_date,
            request_comment=request_comment,
            attachment=attachment,
            created_by=created_by,
            placed_automatically=placed_automatically,
            consumer_reviewed_by=consumer_reviewed_by,
            state=state,
        )
        check_order(
            order,
            actor,
            accepting_terms_of_service=accepting_terms_of_service,
            checks_limits=limits is not None,
            skip=skip,
        )
        if builds_resource and not skip & OrderCheckSkip.QUOTAS:
            check_quotas(order, actor)
        _price(order, cost)
        order.save()
        if builds_resource:
            resource_secrets.store_submitted_secrets(
                resource, option_secrets, actor.user
            )
    return order


def draft_order(
    *,
    resource: resources_models.Resource,
    actor: OrderActor,
    type: int,
    plan: catalog_models.Plan | None = None,
    old_plan: catalog_models.Plan | None = None,
    attributes: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    start_date: datetime.date | None = None,
    request_comment: str | None = None,
    attachment: Any = None,
    accepting_terms_of_service: bool = False,
    created_by: User | None = None,
    placed_automatically: bool = False,
    consumer_reviewed_by: User | None = None,
    cost: Decimal | None = None,
    preview_skipped_checks: list[str] | None = None,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> orders_models.Order:
    """The order ``place_order`` would place on ``resource``, unsaved.

    With ``preview_skipped_checks`` the order is only previewed: checks that
    would call the backend are left out and named in that list
    (``BaseOrderProcessor.skip_in_preview``).
    """
    order = build_order(
        project=resource.project,
        offering=resource.offering,
        actor=actor,
        type=type,
        plan=plan,
        old_plan=old_plan,
        resource=resource,
        attributes=dict(attributes or {}),
        limits=limits,
        start_date=start_date,
        request_comment=request_comment,
        attachment=attachment,
        created_by=created_by,
        placed_automatically=placed_automatically,
        consumer_reviewed_by=consumer_reviewed_by,
        state=None,
    )
    if preview_skipped_checks is not None:
        # Read by orders_utils.order_is_previewed; never stored.
        setattr(order, "preview_skipped_checks", preview_skipped_checks)
    check_order(
        order,
        actor,
        accepting_terms_of_service=accepting_terms_of_service,
        checks_limits=limits is not None,
        skip=skip,
    )
    _price(order, cost)
    return order


def build_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    type: int,
    plan: catalog_models.Plan | None,
    old_plan: catalog_models.Plan | None,
    resource: resources_models.Resource,
    attributes: dict[str, Any],
    limits: dict[str, Any] | None,
    start_date: datetime.date | None,
    request_comment: str | None,
    attachment: Any,
    created_by: User | None,
    placed_automatically: bool,
    consumer_reviewed_by: User | None,
    state: int | None,
) -> orders_models.Order:
    fields: dict[str, Any] = {
        "project": project,
        "offering": offering,
        "resource": resource,
        "type": type,
        "plan": plan,
        "old_plan": old_plan,
        "attributes": attributes,
        "limits": limits if limits is not None else {},
        "start_date": start_date,
        "request_comment": request_comment,
        "created_by": created_by or actor.user,
        "placed_automatically": placed_automatically,
    }
    if state is not None:
        fields["state"] = state
    order = orders_models.Order(**fields)
    if isinstance(attachment, str):
        # A document already stored, such as a proposal's purchase order:
        # the order records its path rather than uploading a copy.
        order.attachment.name = attachment
    elif attachment:
        order.attachment = attachment
    if (
        consumer_reviewed_by is not None
        and not orders_permissions.order_is_held_for_purchase_order(order)
    ):
        # On the unsaved order: notify_approvers_when_order_is_created reads
        # it the moment save() fires, and owns the routing from there.
        order.consumer_reviewed_by = consumer_reviewed_by
        order.consumer_reviewed_at = timezone.now()
    return order


def _price(order: orders_models.Order, cost: Decimal | None) -> None:
    order.init_cost()
    if cost is not None:
        order.cost = cost


def build_new_resource(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    plan: catalog_models.Plan | None,
    attributes: dict[str, Any],
    limits: dict[str, Any] | None,
    spending_limits: dict[str, Any] | None,
    start_date: datetime.date | None,
    name: str | None,
    slug: str,
    end_date: datetime.date | None | EndDate,
) -> resources_models.Resource:
    """The resource a create order builds, priced and unsaved.

    Pricing it asks the cost policies whether a new resource may be created,
    so a blocking policy raises here.
    """
    resource = resources_models.Resource(
        project=project,
        offering=offering,
        plan=plan,
        limits=limits or {},
        spending_limits=spending_limits or {},
        attributes=attributes,
        name=name if name is not None else attributes.get("name") or "",
        slug=slug or "",
        options=orders_utils.resource_options_from_attributes(offering, attributes),
    )
    if end_date is EndDate.FROM_ATTRIBUTES:
        # Before init_cost, so a prepaid term is priced. A future start date
        # is the base the offering's termination offsets are measured from,
        # so they count the resource's lifetime from provisioning.
        end_date = validate_end_date(
            offering,
            resource.created.date(),
            parse_date(attributes.get("end_date")),
            start_date=start_date,
            project_end_date=project.end_date,
        )
        if end_date:
            resource.end_date_requested_by = (
                actor.user if attributes.get("end_date") else None
            )
    if end_date:
        resource.end_date = end_date
    resource.init_cost()
    return resource


# --------------------------------------------------------------------------
# Checks of a new resource's order


def check_new_order(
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
    """The checks of an order for a new resource before the resource exists.

    Returns the attributes and spending limits as stored: references and
    clusters carry what they point at.
    """
    options = (offering.options or {}).get("options")
    if not skip & OrderCheckSkip.ORDER_FORM:
        # A cluster in the project's VPCs, stored with their sites, networks
        # and offerings; references to resources of this project or its
        # organization, stored with the resources' names.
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
            # Private offerings can be ordered without a plan.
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
    # Checked again under the lock when the order is placed.
    orders_utils.validate_unique_order_values(offering, attributes)
    return CheckedNewOrder(attributes=attributes, spending_limits=spending_limits)


def offering_requires_start_date(offering: catalog_models.Offering) -> bool:
    """Orders for new resources of the offering must carry a start date.

    The start date field is dropped from the order serializers when the
    deployment switch is off, so the offering option is honoured only then.
    """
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
    """The offering's terms of service are accepted, now or before."""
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
    """The offering's rules on the project a new resource is ordered into."""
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
    """At most one live resource per value of the attribute the offering's
    ``unique_resource_per_attribute`` names, per project.

    With ``storage_data_type``, a project can have one "Store" and one
    "Archive" resource, but not two "Store" ones.
    """
    unique_attr = offering.plugin_options.get("unique_resource_per_attribute")
    if not unique_attr:
        return
    new_attr_value = attributes.get(unique_attr)
    if not new_attr_value:
        # Required attributes are checked with the offering's options.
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
    """The end date and length of a prepaid term."""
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
    if end_date <= timezone.now().date():
        raise serializers.ValidationError(
            {"attributes.end_date": _("End date must be in the future.")}
        )
    if order_start_date and end_date <= order_start_date:
        # A term that ends before it starts has nothing to charge.
        raise serializers.ValidationError(
            {"attributes.end_date": _("End date must be after the order's start date.")}
        )

    # The length the client chose is the contract where it is stated: the
    # browser computes end_date from its *local* today, so east of UTC an
    # evening order arrives as N months + 1 day, which the date-derived count
    # would round up to N + 1 and reject against a max of N. Pricing counts
    # the calendar months to the end date (prepaid_term_months).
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
            # Both dates are known: the stated length must be what they span,
            # as a client builds the end date (start + N months, clamped at a
            # month end), within a day either way.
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
        # Older clients send the date only: count full months from the
        # order's start, a partial month at the end counting as a full one.
        start_date = order_start_date or timezone.now().date()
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
    if start_date < timezone.now().date():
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


def check_order(
    order: orders_models.Order,
    actor: OrderActor,
    *,
    accepting_terms_of_service: bool,
    checks_limits: bool,
    skip: OrderCheckSkip,
) -> None:
    """The checks every placed order passes, with its resource in place."""
    if not skip & OrderCheckSkip.AVAILABILITY:
        check_availability(order)
    if not skip & OrderCheckSkip.OFFERING_ACCESS:
        if order.offering.shared:
            orders_permissions.validate_public_offering(
                order.offering, order.project, actor.request
            )
        elif order.type != OrderTypes.TERMINATE:
            # Resources must stay terminable even if the project has left the
            # provider organization since the resource was created.
            orders_permissions.validate_private_offering(
                order.offering, order.project, actor.request
            )
    if not skip & OrderCheckSkip.TERMS_OF_SERVICE and (
        config.ENFORCE_USER_CONSENT_FOR_OFFERINGS
    ):
        confirm_offering_consent(order, actor, accepting_terms_of_service)
    if not skip & OrderCheckSkip.OFFERING_TYPE:
        orders_utils.validate_order(order, actor.request)
    if (
        not skip & OrderCheckSkip.LIMIT_INCREASE_ONLY
        and order.type == OrderTypes.UPDATE
        and checks_limits
        and order.resource is not None
    ):
        # Every limit change passes here: limits, options that derive them,
        # renewals, plan switches. Checked on the limits the offering type
        # settled, derived ones included, under the plan the order moves to.
        if not orders_permissions.may_lower_increase_only_limits(
            actor.request, order.resource, plan=order.plan
        ):
            catalog_limits.validate_limit_increase_only(
                order.resource, order.limits, plan=order.plan
            )


def check_availability(order: orders_models.Order) -> None:
    """The organization, project and offering take the order, and no other
    order is pending on its resource."""
    structure_utils.check_customer_blocked_or_archived(order.project.customer)
    if order.offering.state == OfferingStates.UNAVAILABLE:
        raise serializers.ValidationError(_("Offering is not available."))
    if order.type != OrderTypes.TERMINATE:
        structure_utils.check_project_end_date(order.project)
        if order.offering.state not in (OfferingStates.ACTIVE, OfferingStates.PAUSED):
            raise serializers.ValidationError(_("Offering is not available."))
    if orders_utils.check_pending_order_exists(order.resource):
        raise serializers.ValidationError(
            _("Pending order for resource already exists.")
        )


def confirm_offering_consent(
    order: orders_models.Order,
    actor: OrderActor,
    accepting_terms_of_service: bool,
) -> None:
    """The orderer accepted the terms of an offering that creates offering
    users, now or before. Consent given now is recorded, except on a preview."""
    offering = order.offering
    if has_support_access(actor.request):
        return
    if not offering.plugin_options.get(
        "service_provider_can_create_offering_user", False
    ):
        return
    if not offering.has_terms_of_service():
        return
    if offering.check_user_consent(actor.user):
        return
    if not accepting_terms_of_service:
        raise serializers.ValidationError(
            _("You must accept Terms of Service before creating orders.")
        )
    if orders_utils.order_is_previewed(order):
        # The user accepting is all the verdict needs; a preview must not
        # record a consent the user never gave by placing an order.
        return
    active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
    version = active_tos.version if active_tos else ""
    catalog_models.UserOfferingConsent.objects.get_or_create(
        user=actor.user,
        offering=offering,
        defaults={"version": version},
    )


def check_quotas(order: orders_models.Order, actor: OrderActor) -> None:
    """Create the offering's scope resource and roll it back, so its quotas
    refuse the order now rather than when it is processed."""
    try:
        if not order.offering.scope:
            return
    except AttributeError:
        return
    processor_class = plugins.manager.get_processor(
        order.offering.type, "create_resource_processor"
    )
    if not processor_class or not issubclass(processor_class, CreateResourceProcessor):
        return
    processor = processor_class(order)
    serializer_class = processor.get_serializer_class()
    if not serializer_class:
        return
    request = actor.request
    context: dict[str, Any] = {"request": request}
    # The view the order was placed through: offering serializers read the
    # request's method from it, as basic-mode VMware does to fix the cluster
    # and networks of a new VM.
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
# Editing a pending order


def update_pending_order(
    *,
    order: orders_models.Order,
    actor: OrderActor,
    edit: PendingOrderEdit | CheckedOrderEdit,
) -> orders_models.Order:
    """Edit an order that waits for approval: its attributes, limits or
    start date.

    The edit is checked as the order was when it was placed
    (``check_pending_order_edit``, unless it is already a ``CheckedOrderEdit``),
    then written under a lock on the order, so that it cannot overwrite what
    approval or a concurrent edit changed meanwhile. Secrets sent with a
    create order's attributes are stored against its resource.
    """
    if not isinstance(edit, CheckedOrderEdit):
        edit = check_pending_order_edit(order=order, actor=actor, edit=edit)
    changes, secrets = edit.changes, edit.secrets
    with transaction.atomic():
        locked = orders_models.Order.objects.select_for_update(of=("self",)).get(
            pk=order.pk
        )
        if locked.state != order.state or locked.modified != order.modified:
            # Saved in full below, a stale order would put back what a
            # concurrent edit changed, unchecked.
            raise serializers.ValidationError(
                _("The order has changed. Reload it and try again.")
            )
        if "attributes" in changes:
            # Re-checked under the lock, held until the order and its
            # resource's options are written.
            orders_unique_options.lock_offering_for_unique_options(
                order.offering,
                (order.offering.options or {}).get("options"),
                (order.offering.resource_options or {}).get("options"),
            )
            _check_pending_unique_options(order, changes["attributes"])
            new_options = changes["attributes"].get("new_options")
            if (
                order.type == OrderTypes.UPDATE
                and new_options is not None
                and new_options != (order.attributes or {}).get("new_options")
            ):
                clean_option_change(order, new_options, user=actor.user)
        limits_changed = "limits" in changes and changes["limits"] != order.limits
        # A limit change is quoted from the day it starts.
        start_date_changed = (
            order.is_limit_change
            and "start_date" in changes
            and changes["start_date"] != order.start_date
        )
        for field, value in changes.items():
            setattr(order, field, value)
        order.save()
        if limits_changed or start_date_changed:
            # Derived limits may have moved with an edited input. A limit
            # change is quoted again, so its recorded lines follow the cost.
            order.init_cost()
            order.save(update_fields=["cost", "old_cost", "attributes"])
        if order.type == OrderTypes.CREATE and "attributes" in changes:
            orders_utils.copy_order_options_to_resource(order)
            orders_utils.copy_order_attributes_to_resource(order)
            resource_secrets.store_submitted_secrets(
                order.resource, secrets, actor.user
            )
    return order


def check_pending_order_edit(
    *,
    order: orders_models.Order,
    actor: OrderActor,
    edit: PendingOrderEdit,
) -> CheckedOrderEdit:
    """Check an edit of a pending order: the edit as it is stored, and the
    secrets sent with it."""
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
        _check_pending_unique_options(order, changes["attributes"])
    # Checked last: limits can also be derived from new_options above.
    _check_limits_editable(order, changes)
    # After the checks above, which explain why an order's limits cannot
    # change at all.
    _check_pending_limit_increase_only(order, actor, changes)
    _check_as_placed(order, actor, changes)
    return CheckedOrderEdit(changes=changes, secrets=secrets)


def _clean_edited_attributes(order, actor, options, attributes):
    if order.type != OrderTypes.CREATE:
        return (
            strip_non_input_options(options, strip_hidden_options(options, attributes)),
            None,
        )
    # Checked as at order creation (types, pattern) and stored transformed.
    # Required options are not enforced, as an edit may send only some values.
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
    # A key sent with the edit replaces the one on the resource.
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
        # A pending change of a formula input: its limits derive from the new
        # value on the order, not the one the resource still holds.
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
        # A pending order's own options are the ones its limits derive from;
        # the resource's are a copy taken when it was created.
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
        # Only a limit change sends its limits to the backend: a plan switch
        # or an option change would write them to the resource alone, and
        # changing limits needs rights its editor may not hold. Edits cannot
        # add old_limits (keep_renewal_order_attributes).
        raise serializers.ValidationError(
            {
                "limits": _(
                    "This order does not change limits. Change them "
                    "through update_limits."
                )
            }
        )


def _clean_option_change(order, actor, attributes):
    """An option change is edited only as update_options would make it
    (``clean_option_change``), and stays a change from the options it was
    placed over."""
    stored = order.attributes or {}
    attributes = dict(attributes or {})
    if "old_options" in stored:
        attributes["old_options"] = stored["old_options"]
    else:
        attributes.pop("old_options", None)
    if "new_options" not in stored:
        # Even null: an order carrying the key executes as an option change,
        # without the backend call a plan switch makes, and changing options
        # needs rights its editor may not hold.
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
    """Keep an option change ordered as update_options orders it.

    A change of a formula input carries the limits derived from it and
    ``old_limits``; a change of other options carries neither. An edit that
    moved an order from one kind to the other would apply new limits without
    the option, or the option without its limits.
    """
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
    """An edit may not lower a limit the consumer could not lower by ordering.

    Only the limits the edit changes are checked, so an order placed by
    someone exempt from the restriction can still be edited otherwise.
    """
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
    """Run the offering type's check on the order as edited, by this actor.

    It ran at placement against the call that placed the order, which is
    where a personal access token's bindings and the requester's rights
    apply. Execution later runs with the user's own API token, so an edit
    left unchecked would take the order past both.
    """
    # A restore order runs through the create processor as well.
    if order.type not in (OrderTypes.CREATE, OrderTypes.RESTORE):
        return
    if "attributes" not in changes and "limits" not in changes:
        return
    edited = copy.copy(order)
    edited.attributes = changes.get("attributes", order.attributes)
    edited.limits = changes.get("limits", order.limits)
    orders_utils.validate_order(edited, actor.request)


def _check_pending_unique_options(order, attributes) -> None:
    # An edited create order also sets its resource's options (see
    # copy_order_options_to_resource), so both kinds are checked.
    if order.type != OrderTypes.CREATE:
        return
    orders_utils.validate_unique_order_values(
        order.offering,
        attributes,
        exclude_resource=order.resource,
        exclude_order=order,
    )


def refusal_text(error: serializers.ValidationError) -> str:
    """A refused order as one line, for a caller that records the refusal
    rather than answering with it."""

    def flatten(detail, prefix=""):
        if isinstance(detail, dict):
            for key, value in detail.items():
                yield from flatten(value, f"{prefix}{key}: ")
        elif isinstance(detail, list):
            for item in detail:
                yield from flatten(item, prefix)
        else:
            yield f"{prefix}{detail}"

    return "; ".join(flatten(error.detail))


# --------------------------------------------------------------------------
# Records and previews


def record_executed_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    resource: resources_models.Resource,
    created_by: User | None,
    type: int = OrderTypes.CREATE,
    state: int = OrderStates.DONE,
    plan: catalog_models.Plan | None = None,
    attributes: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    created: datetime.datetime | None = None,
    consumer_reviewed_by: User | None = None,
    consumer_reviewed_at: datetime.datetime | None = None,
    provider_reviewed_by: User | None = None,
    provider_reviewed_at: datetime.datetime | None = None,
    backend_id: str = "",
    error_message: str = "",
    error_traceback: str = "",
    cost: Decimal | None = None,
) -> orders_models.Order:
    """Save an order that records a change made without placing one.

    An imported or synchronised resource, a remote order mirrored here, a
    finished migration, a dry run: the change happened, or happens, outside
    the order's own lifecycle. Nothing checks or prices the order. In DONE it
    goes nowhere: the processing handlers act on orders that are pending or
    executing, which only a mirror or a dry run passes on purpose.
    """
    fields: dict[str, Any] = {
        "project": project,
        "offering": offering,
        "resource": resource,
        "type": type,
        "state": state,
        "plan": plan,
        "attributes": attributes if attributes is not None else {},
        "limits": limits if limits is not None else {},
        "created_by": created_by,
        "consumer_reviewed_by": consumer_reviewed_by,
        "consumer_reviewed_at": consumer_reviewed_at,
        "provider_reviewed_by": provider_reviewed_by,
        "provider_reviewed_at": provider_reviewed_at,
        "backend_id": backend_id,
        "error_message": error_message,
        "error_traceback": error_traceback,
    }
    if created is not None:
        fields["created"] = created
    if cost is not None:
        fields["cost"] = cost
    return orders_models.Order.objects.create(**fields)


def order_preview(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    type: int = OrderTypes.CREATE,
    created_by: User | None = None,
) -> orders_models.Order:
    """An order that is never saved, for a check that reads one: whether the
    consumer would review it, or the slug it would get."""
    return orders_models.Order(
        project=project, offering=offering, type=type, created_by=created_by
    )
