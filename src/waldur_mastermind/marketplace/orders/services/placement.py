"""Placing and editing pending orders (#1489), and the types their callers
pass: who places an order, which checks it skips and what was checked.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
from decimal import Decimal
from typing import Any, TypedDict, cast

from django.core import exceptions as django_exceptions
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions as rf_exceptions
from rest_framework import serializers
from rest_framework.request import Request

from waldur_core.core.models import User
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_checks
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.orders.previews import Preview
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_secrets as resource_secrets
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.utils import parse_date


@dataclasses.dataclass(frozen=True)
class OrderActor:
    """Who places or edits an order."""

    user: User
    call: Request | None = None

    @classmethod
    def from_request(cls, request: Request) -> OrderActor:
        return cls(user=cast(User, request.user), call=request)

    @classmethod
    def system(cls, user: User) -> OrderActor:
        return cls(user=user)

    @property
    def request(self) -> Request:
        if self.call is None:
            raise RuntimeError(
                "A check that reads the caller's request ran for a system "
                "actor. Skip it (OrderCheckSkip) where the order is placed."
            )
        return self.call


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


class EndDate(enum.Enum):
    """Where a new resource's end date comes from, when not given as a date."""

    FROM_ATTRIBUTES = "from-attributes"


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


class OrderStage(enum.Enum):
    """The stages an order is placed through, in the order they run."""

    # check_new_order: the offering, plan and order form values of a new
    # resource; then, when placing it, its unique values under their lock.
    ORDER_FORM = "order_form"
    # build_new_resource: pricing the new resource, which asks the cost
    # policies whether it may be created.
    RESOURCE = "resource"
    # check_order: organization and project state, offering availability and
    # access, terms of service and the offering type's own validation.
    ORDER = "order"
    # check_quotas: the plugins' quotas on a new resource.
    QUOTAS = "quotas"


# What a stage refuses an order with: what REST answers 400, 403 or 409 with.
ORDER_REFUSALS = (
    rf_exceptions.APIException,
    django_exceptions.ValidationError,
    django_exceptions.PermissionDenied,
)


@dataclasses.dataclass(frozen=True)
class OrderDraft:
    """The order the stages built, unsaved unless placed, the stages that
    passed and the one that refused it, if any, and, for a preview, the checks
    it left out (``Preview.skipped_checks``).

    ``order`` is None when a stage refused it before it was built.
    """

    order: orders_models.Order | None
    passed: tuple[OrderStage, ...]
    refused: OrderStage | None = None
    error: Exception | None = None
    skipped_checks: tuple[str, ...] = ()

    @property
    def accepted(self) -> bool:
        return self.refused is None


