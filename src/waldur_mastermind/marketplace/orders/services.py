"""The one way to place, edit, review, execute and settle marketplace orders.

Every ``Order`` row is built here (``scripts/marketplace_metrics.py``, M1,
fails CI on any other), and every post-creation transition of ``Order.state``
passes through one of the commands below:

- Placement & edits: ``place_order``, ``draft_order``, ``update_pending_order``,
  ``record_executed_order``, ``order_preview``.
- Review & control: ``advance_new_order``, ``approve_by_consumer``,
  ``confirm_pending_terminate_order``, ``try_apply_auto_approval``,
  ``approve_by_project``, ``approve_by_provider``, ``reject_by_consumer``,
  ``reject_by_provider``, ``cancel_order``, ``retry_order``,
  ``set_order_provider_info``, ``set_order_consumer_info``.
- Execution & settlement: ``start_order_execution``, ``complete_order``,
  ``fail_order``, ``cancel_executing_order``, ``sync_order_state``,
  ``sync_resource_state``.

Every command that locks an ``Order`` locks its ``Resource`` first and the
``Order`` second (``order_checks.lock_resource_then_order``), including
commands that only mean to change the order: saving an order fires receivers
that write its resource, so a command holding the order alone would wait on the
resource while settlement, holding the resource, waits on the order.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import logging
from collections.abc import Collection
from decimal import Decimal
from typing import Any, Literal, TypedDict, cast

from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import serializers
from rest_framework.request import Request

from waldur_core.core import events as domain_events
from waldur_core.core.enums import CoreStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.logging import event_logger
from waldur_core.logging.enums import EventType
from waldur_core.structure import models as structure_models
from waldur_mastermind.marketplace import hooks, plugins
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.enums import (
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import events as orders_events
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_approval, order_checks
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import tasks as orders_tasks
from waldur_mastermind.marketplace.orders import unique_options as orders_unique_options
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders.option_changes import clean_option_change
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_secrets as resource_secrets
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.utils import parse_date

logger = logging.getLogger(__name__)


class _UnsetType:
    pass


UNSET = _UnsetType()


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


# --------------------------------------------------------------------------
# Placing and editing pending orders (#1489)
# --------------------------------------------------------------------------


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
            orders_unique_options.lock_offering_for_unique_options(
                offering,
                (offering.options or {}).get("options"),
                (offering.resource_options or {}).get("options"),
            )
            orders_utils.validate_unique_order_values(offering, attributes)
            catalog_releases.lock_release(
                offering, catalog_releases.release_of(attributes)
            )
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
    """The order ``place_order`` would place on ``resource``, unsaved."""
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
) -> None:
    order_checks.check_placed_order(
        order,
        actor,
        accepting_terms_of_service=accepting_terms_of_service,
        checks_limits=checks_limits,
        skip=skip,
        skip_cls=OrderCheckSkip,
    )


def check_availability(order: orders_models.Order) -> None:
    order_checks.check_availability(order)


def confirm_offering_consent(
    order: orders_models.Order,
    actor: OrderActor,
    accepting_terms_of_service: bool,
) -> None:
    order_checks.confirm_offering_consent(order, actor, accepting_terms_of_service)


def check_quotas(order: orders_models.Order, actor: OrderActor) -> None:
    order_checks.check_quotas(order, actor, plugins.manager)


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


# --------------------------------------------------------------------------
# Review & control commands (#1490)
# --------------------------------------------------------------------------


def _transition_from_consumer_approval(
    order: orders_models.Order, reviewer: User | None
) -> str:
    orders_tasks.notify_about_new_order_on_commit(order)
    next_state = orders_utils.next_order_state(order)

    if next_state == OrderStates.PENDING_PROJECT:
        order.state = OrderStates.PENDING_PROJECT
        order.save(update_fields=["state"])
        return "pending_project"

    if next_state == OrderStates.PENDING_PROVIDER:
        order.state = OrderStates.PENDING_PROVIDER
        order.save(update_fields=["state"])
        order_uuid = order.uuid
        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
        )
        return "pending_provider"

    if next_state == OrderStates.PENDING_START_DATE:
        order.state = OrderStates.PENDING_START_DATE
        order.save(update_fields=["state"])
        logger.info(
            "Order %s (%s) is pending start date %s.",
            order,
            order.pk,
            order.start_date,
        )
        return "pending_start_date"

    order.set_state_executing()
    order.save(update_fields=["state"])
    logger.info(
        "Processing order %s (%s) after consumer approval, resource %s",
        order,
        order.pk,
        order.resource,
    )
    orders_tasks.process_order_on_commit(
        order, reviewer or orders_utils.get_order_processing_user(order)
    )
    return "executing"


def advance_new_order(*, order: orders_models.Order) -> str:
    """Route a newly placed order that skips consumer review."""
    if getattr(order, "consumer_reviewed_by_id", None) is None:
        order.review_by_consumer(order.created_by)
    next_state = orders_utils.next_order_state(order)
    if next_state in (OrderStates.PENDING_PROJECT, OrderStates.PENDING_START_DATE):
        order.state = next_state
        order.save(update_fields=["state"])
        return (
            "pending_project"
            if next_state == OrderStates.PENDING_PROJECT
            else "pending_start_date"
        )
    if next_state == OrderStates.EXECUTING:
        order.set_state_executing()
        order.save()
        logger.info(
            "Processing order %s (%s) without approvals, resource %s",
            order,
            order.pk,
            order.resource,
        )
        orders_tasks.process_order_on_commit(
            order, orders_utils.get_order_processing_user(order)
        )
        return "executing"

    order.state = OrderStates.PENDING_PROVIDER
    order.save(update_fields=["state"])
    order_uuid = order.uuid
    transaction.on_commit(
        lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
    )
    return "pending_provider"


def approve_by_consumer(*, order: orders_models.Order, reviewer: User) -> str:
    """Approve an order awaiting consumer review under a row lock."""
    if orders_permissions.order_is_held_for_purchase_order(order):
        raise serializers.ValidationError(_("Purchase order is required for approval."))

    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order, ("project", "offering", "plan")
        )
        if locked.state != OrderStates.PENDING_CONSUMER:
            raise serializers.ValidationError(
                _("Order is not pending consumer review.")
            )
        if orders_permissions.order_is_held_for_purchase_order(locked):
            raise serializers.ValidationError(
                _("Purchase order is required for approval.")
            )
        locked.review_by_consumer(reviewer)
        outcome = _transition_from_consumer_approval(locked, reviewer)
        order_checks.sync_order_in_memory(order, locked)
        return outcome


def confirm_pending_terminate_order(
    order: orders_models.Order, reviewer: User
) -> orders_models.Order:
    """Confirm an existing pending-consumer termination order."""
    if order.type != OrderTypes.TERMINATE:
        raise serializers.ValidationError(_("Order is not a termination order."))
    if order.state != OrderStates.PENDING_CONSUMER:
        raise serializers.ValidationError(_("Order is not pending consumer review."))
    approve_by_consumer(order=order, reviewer=reviewer)
    return order


def try_apply_auto_approval(order_pk: int) -> bool:
    """Lock the order and its project/organization auto-approval rule, re-check
    eligibility, and approve on the consumer side if eligible."""
    with transaction.atomic():
        try:
            order = order_checks.lock_resource_then_order(
                orders_models.Order.objects.only("pk", "resource").get(pk=order_pk),
                ("project", "project__customer", "offering", "plan"),
            )[0]
        except (orders_models.Order.DoesNotExist, IncorrectStateException):
            return False

        if order.state != OrderStates.PENDING_CONSUMER:
            return False

        rule, monthly = order_approval.eligible_rule(order)
        if rule is None or monthly is None:
            return False

        is_customer_rule = isinstance(rule, orders_models.CustomerOrderAutoApproval)
        locked_rule = (
            type(rule)
            .objects.select_for_update(of=("self",))
            .select_related(
                "created_by", "customer" if is_customer_rule else "project__customer"
            )
            .filter(pk=rule.pk, enabled=True)
            .first()
        )
        if locked_rule is None:
            return False

        current = order_approval.effective_rule(order.project)
        if (
            current is None
            or type(current) is not type(locked_rule)
            or current.pk != locked_rule.pk
        ):
            return False
        if monthly > locked_rule.monthly_cost_limit:
            return False
        if locked_rule.created_by is None:
            return False

        if isinstance(locked_rule, orders_models.CustomerOrderAutoApproval):
            setattr(order, "auto_approved_by_customer_rule", locked_rule)
        else:
            setattr(order, "auto_approved_by_rule", locked_rule)
        order.auto_approved_cost_limit_snapshot = locked_rule.monthly_cost_limit
        order.save(
            update_fields=[
                "auto_approved_by_rule",
                "auto_approved_by_customer_rule",
                "auto_approved_cost_limit_snapshot",
            ]
        )
        order.review_by_consumer(locked_rule.created_by)
        _transition_from_consumer_approval(order, locked_rule.created_by)
        return True


def approve_by_project(
    *,
    order: orders_models.Order,
    reviewer: User | None = None,
    system_robot: User | None = None,
) -> str | None:
    """Advance a ``PENDING_PROJECT`` order once its project becomes active."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order,
            ("project", "offering", "plan", "created_by", "consumer_reviewed_by"),
        )
        if locked.state != OrderStates.PENDING_PROJECT:
            return None

        next_state = orders_utils.next_order_state(locked)
        if next_state == OrderStates.PENDING_PROJECT:
            return "pending_project"

        if next_state == OrderStates.PENDING_START_DATE:
            locked.state = OrderStates.PENDING_START_DATE
            locked.save(update_fields=["state"])
            order_checks.sync_order_in_memory(order, locked)
            return "pending_start_date"

        if next_state == OrderStates.EXECUTING:
            locked.set_state_executing()
            locked.save(update_fields=["state"])
            actor_user = reviewer or orders_utils.get_order_processing_user(
                locked, system_robot
            )
            orders_tasks.process_order_on_commit(locked, actor_user)
            order_checks.sync_order_in_memory(order, locked)
            return "executing"

        locked.state = OrderStates.PENDING_PROVIDER
        locked.save(update_fields=["state"])
        order_uuid = locked.uuid
        transaction.on_commit(
            lambda: orders_tasks.notify_provider_about_pending_order.delay(order_uuid)
        )
        order_checks.sync_order_in_memory(order, locked)
        return "pending_provider"


def approve_by_provider(
    *,
    order: orders_models.Order,
    reviewer: User,
    provider_attributes: dict[str, Any] | None = None,
) -> str:
    """Approve a ``PENDING_PROVIDER`` order under a row lock, validating and
    applying any provider-supplied attributes."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order, ("project", "offering", "plan", "resource")
        )
        if locked.state != OrderStates.PENDING_PROVIDER:
            raise IncorrectStateException(
                _("Order is no longer pending provider review.")
            )

        order_checks.apply_provider_approval_attributes(locked, provider_attributes)
        locked.review_by_provider(reviewer)

        if (
            orders_utils.next_order_state(locked, provider_reviewed=True)
            == OrderStates.PENDING_START_DATE
        ):
            locked.state = OrderStates.PENDING_START_DATE
            locked.save(update_fields=["state"])
            logger.info(
                "Order %s (%s) is pending start date %s after provider approval.",
                locked,
                locked.pk,
                locked.start_date,
            )
            order_checks.sync_order_in_memory(order, locked)
            return "pending_start_date"

        locked.set_state_executing()
        locked.save(update_fields=["state"])
        logger.info(
            "Processing order %s (%s) after provider approval, resource %s",
            locked,
            locked.pk,
            locked.resource,
        )
        orders_tasks.process_order_on_commit(locked, reviewer)
        order_checks.sync_order_in_memory(order, locked)
        return "executing"


def reject_by_consumer(
    *,
    order: orders_models.Order,
    reviewer: User,
    comment: str = "",
    error_message: str = "",
    error_traceback: str = "",
) -> orders_models.Order:
    """Reject a ``PENDING_CONSUMER`` order under a row lock."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(
            order,
            ("project", "project__customer", "offering", "created_by"),
        )
        if locked.state != OrderStates.PENDING_CONSUMER:
            raise IncorrectStateException(
                _("Order is no longer pending consumer review.")
            )
        if orders_permissions.order_should_not_be_reviewed_by_consumer(locked):
            raise serializers.ValidationError(
                "Review of order by consumer is not required."
            )
        if locked.consumer_reviewed_by is not None:
            raise serializers.ValidationError("Order is already reviewed by consumer.")
        locked.error_message = error_message
        locked.error_traceback = error_traceback
        locked.consumer_rejection_comment = comment
        locked.review_by_consumer(reviewer)
        locked.reject()
        locked.save()
        order_checks.sync_order_in_memory(order, locked)
    return locked