class _Run(enum.Enum):
    """How far ``_run_stages`` goes, and what it does with a refusal."""

    # Lock, save the new resource, and raise the refusal.
    PLACE = "place"
    # Neither lock nor save, and raise the refusal.
    DRAFT = "draft"
    # Neither lock nor save, and report the refusal in the OrderDraft.
    PREVIEW = "preview"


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
    """Check, price and save an order, with the resource it creates."""
    builds_resource = resource is None
    with transaction.atomic():
        draft = _run_stages(
            _Run.PLACE,
            project=project,
            offering=offering,
            actor=actor,
            type=type,
            plan=plan,
            old_plan=old_plan,
            resource=resource,
            attributes=attributes,
            limits=limits,
            spending_limits=spending_limits,
            start_date=start_date,
            request_comment=request_comment,
            attachment=attachment,
            accepting_terms_of_service=accepting_terms_of_service,
            created_by=created_by,
            placed_automatically=placed_automatically,
            consumer_reviewed_by=consumer_reviewed_by,
            state=state,
            cost=cost,
            resource_name=resource_name,
            resource_slug=resource_slug,
            end_date=end_date,
            checked=checked,
            skip=skip,
        )
        order = cast(orders_models.Order, draft.order)
        order.save()
        if builds_resource:
            resource_secrets.store_submitted_secrets(
                order.resource, option_secrets, actor.user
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
    preview: Preview | None = None,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> orders_models.Order:
    """The order ``place_order`` would place on ``resource``, unsaved. Raises
    what placing it would.

    Given a ``preview``, the order is only previewed: checks that would call
    the backend are left out and named in it, and checks record nothing (see
    ``orders.previews``).
    """
    draft = _run_stages(
        _Run.DRAFT,
        project=resource.project,
        offering=resource.offering,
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
        accepting_terms_of_service=accepting_terms_of_service,
        created_by=created_by,
        placed_automatically=placed_automatically,
        consumer_reviewed_by=consumer_reviewed_by,
        cost=cost,
        preview=preview,
        skip=skip,
    )
    return cast(orders_models.Order, draft.order)


def preview_new_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: OrderActor,
    plan: catalog_models.Plan | None = None,
    attributes: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    spending_limits: dict[str, Any] | None = None,
    start_date: datetime.date | None = None,
    accepting_terms_of_service: bool = False,
    resource_name: str | None = None,
    resource_slug: str = "",
    end_date: datetime.date | None | EndDate = EndDate.FROM_ATTRIBUTES,
    checked: CheckedNewOrder | None = None,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> OrderDraft:
    """The order ``place_order`` would place for a new resource, through the
    same stages, locking and saving nothing, with the stage that refuses it
    reported rather than raised, and the checks it left out (see
    ``orders.previews``).

    The order is priced once built, refused or not. Given ``checked``, the
    order form is not checked again.
    """
    return _run_stages(
        _Run.PREVIEW,
        project=project,
        offering=offering,
        actor=actor,
        plan=plan,
        attributes=attributes,
        limits=limits,
        spending_limits=spending_limits,
        start_date=start_date,
        accepting_terms_of_service=accepting_terms_of_service,
        resource_name=resource_name,
        resource_slug=resource_slug,
        end_date=end_date,
        checked=checked,
        preview=Preview(),
        skip=skip,
    )


def _run_stages(
    run: _Run,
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
    checked: CheckedNewOrder | None = None,
    preview: Preview | None = None,
    skip: OrderCheckSkip = OrderCheckSkip.NONE,
) -> OrderDraft:
    """The one sequence of stages ``place_order``, ``draft_order`` and
    ``preview_new_order`` run, building a new resource when given none.

    Only ``_Run.PLACE`` takes the locks and saves the new resource, which the
    checks after it then see saved; the order itself is left to the caller to
    save. A refusal stops the stages; it is raised, or reported under
    ``_Run.PREVIEW``. The order is priced once built.
    """
    attributes = dict(attributes or {})
    builds_resource = resource is None
    if builds_resource and type != OrderTypes.CREATE:
        raise ValueError("Only a create order builds its resource.")
    passed: list[OrderStage] = []
    order = None
    stage = OrderStage.ORDER_FORM
    try:
        if resource is None:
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
                passed.append(stage)
            attributes = dict(checked.attributes)
            if run is _Run.PLACE:
                orders_unique_options.lock_offering_for_unique_options(
                    offering,
                    (offering.options or {}).get("options"),
                    (offering.resource_options or {}).get("options"),
                )
                orders_utils.validate_unique_order_values(offering, attributes)
                catalog_releases.lock_release(
                    offering, catalog_releases.release_of(attributes)
                )

            stage = OrderStage.RESOURCE
            resource = build_new_resource(
                project=project,
                offering=offering,
                actor=actor,
                plan=plan,
                attributes=attributes,
                limits=limits,
                spending_limits=checked.spending_limits,
                start_date=start_date,
                name=resource_name,
                slug=resource_slug,
                end_date=end_date,
            )
            if run is _Run.PLACE:
                resource.save()
            passed.append(stage)

        stage = OrderStage.ORDER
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
            preview=preview,
        )
        passed.append(stage)

        if builds_resource and not skip & OrderCheckSkip.QUOTAS:
            stage = OrderStage.QUOTAS
            check_quotas(order, actor, preview=preview)
            passed.append(stage)
    except ORDER_REFUSALS as error:
        if run is not _Run.PREVIEW:
            raise
        refused: OrderStage | None = stage
        refusal: Exception | None = error
    else:
        refused = refusal = None
    if order is not None:
        _price(order, cost)
    skipped = tuple(preview.skipped_checks) if preview is not None else ()
    return OrderDraft(order, tuple(passed), refused, refusal, skipped)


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
        order.attachment.name = attachment
    elif attachment:
        order.attachment = attachment
    if (
        consumer_reviewed_by is not None
        and not orders_permissions.order_is_held_for_purchase_order(order)
    ):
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
    resource = resources_models.Resource(
        project=project,
        offering=offering,
        plan=plan,
        limits=limits or {},
        spending_limits=spending_limits or {},
        attributes=attributes,
        name=name if name is not None else attributes.get("name") or "",
        slug=slug or "",
        options=catalog_releases.with_ordered_release(
            orders_utils.resource_options_from_attributes(offering, attributes),
            attributes,
        ),
    )
    if end_date is EndDate.FROM_ATTRIBUTES:
        end_date = resources_utils.validate_end_date(
            offering,
            timezone.localdate(resource.created),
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
    cleaned_attrs, cleaned_limits = order_checks.check_new_order_values(
        project=project,
        offering=offering,
        actor=actor,
        plan=plan,
        attributes=attributes,
        spending_limits=spending_limits,
        start_date=start_date,
        accepting_terms_of_service=accepting_terms_of_service,
        skip=skip,
        skip_cls=OrderCheckSkip,
    )
    # A caller that settled the order form elsewhere may leave the release out.
    release_version = catalog_releases.release_of(cleaned_attrs)
    if release_version or not skip & OrderCheckSkip.ORDER_FORM:
        cleaned_attrs = catalog_releases.with_new_order_release(offering, cleaned_attrs)
    return CheckedNewOrder(cleaned_attrs, cleaned_limits)


def offering_requires_start_date(offering: catalog_models.Offering) -> bool:
    return order_checks.offering_requires_start_date(offering)


def validate_prepaid_duration_against_component(
    duration_in_months: int, component: Any, field_name: str
) -> None:
    order_checks.validate_prepaid_duration_against_component(
        duration_in_months, component, field_name
    )


def check_order(
    order: orders_models.Order,
    actor: OrderActor,
    *,
    accepting_terms_of_service: bool,
    checks_limits: bool,
    skip: OrderCheckSkip,
    preview: Preview | None = None,
) -> None:
    order_checks.check_placed_order(
        order,
        actor,
        accepting_terms_of_service=accepting_terms_of_service,
        checks_limits=checks_limits,
        skip=skip,
        skip_cls=OrderCheckSkip,
        preview=preview,
    )


def check_availability(order: orders_models.Order) -> None:
    order_checks.check_availability(order)


def confirm_offering_consent(
    order: orders_models.Order,
    actor: OrderActor,
    accepting_terms_of_service: bool,
    preview: Preview | None = None,
) -> None:
    order_checks.confirm_offering_consent(
        order, actor, accepting_terms_of_service, preview=preview
    )


def check_quotas(
    order: orders_models.Order, actor: OrderActor, preview: Preview | None = None
) -> None:
    order_checks.check_quotas(order, actor, plugins.manager, preview=preview)


def update_pending_order(
    *,
    order: orders_models.Order,
    actor: OrderActor,
    edit: PendingOrderEdit | CheckedOrderEdit,
) -> orders_models.Order:
    if not isinstance(edit, CheckedOrderEdit):
        edit = check_pending_order_edit(order=order, actor=actor, edit=edit)
    changes, secrets = edit.changes, edit.secrets
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        if locked.state != order.state or locked.modified != order.modified:
            raise serializers.ValidationError(
                _("The order has changed. Reload it and try again.")
            )
        if "attributes" in changes:
            orders_unique_options.lock_offering_for_unique_options(
                order.offering,
                (order.offering.options or {}).get("options"),
                (order.offering.resource_options or {}).get("options"),
            )
            order_checks.check_pending_unique_options(order, changes["attributes"])
            if order.type == OrderTypes.CREATE:
                version = catalog_releases.release_of(changes["attributes"])
                catalog_releases.lock_release(order.offering, version)
            new_options = changes["attributes"].get("new_options")
            if (
                order.type == OrderTypes.UPDATE
                and new_options is not None
                and new_options != (order.attributes or {}).get("new_options")
            ):
                clean_option_change(order, new_options, user=actor.user)
        limits_changed = "limits" in changes and changes["limits"] != order.limits
        start_date_changed = (
            order.is_limit_change
            and "start_date" in changes
            and changes["start_date"] != order.start_date
        )
        for field, value in changes.items():
            setattr(order, field, value)
        order.save()
        if limits_changed or start_date_changed:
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
    changes, secrets = order_checks.clean_pending_order_edit(
        order=order, actor=actor, changes=dict(edit)
    )
    return CheckedOrderEdit(changes=changes, secrets=secrets)


def refusal_text(error: serializers.ValidationError) -> str:
    return order_checks.flatten_refusal_text(error.detail)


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
    state: int | None = None,
) -> orders_models.Order:
    fields: dict[str, Any] = {
        "project": project,
        "offering": offering,
        "type": type,
        "created_by": created_by,
    }
    if state is not None:
        fields["state"] = state
    return orders_models.Order(**fields)