def reject_by_provider(
    *,
    order: orders_models.Order,
    reviewer: User,
    comment: str = "",
) -> orders_models.Order:
    """Reject a ``PENDING_PROVIDER`` order under a row lock."""
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        if locked.state != OrderStates.PENDING_PROVIDER:
            raise IncorrectStateException(
                _("Order is no longer pending provider review.")
            )
        locked.provider_rejection_comment = comment
        locked.review_by_provider(reviewer)
        locked.reject()
        locked.save()
        order_checks.sync_order_in_memory(order, locked)
    return locked


def cancel_order(
    *,
    order: orders_models.Order,
    actor: User | None = None,
    termination_comment: str | None = None,
) -> orders_models.Order:
    """Cancel a pending or executing order under a row lock."""
    del actor
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        if locked.state in OrderStates.TERMINAL_STATES:
            raise IncorrectStateException(_("Order is already finished."))
        locked.cancel(termination_comment=termination_comment)
        update_fields = ["state"]
        if termination_comment:
            update_fields.append("termination_comment")
        locked.save(update_fields=update_fields)
        order_checks.sync_order_in_memory(order, locked)
    return locked


def retry_order(*, order: orders_models.Order, actor: User) -> orders_models.Order:
    """Reset an erred order and its resource (locking Resource then Order) and
    re-dispatch processing on commit."""
    with transaction.atomic():
        locked, resource = order_checks.lock_resource_then_order(order)
        if resource is None:
            raise serializers.ValidationError(_("Order has no resource to retry."))
        if locked.state != OrderStates.ERRED:
            raise serializers.ValidationError(
                _("Order must be in erred state to retry.")
            )
        try:
            if locked.type == OrderTypes.CREATE:
                resource.set_state_creating()
            elif locked.type == OrderTypes.UPDATE:
                resource.set_state_updating()
            elif locked.type == OrderTypes.TERMINATE:
                resource.set_state_terminating()
            else:
                raise serializers.ValidationError(
                    _("Retry is not supported for %(type)s orders.")
                    % {"type": locked.get_type_display()}
                )
        except TransitionNotAllowed:
            raise serializers.ValidationError(
                _("Cannot retry: resource state %(state)s does not allow transition.")
                % {"state": resource.get_state_display()}
            )

        resource.error_message = ""
        resource.error_traceback = ""
        resource.save(update_fields=["state", "error_message", "error_traceback"])

        locked.set_state_executing()
        locked.error_message = ""
        locked.error_traceback = ""
        locked.completed_at = None
        locked.save(
            update_fields=[
                "state",
                "error_message",
                "error_traceback",
                "completed_at",
            ]
        )
        orders_tasks.process_order_on_commit(locked, actor)
        order_checks.sync_resource_in_memory(order.resource, resource)
        order_checks.sync_order_in_memory(order, locked)
    return locked


def _set_order_party_info(
    order: orders_models.Order,
    updates: list[tuple[str, Any]],
    attachment_field: str,
    notify_task: Any,
    action: Literal["provider_info_set", "consumer_info_set"],
) -> orders_models.Order:
    with transaction.atomic():
        locked, _resource = order_checks.lock_resource_then_order(order)
        update_fields: list[str] = []
        for field, value in updates:
            if isinstance(value, _UnsetType):
                continue
            if field == attachment_field and getattr(locked, attachment_field):
                getattr(locked, attachment_field).delete(save=False)
            setattr(locked, field, value)
            update_fields.append(field)
        if update_fields:
            locked.save(update_fields=update_fields)
        order_uuid_hex = locked.uuid.hex
        domain_events.publish(orders_events.OrderInfoSet(order=locked, action=action))
        transaction.on_commit(lambda: notify_task.delay(order_uuid_hex))
        order_checks.sync_order_in_memory(order, locked)
    return locked


def set_order_provider_info(
    *,
    order: orders_models.Order,
    provider_message: str | _UnsetType = UNSET,
    provider_message_url: str | _UnsetType = UNSET,
    provider_message_attachment: Any = UNSET,
) -> orders_models.Order:
    """Save provider-to-consumer message fields and schedule consumer notification."""
    return _set_order_party_info(
        order,
        [
            ("provider_message", provider_message),
            ("provider_message_url", provider_message_url),
            ("provider_message_attachment", provider_message_attachment),
        ],
        "provider_message_attachment",
        orders_tasks.notify_consumer_about_provider_info,
        "provider_info_set",
    )


def set_order_consumer_info(
    *,
    order: orders_models.Order,
    consumer_message: str | _UnsetType = UNSET,
    consumer_message_attachment: Any = UNSET,
) -> orders_models.Order:
    """Save consumer-to-provider message fields and schedule provider notification."""
    return _set_order_party_info(
        order,
        [
            ("consumer_message", consumer_message),
            ("consumer_message_attachment", consumer_message_attachment),
        ],
        "consumer_message_attachment",
        orders_tasks.notify_provider_about_consumer_info,
        "consumer_info_set",
    )


# --------------------------------------------------------------------------
# Execution & unified settlement commands (#1490)
# --------------------------------------------------------------------------


def start_order_execution(
    *,
    order: orders_models.Order,
    actor: User | None = None,
    dispatch: bool = False,
    update_resource_state: bool = False,
    from_states: Collection[int] | None = None,
) -> orders_models.Order:
    """Transition an order to ``EXECUTING`` (locking Resource then Order) and
    optionally queue processor execution.

    ``from_states`` narrows the states the order may start from, re-checked
    under the lock; an order outside them, or one the transition does not
    allow, is refused with ``IncorrectStateException``.
    """
    with transaction.atomic():
        locked, locked_resource = order_checks.lock_resource_then_order(order)
        try:
            if from_states is not None and locked.state not in from_states:
                raise TransitionNotAllowed()
            locked.set_state_executing()
        except TransitionNotAllowed:
            raise IncorrectStateException(
                _("Order in state %(state)s cannot start executing.")
                % {"state": getattr(locked, "get_state_display")()}
            )
        locked.save(update_fields=["state"])

        if update_resource_state and locked_resource is not None:
            if locked.type == OrderTypes.UPDATE:
                locked_resource.set_state_updating()
                locked_resource.save(update_fields=["state"])
            elif locked.type == OrderTypes.TERMINATE:
                locked_resource.set_state_terminating()
                locked_resource.save(update_fields=["state"])
            order_checks.sync_resource_in_memory(order.resource, locked_resource)

        if dispatch:
            orders_tasks.process_order_on_commit(
                locked, actor or orders_utils.get_order_processing_user(locked)
            )
        order_checks.sync_order_in_memory(order, locked)
    return locked


def complete_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    output: str | None = None,
    actor: User | None = None,
    validate: bool = False,
) -> orders_models.Order | None:
    """Single settlement coordinator for ``CREATE``, ``RESTORE``, ``UPDATE`` and
    ``TERMINATE`` orders across sync processors and async callbacks."""
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource, order_type, validate
        )
        if resolved_type == OrderTypes.UPDATE:
            settled = _complete_update_order(resource, order, output, actor)
        elif resolved_type == OrderTypes.TERMINATE:
            settled = _complete_terminate_order(resource, order, output)
        elif resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            settled = _complete_create_or_restore_order(
                resource, order, resolved_type, output
            )
        else:
            raise ValueError(f"Unsupported order type: {resolved_type}")

        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, settled)
        return settled


def _mark_order_done(order: orders_models.Order | None, output: str | None) -> None:
    if order is None:
        return
    update_fields = ["state"]
    if output is not None:
        order.output = output
        update_fields.append("output")
    order.complete()
    order.save(update_fields=update_fields)


def _complete_create_or_restore_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    resolved_type: int,
    output: str | None,
) -> orders_models.Order | None:
    _mark_order_done(order, output)
    update_fields: list[str] = []
    if resource.state != ResourceStates.OK:
        resource.set_state_ok()
        update_fields.append("state")
    if update_fields:
        resource.save(update_fields=update_fields)

    domain_events.publish(
        orders_events.ResourceProvisioned(
            resource=resource, order=order, order_type=resolved_type
        )
    )
    message = (
        "Resource {resource_name} has been restored."
        if resolved_type == OrderTypes.RESTORE
        else "Resource {resource_name} has been created."
    )
    event_logger.emit(
        message,
        event_type=EventType.MARKETPLACE_RESOURCE_CREATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def _complete_terminate_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    output: str | None,
) -> orders_models.Order | None:
    _mark_order_done(order, output)
    if resource.state != ResourceStates.TERMINATED:
        resource.set_state_terminated()
        resource.save(update_fields=["state"])

    deleted, _ = getattr(resource, "api_keys").all().delete()
    if deleted:
        logger.info(
            "Deleted %s API key row(s) of terminated resource %s", deleted, resource
        )

    event_logger.emit(
        "Resource {resource_name} has been deleted.",
        event_type=EventType.MARKETPLACE_RESOURCE_TERMINATE_SUCCEEDED,
        event_context={"resource": resource},
        scopes=resources_log.get_resource_scopes(resource),
    )
    return order


def _complete_update_order(
    resource: resources_models.Resource,
    order: orders_models.Order | None,
    output: str | None,
    actor: User | None,
) -> orders_models.Order | None:
    if resource.state != ResourceStates.OK:
        resource.set_state_ok()

    limits_changed = False
    renewal_history: list[dict[str, Any]] | None = None
    if order is not None:
        limits_changed, renewal_history = (
            order_checks.prepare_resource_for_update_completion(resource, order, actor)
        )

    resource.save()

    if order is not None:
        if renewal_history is not None:
            hooks.handle_resource_renewal(resource, order)
            renewal_history[-1]["cost"] = (
                float(order.cost) if order.cost is not None else None
            )
            resource.save(update_fields=["attributes"])

        order.refresh_from_db(fields=["attributes", "cost", "old_cost"])
        _mark_order_done(order, output)

    emit_limits_updated = limits_changed or (
        order is not None
        and ("old_limits" in (order.attributes or {}) or renewal_history is not None)
    )
    if emit_limits_updated:
        resources_log.log_resource_limit_update_succeeded(resource)
        domain_events.publish(
            orders_events.ResourceLimitsApplied(resource=resource, order=order)
        )

    return order


def fail_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    error_message: str | None = None,
    error_traceback: str | None = None,
    validate: bool = False,
    terminate_never_provisioned: bool = False,
    mark_completed: bool = False,
    limit_update: bool = False,
    skip_if_finished: bool = False,
    resource_erred: bool = False,
) -> orders_models.Order | None:
    """Settle a failed order and its resource (locking Resource then Order).

    Given an ``Order`` that has already finished, this raises
    ``IncorrectStateException`` -- the answer a late failure report over the API
    gets. Internal callers that may race a concurrent settlement (sweeps,
    processor error paths, backend signal handlers) pass ``skip_if_finished``:
    the finished order and its resource are then left untouched and ``None`` is
    returned.

    ``resource_erred`` leaves the resource ERRED whatever the order type -- for a
    crash in Waldur's own processing, where nothing says a terminate order's
    resource is still intact (``mark_completed`` implies it).
    """
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource,
            order_type,
            validate,
            allow_pending_order=caller_order is not None,
            skip_finished=skip_if_finished,
        )
        if caller_order is not None and order is None:
            logger.info(
                "Order %s has already finished; leaving it and its resource as they are.",
                caller_order.pk,
            )
            return None
        if order is not None:
            _fail_locked_order(
                order,
                resource,
                resolved_type,
                error_message=error_message,
                error_traceback=error_traceback,
                mark_completed=mark_completed,
            )
            resource.refresh_from_db(fields=["state"])

        if not limit_update:
            order_checks.settle_failed_resource_state(
                resource,
                resolved_type,
                terminate_never_provisioned=terminate_never_provisioned,
                force_erred=mark_completed or resource_erred,
            )
        order_checks.emit_failure_event(
            resource,
            resolved_type,
            reason=(order.error_message if order else error_message)
            if terminate_never_provisioned
            else None,
            limit_update=limit_update,
        )
        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, order)
        return order


def _fail_locked_order(
    order: orders_models.Order,
    resource: resources_models.Resource,
    resolved_type: int,
    *,
    error_message: str | None,
    error_traceback: str | None,
    mark_completed: bool,
) -> None:
    if mark_completed:
        order.fail()
    else:
        order.set_state_erred()

    update_fields = ["state"]
    if error_message is not None:
        order.error_message = error_message
        update_fields.append("error_message")
    if error_traceback is not None:
        order.error_traceback = error_traceback
        update_fields.append("error_traceback")

    if (
        error_message is None
        and error_traceback is None
        and resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE)
        and resource.scope is not None
    ):
        for field in ("error_message", "error_traceback"):
            scope_val = getattr(resource.scope, field, "")
            if scope_val != getattr(order, field, ""):
                setattr(order, field, scope_val)
                update_fields.append(field)

    order.save(update_fields=update_fields)


def cancel_executing_order(
    *,
    order_or_resource: orders_models.Order | resources_models.Resource,
    order_type: int | None = None,
    validate: bool = False,
) -> orders_models.Order | None:
    """Cancel an executing order and settle its resource state (Resource then Order)."""
    caller_order = (
        order_or_resource
        if isinstance(order_or_resource, orders_models.Order)
        else None
    )
    caller_resource = (
        order_or_resource.resource
        if isinstance(order_or_resource, orders_models.Order)
        else order_or_resource
    )
    with transaction.atomic():
        resource, order, resolved_type = order_checks.lock_resource_and_executing_order(
            order_or_resource, order_type, validate
        )
        if order is not None:
            order.cancel()
            order.save(update_fields=["state"])

        if resolved_type in (OrderTypes.CREATE, OrderTypes.RESTORE):
            if resource.state != ResourceStates.TERMINATED:
                resource.set_state_terminated()
                resource.save(update_fields=["state"])
        elif resource.state != ResourceStates.OK:
            resource.set_state_ok()
            resource.save(update_fields=["state"])

        order_checks.emit_canceled_event(resource, resolved_type)
        order_checks.sync_resource_in_memory(caller_resource, resource)
        order_checks.sync_order_in_memory(caller_order, order)
        return order


def sync_order_state(
    order: orders_models.Order, new_state: int
) -> orders_models.Order | None:
    if new_state == OrderStates.DONE:
        return complete_order(order_or_resource=order.resource, order_type=order.type)
    if new_state == OrderStates.ERRED:
        return fail_order(order_or_resource=order.resource, order_type=order.type)
    if new_state == OrderStates.CANCELED:
        return cancel_executing_order(
            order_or_resource=order.resource, order_type=order.type
        )
    return None


def sync_resource_state(instance: Any, resource: resources_models.Resource) -> None:
    transition_pair = (instance.tracker.previous("state"), instance.state)
    if transition_pair == (CoreStates.CREATING, CoreStates.OK):
        complete_order(order_or_resource=resource, order_type=OrderTypes.CREATE)
    elif transition_pair in (
        (CoreStates.CREATING, CoreStates.ERRED),
        (CoreStates.CREATION_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.CREATE)
    elif transition_pair == (CoreStates.UPDATING, CoreStates.OK):
        complete_order(order_or_resource=resource, order_type=OrderTypes.UPDATE)
    elif transition_pair in (
        (CoreStates.UPDATING, CoreStates.ERRED),
        (CoreStates.UPDATE_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.UPDATE)
    elif transition_pair in (
        (CoreStates.DELETING, CoreStates.ERRED),
        (CoreStates.DELETION_SCHEDULED, CoreStates.ERRED),
    ):
        fail_order(order_or_resource=resource, order_type=OrderTypes.TERMINATE)
    elif transition_pair == (CoreStates.OK, CoreStates.ERRED):
        order_checks.resource_erred_on_backend(resource)
    elif transition_pair == (CoreStates.ERRED, CoreStates.OK):
        order_checks.resource_recovered_on_backend(resource)
