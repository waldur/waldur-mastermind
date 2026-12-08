"""Resource commands.

Transactional functions that own changes to a resource and to the requests
filed against it. A view checks permissions and parses the request, then calls
one of these; the command takes its locks, re-checks what the view checked
before it held them, and writes. As in ``orders.services``, a command that
places an order takes an ``OrderActor``, which carries the caller's request
for the checks that read it; the others take the acting user.

Order-backed commands
    Terminating, changing the limits, plan or options of, renewing,
    restoring a resource, and reallocating limits between resources, each
    place orders through ``orders.services``, which the
    provider then carries out. The command locks the resource, re-checks the
    state the view's validators accepted on an unlocked copy, and places the
    order under that lock, so two calls racing on one resource cannot both
    pass ``place_order``'s pending-order check and both place an order.
    ``place_resource_order`` and ``draft_resource_order`` are the shared
    parts, also used by the actions not yet moved here and by previews;
    ``draft_new_resource_order`` previews ordering a new resource.

Direct commands
    Moving a resource to another project, setting its end date, slug or one
    of its flags, and adjusting a prepaid resource's dates write the resource
    at once, under its lock, without an order. The flags and the slug record a
    ``reversion`` revision naming the actor.

Provider commands
    What the provider, or its site agent, reports about a resource: that it is
    OK or erred, a report and its access endpoints; and the request to unlink
    it. Each replaces what it reports
    under the resource's lock, so two reports for one resource do not
    interleave.

Backend state
    What a backend or provider plugin reports about a resource -- its state,
    name, identifiers, end date, report, attributes, options, limits,
    backend metadata, current usages, last sync timestamp and error fields --
    is mirrored onto it by ``sync_resource_from_backend``, as reported: a
    remote state is written as it is, not through the state machine, since
    the remote may move between states that no local transition links. Dict
    fields can be partially merged under the lock via ``merge``. Importing or
    registering a backend resource outside an order goes through
    ``create_resource``; removing a failed or duplicate resource goes through
    ``delete_resource``. Policy-driven flag changes and grace-period pause
    hand-overs go through ``apply_policy_flags`` and
    ``hand_over_pause_to_grace_period``. The resource is saved once, under
    its lock, so the lifecycle events ``Resource.save`` sends reach billing
    and plan periods.

Change requests
    A project member who may not change a resource's limits or end date files
    a ``ResourceLimitChangeRequest`` or ``ResourceEndDateChangeRequest``, and
    someone who may decides it here. Approving a limit change places an update
    order through ``orders.services``; approving an end date writes the date
    onto the resource, since moving it provisions nothing.

Locks
    Everything here locks the ``Resource`` before any row it then writes, the
    order ``orders.services`` keeps. Restore alone first takes the offering's
    unique-options lock, the order the options update keeps; an options update
    takes it first too. A reallocation locks all its resources in one query,
    by primary key, so two reallocations in opposite directions wait for each
    other instead of deadlocking. A decision locks
    the ``Resource`` first and the request second, the
    Resource-first order the order commands keep (``orders.services``). The
    view's ``StateValidator`` ran on an unlocked copy, so the request's state
    and everything checked against the resource are read again under the
    locks: two decisions on one request, a decision racing the author's
    cancel, or two approvals of different requests on one resource, are each
    settled by whichever commits first. A request found already decided is a
    conflict (409), as the view's own state check reports it.
"""

from __future__ import annotations

import dataclasses
import datetime
import enum
import logging
from collections.abc import Callable, Collection, Sequence
from decimal import Decimal
from typing import Any

import reversion
from django.core import exceptions as django_exceptions
from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from django_fsm import TransitionNotAllowed
from rest_framework import exceptions as rf_exceptions
from rest_framework.exceptions import ValidationError

from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_core.user_actions.models import UserAction
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import resource_changes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import limits as resources_limits
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_secrets
from waldur_mastermind.marketplace.resources import permissions as resources_permissions
from waldur_mastermind.marketplace.resources import releases as resources_releases
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils

logger = logging.getLogger(__name__)

type ChangeRequest = (
    resources_models.ResourceLimitChangeRequest
    | resources_models.ResourceEndDateChangeRequest
)

_ALREADY_DECIDED = {
    resources_models.ResourceLimitChangeRequest: _(
        "This limit change request has already been %(state)s."
    ),
    resources_models.ResourceEndDateChangeRequest: _(
        "This end date change request has already been %(state)s."
    ),
}


def _lock_pending[R: ChangeRequest](change_request: R) -> R:
    """Re-read ``change_request`` under a row lock and insist it is pending.

    The caller holds a transaction and, when it also writes the resource, has
    locked the resource first.
    """
    model = type(change_request)
    locked = model.objects.select_for_update(of=("self",)).get(pk=change_request.pk)
    if locked.state != ReviewStates.PENDING:
        raise IncorrectStateException(
            _ALREADY_DECIDED[model] % {"state": getattr(locked, "get_state_display")()}
        )
    return locked


def _lock_resource_then_pending[R: ChangeRequest](
    change_request: R,
) -> tuple[resources_models.Resource, R]:
    resource = resources_models.Resource.objects.select_for_update(of=("self",)).get(
        pk=change_request.resource.pk
    )
    locked = _lock_pending(change_request)
    # Checks and writes go to the copy read under the lock, not the one the
    # request was loaded with.
    locked.resource = resource
    return resource, locked


def _require_ok(resource: resources_models.Resource) -> None:
    if resource.state != resources_models.Resource.States.OK:
        raise ValidationError(_("Resource is not in OK state."))


def approve_limit_change_request(
    *,
    change_request: resources_models.ResourceLimitChangeRequest,
    actor: orders_services.OrderActor,
    comment: str | None = None,
) -> orders_models.Order:
    """Grant the requested limits through an update order and approve.

    Requested limits below the resource's current ones on a component that
    may only grow are refused unless the approver is exempt: the resource may
    have grown since the request was filed, turning it into a decrease. The
    exemption is decided under the lock, since which components may only
    grow follows the resource's plan, and it reads the caller's token scopes
    from ``actor``.
    """
    with transaction.atomic():
        resource, change_request = _lock_resource_then_pending(change_request)
        requested_limits = change_request.requested_limits

        _require_ok(resource)
        # Re-checked here rather than trusted from creation time: the offering
        # may have stopped accepting these while the request waited. Reject
        # and cancel stay open so such requests can still be closed out.
        if not resources_utils.offering_allows_limit_change_requests(resource.offering):
            raise ValidationError(
                _("This offering no longer accepts limit change requests.")
            )
        # Compared as they would be ordered: the server sets derived limits, so
        # a request that differs only in those, or leaves them out, changes
        # nothing.
        if resource.limits == resources_limits.validate_limits(
            requested_limits, resource.offering, resource
        ):
            raise ValidationError(
                _("Requested limits are identical to the current resource limits.")
            )
        if not orders_permissions.may_lower_increase_only_limits(
            actor.request, resource
        ):
            resources_utils.validate_requested_limit_increase_only(
                resource, requested_limits
            )

        order = resource_changes.create_limit_update_order(
            resource,
            requested_limits,
            actor,
            # Checked above on the requested limits.
            skip=orders_services.OrderCheckSkip.LIMIT_INCREASE_ONLY,
        )
        change_request.approve(actor.user, comment)
    return order


def reject_limit_change_request(
    *,
    change_request: resources_models.ResourceLimitChangeRequest,
    user: User,
    comment: str | None = None,
) -> None:
    with transaction.atomic():
        change_request = _lock_pending(change_request)
        change_request.reject(user, comment)


def cancel_limit_change_request(
    *, change_request: resources_models.ResourceLimitChangeRequest
) -> None:
    """Withdraw the request; the view admits only its author."""
    with transaction.atomic():
        change_request = _lock_pending(change_request)
        change_request.cancel()


def approve_end_date_change_request(
    *,
    change_request: resources_models.ResourceEndDateChangeRequest,
    user: User,
    comment: str | None = None,
) -> None:
    """Write the requested end date onto the resource and approve.

    The approver is recorded as the one who asked for the date, as on the
    direct path.
    """
    with transaction.atomic():
        resource, change_request = _lock_resource_then_pending(change_request)
        requested_end_date = change_request.requested_end_date

        _require_ok(resource)
        if resource.end_date == requested_end_date:
            raise ValidationError(
                _("Requested end date is identical to the current end date.")
            )
        # Re-checked here rather than trusted from creation time, for the same
        # reason the date is: the offering may have stopped accepting these
        # while the request waited -- the option turned off, or a prepaid
        # component added, which routes extensions through renewal instead.
        if not resources_utils.offering_allows_end_date_change_requests(
            resource.offering
        ):
            raise ValidationError(
                _("This offering no longer accepts end date change requests.")
            )
        # set_end_date checks the date against the resource and its offering
        # again: it may have stopped being acceptable while the request waited,
        # for instance because the project end date moved in.
        set_end_date(
            resource=resource,
            actor=user,
            message=(
                "End date of marketplace resource %(resource_name)s has been"
                " updated through an approved change request."
                " End date: %(end_date)s."
                " User: %(user)s."
            ),
            end_date=requested_end_date,
        )
        change_request.approve(user, comment)


def reject_end_date_change_request(
    *,
    change_request: resources_models.ResourceEndDateChangeRequest,
    user: User,
    comment: str | None = None,
) -> None:
    with transaction.atomic():
        change_request = _lock_pending(change_request)
        change_request.reject(user, comment)


def cancel_end_date_change_request(
    *, change_request: resources_models.ResourceEndDateChangeRequest
) -> None:
    """Withdraw the request; the view admits only its author."""
    with transaction.atomic():
        change_request = _lock_pending(change_request)
        change_request.cancel()


# --------------------------------------------------------------------------
# Order-backed commands


def ensure_operations_allowed(resource: resources_models.Resource) -> None:
    """Refuse any change to a resource of an unavailable offering."""
    if resource.offering.state == OfferingStates.UNAVAILABLE:
        raise ValidationError(_("Offering is unavailable."))


def _order_fields(
    actor: orders_services.OrderActor,
    *,
    accepting_terms_of_service: bool,
    order_author: User | None,
    order_type: int | None,
    cost: Decimal | None,
) -> dict[str, Any]:
    """What an order for an action on a resource takes from its caller.

    An order for somebody else (``order_author``) carries the consumer
    approval of the actor, recorded up front as proposal allocation does: the
    decision was taken elsewhere -- an end date reached, a cost policy fired
    -- and the person named holds no role to approve with, so the order would
    sit in PENDING_CONSUMER and mail every approver on the project about
    something the robot force-approves moments later. Such an order is marked
    ``placed_automatically``: ``created_by`` says who it is for, and
    ``utils.get_order_processing_user`` keeps the work on the actor. A
    one-time charge, such as a renewal fee or a plan's switch price, is the
    ``cost`` of an update order.
    """
    fields: dict[str, Any] = {
        "actor": actor,
        "accepting_terms_of_service": accepting_terms_of_service,
    }
    if order_author is not None:
        fields.update(
            created_by=order_author,
            placed_automatically=True,
            consumer_reviewed_by=actor.user,
        )
    if order_type == OrderTypes.UPDATE and cost is not None:
        fields["cost"] = cost
    return fields


def place_resource_order(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    accepting_terms_of_service: bool = False,
    order_author: User | None = None,
    cost: Decimal | None = None,
    **order: Any,
) -> orders_models.Order:
    """Place an order for an action on ``resource``.

    ``order`` is what ``orders.services.place_order`` takes beyond the
    project, offering and resource. A command calls this under its resource
    lock; the actions not yet moved here call it directly.
    """
    ensure_operations_allowed(resource)
    return orders_services.place_order(
        project=resource.project,
        offering=resource.offering,
        resource=resource,
        **_order_fields(
            actor,
            accepting_terms_of_service=accepting_terms_of_service,
            order_author=order_author,
            order_type=order.get("type"),
            cost=cost,
        ),
        **order,
    )


def draft_resource_order(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    accepting_terms_of_service: bool = False,
    order_author: User | None = None,
    cost: Decimal | None = None,
    preview_skipped_checks: list[str] | None = None,
    **order: Any,
) -> orders_models.Order:
    """The order ``place_resource_order`` would place, checked and priced but
    not saved. Raises what placing it would.

    ``preview_skipped_checks`` marks the order as only previewed: checks that
    would call the backend are left out and named in that list (see
    ``BaseOrderProcessor.skip_in_preview``).
    """
    ensure_operations_allowed(resource)
    return orders_services.draft_order(
        resource=resource,
        preview_skipped_checks=preview_skipped_checks,
        **_order_fields(
            actor,
            accepting_terms_of_service=accepting_terms_of_service,
            order_author=order_author,
            order_type=order.get("type"),
            cost=cost,
        ),
        **order,
    )


class NewOrderStage(enum.Enum):
    """The stages ``place_order`` runs on a new resource, in their order."""

    ORDER_FORM = "order_form"  # check_new_order: offering, plan, form values
    # build_new_resource: pricing, which asks the cost policies whether the
    # resource may be created.
    RESOURCE = "resource"
    ORDER = "order"  # check_order: project, offering, terms, offering type
    QUOTAS = "quotas"  # check_quotas: the plugins' quotas on the resource


# What a stage refuses an order with: what REST answers 400, 403 or 409 with.
ORDER_REFUSALS = (
    rf_exceptions.APIException,
    django_exceptions.ValidationError,
    django_exceptions.PermissionDenied,
)


@dataclasses.dataclass(frozen=True)
class NewOrderDraft:
    """The order ``place_order`` would place for a new resource, unsaved, the
    stages it passed and the one that refused it; no order if refused unbuilt."""

    order: orders_models.Order | None
    passed: tuple[NewOrderStage, ...]
    refused: NewOrderStage | None = None
    error: Exception | None = None

    @property
    def accepted(self) -> bool:
        return self.refused is None


def draft_new_resource_order(
    *,
    project: structure_models.Project,
    offering: catalog_models.Offering,
    actor: orders_services.OrderActor,
    plan: catalog_models.Plan | None = None,
    attributes: dict[str, Any] | None = None,
    limits: dict[str, Any] | None = None,
    spending_limits: dict[str, Any] | None = None,
    start_date: datetime.date | None = None,
    accepting_terms_of_service: bool = False,
    resource_name: str | None = None,
    resource_slug: str = "",
    end_date: datetime.date
    | None
    | orders_services.EndDate = orders_services.EndDate.FROM_ATTRIBUTES,
    checked: orders_services.CheckedNewOrder | None = None,
    preview_skipped_checks: list[str] | None = None,
    skip: orders_services.OrderCheckSkip = orders_services.OrderCheckSkip.NONE,
) -> NewOrderDraft:
    """What ``orders.services.place_order`` would place for a new resource,
    through the same stages (called through ``orders.services``, so both run
    the same code), saving and locking nothing. Stops at the first stage that
    refuses it and prices the order once built, refused or not. Given
    ``checked``, the order form is not checked again; ``preview_skipped_checks``
    marks the order as previewed (see ``BaseOrderProcessor.skip_in_preview``).
    """
    attributes = dict(attributes or {})
    passed: list[NewOrderStage] = []
    order = None
    stage = NewOrderStage.ORDER_FORM
    try:
        if checked is None:
            checked = orders_services.check_new_order(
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
        stage = NewOrderStage.RESOURCE
        resource = orders_services.build_new_resource(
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
        passed.append(stage)
        stage = NewOrderStage.ORDER
        order = orders_services.build_order(
            project=project,
            offering=offering,
            actor=actor,
            type=OrderTypes.CREATE,
            plan=plan,
            old_plan=None,
            resource=resource,
            attributes=attributes,
            limits=limits,
            start_date=start_date,
            request_comment=None,
            attachment=None,
            created_by=None,
            placed_automatically=False,
            consumer_reviewed_by=None,
            state=None,
        )
        if preview_skipped_checks is not None:
            setattr(order, "preview_skipped_checks", preview_skipped_checks)
        orders_services.check_order(
            order,
            actor,
            accepting_terms_of_service=accepting_terms_of_service,
            checks_limits=limits is not None,
            skip=skip,
        )
        passed.append(stage)
        if not skip & orders_services.OrderCheckSkip.QUOTAS:
            stage = NewOrderStage.QUOTAS
            orders_services.check_quotas(order, actor)
            passed.append(stage)
    except ORDER_REFUSALS as error:
        refused: NewOrderStage | None = stage
        refusal: Exception | None = error
    else:
        refused = refusal = None
    if order is not None:
        order.init_cost()
    return NewOrderDraft(order, tuple(passed), refused, refusal)


def _lock_resource(
    resource: resources_models.Resource,
    check_state: Callable[[resources_models.Resource], None],
) -> resources_models.Resource:
    """Re-read ``resource`` under a row lock and run ``check_state`` on it.

    ``check_state`` is the action's own validator, which the view already ran
    on an unlocked copy. The caller holds a transaction.
    """
    locked = resources_models.Resource.objects.select_for_update(of=("self",)).get(
        pk=resource.pk
    )
    check_state(locked)
    return locked


_OK = core_validators.StateValidator(ResourceStates.OK)
_OK_OR_ERRED = core_validators.StateValidator(ResourceStates.OK, ResourceStates.ERRED)
_TERMINATED = core_validators.StateValidator(ResourceStates.TERMINATED)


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
    ensure_operations_allowed(resource)
    structure_utils.check_customer_blocked_or_archived(pending_order.project.customer)


def request_termination(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    attributes: dict | None = None,
    accepting_terms_of_service: bool = False,
    order_author: User | None = None,
) -> orders_models.Order:
    """Order the termination of ``resource``, or confirm the one waiting.

    A termination already waiting for consumer approval is approved rather
    than doubled, when ``actor`` may approve it. ``order_author`` names
    somebody else as the person the order is for; only the automated
    termination sweeps pass it.
    """
    with transaction.atomic():
        resource = _lock_resource(
            resource, resources_permissions.validate_resource_terminate_state
        )
        pending_order = orders_utils.get_pending_consumer_terminate_order(resource)
        if pending_order:
            check_pending_termination(
                resource=resource, actor=actor, pending_order=pending_order
            )
            return orders_services.confirm_pending_terminate_order(
                pending_order, actor.user
            )
        return place_resource_order(
            resource=resource,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            order_author=order_author,
            type=OrderTypes.TERMINATE,
            attributes=attributes or {},
        )


def request_limit_update(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    limits: dict,
    request_comment: str = "",
    attachment: UploadedFile | None = None,
    accepting_terms_of_service: bool = False,
) -> orders_models.Order:
    """Order ``resource``'s limits changed to ``limits``."""
    with transaction.atomic():
        resource = _lock_resource(resource, _OK)
        # Derived limits are set by the server, so compare what it would order.
        limits = resources_limits.validate_limits(limits, resource.offering, resource)
        if resource.limits == limits:
            raise ValidationError(
                _(
                    "Impossible to create update orders with limits set to "
                    "exactly the same."
                )
            )
        return place_resource_order(
            resource=resource,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            plan=resource.plan,
            type=OrderTypes.UPDATE,
            limits=limits,
            attributes={"old_limits": resource.limits},
            request_comment=request_comment,
            attachment=attachment,
        )


def request_plan_switch(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    plan: catalog_models.Plan,
    accepting_terms_of_service: bool = False,
) -> orders_models.Order:
    """Order ``resource`` moved to ``plan``."""
    with transaction.atomic():
        resource = _lock_resource(resource, _OK)
        return place_resource_order(
            resource=resource,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            old_plan=resource.plan,
            plan=plan,
            type=OrderTypes.UPDATE,
            limits=plan_switch_limits(resource, plan),
        )


def plan_switch_limits(
    resource: resources_models.Resource, plan: catalog_models.Plan
) -> dict:
    """The limits a switch of ``resource`` to ``plan`` orders.

    The new plan may round a derived limit differently, or not bill its
    component as a limit at all, which refuses the switch.
    """
    return catalog_limits.apply_derived_limits(
        resource.limits or {},
        resource.offering,
        catalog_limits.derived_limit_inputs(resource),
        plan=plan,
        fallback=resource.limits,
    )


def request_renewal(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    extension_months: int,
    limits: dict | None = None,
    request_comment: str = "",
    attachment: UploadedFile | None = None,
    accepting_terms_of_service: bool = False,
) -> orders_models.Order:
    """Order the subscription of a prepaid ``resource`` extended.

    Optionally at new ``limits``; those left out keep their current values.
    The order is an update whose cost is the renewal's price, and whose
    processor moves the end date and the limits once it is done.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _OK_OR_ERRED)
        # Priced at the limits the order will apply: those left out keep their
        # current values and derived ones are set by the server.
        final_limits = resources_utils.renewal_limits(resource, limits)

        # Extend from the current end date, or from today if it has passed
        # (the local date, as for the end-date sweeps and the estimate). A
        # renewal that only lowers limits extends from where the paid-up value
        # spread over the lower limits runs out instead.
        quote = resource.get_renewal_quote(extension_months, final_limits)

        # The priced lines are recorded on the order, so that it shows what
        # the user is charged for each term and the invoice bills exactly that.
        renewal_lines = quote["lines"]
        # Less the volume discount the invoice will give, where it is known
        # now: the order cost is what the consumer is quoted and approves.
        renewal_cost = sum(
            (line["total"] - line["discount_total"] for line in renewal_lines),
            Decimal("0"),
        )
        attributes = {
            "name": resource.name,
            "action": "renew",
            "old_limits": resource.limits,
            "old_end_date": resource.end_date.isoformat()
            if resource.end_date
            else None,
            "paid_up_end_date": quote["paid_up_end_date"].isoformat(),
            "new_end_date": quote["new_end_date"].isoformat(),
            "extension_months": extension_months,
            # The prices the quote used, so the invoice matches it even if the
            # plan price changes before the renewal is approved.
            # A plan component without a component has no type to bill under,
            # and the invoice looks these prices up by type.
            "unit_prices": {
                c.component.type: str(c.price)
                for c in resource.plan.components.all()
                if c.component is not None
            }
            if resource.plan
            else {},
            "cost_lines": resources_utils.serialize_renewal_lines(renewal_lines),
        }
        order = place_resource_order(
            resource=resource,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            cost=renewal_cost,
            plan=resource.plan,
            type=OrderTypes.UPDATE,
            limits=final_limits,
            attributes=attributes,
            request_comment=request_comment,
            attachment=attachment,
        )
        # The renewal answers the reminders that the resource is expiring.
        UserAction.objects.filter(
            action_type="expiring_resource",
            resource_uuid=resource.uuid,
            is_silenced=False,
        ).update(is_silenced=True, silenced_at=timezone.now())
    return order


def request_restore(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    accepting_terms_of_service: bool = False,
) -> orders_models.Order:
    """Bring a terminated ``resource`` back as it was: its attributes, plan
    and limits.

    The resource goes back to CREATING at once, so that its unique option
    values count as taken again while the provider restores it.
    """
    with transaction.atomic():
        # The offering's unique-options lock comes first, as when options are
        # updated, then the resource's.
        resources_utils.lock_and_validate_unique_options_of_resource(resource)
        resource = _lock_resource(resource, _TERMINATED)
        resource.set_state_creating()
        resource.save(update_fields=["state"])
        return place_resource_order(
            resource=resource,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            type=OrderTypes.RESTORE,
            attributes=resource.attributes,
            plan=resource.plan,
            limits=resource.limits,
        )


def _lock_resources(
    resources: Sequence[resources_models.Resource],
) -> dict[int, resources_models.Resource]:
    """Re-read ``resources`` under row locks, taken in primary-key order.

    The caller holds a transaction.
    """
    locked = resources_models.Resource.objects.select_for_update(of=("self",)).filter(
        pk__in=[resource.pk for resource in resources]
    )
    return {resource.pk: resource for resource in locked.order_by("pk")}


def reallocate_limits(
    *,
    source: resources_models.Resource,
    targets: Sequence[dict],
    target_resources: dict,
    limits: dict,
    actor: orders_services.OrderActor,
    accepting_terms_of_service: bool = False,
) -> tuple[orders_models.Order, list[orders_models.Order]]:
    """Move ``limits`` from ``source`` to other resources of its offering.

    ``targets`` are the caller's ``{"resource_uuid", "allocated_limits"}``
    entries; ``target_resources`` maps the UUIDs of the ones the caller may
    see, and is allowed to change, to those resources. Any other UUID is
    reported as missing. One update order lowers the source and one raises
    each target: all are placed, or none.
    """
    with transaction.atomic():
        locked = _lock_resources([source, *target_resources.values()])
        source = locked[source.pk]
        target_resources = {
            uuid: locked[resource.pk] for uuid, resource in target_resources.items()
        }
        resources_utils.validate_reallocation(
            source,
            limits,
            targets,
            target_resources,
            may_lower_increase_only=orders_permissions.may_lower_increase_only_limits(
                actor.request, source
            ),
        )
        # The offering type re-derives the source's limits, so moving a
        # component a sum adds up lowers the sum too: the increase-only check
        # runs on what is ordered, beyond the components named above.
        source_order = place_resource_order(
            resource=source,
            actor=actor,
            accepting_terms_of_service=accepting_terms_of_service,
            plan=source.plan,
            type=OrderTypes.UPDATE,
            limits=resources_utils.calculate_new_limits(
                source.limits, limits, subtract=True
            ),
            attributes={"old_limits": source.limits},
        )
        target_orders = []
        for target in targets:
            target_resource = target_resources[target["resource_uuid"]]
            target_orders.append(
                place_resource_order(
                    resource=target_resource,
                    actor=actor,
                    accepting_terms_of_service=accepting_terms_of_service,
                    plan=target_resource.plan,
                    type=OrderTypes.UPDATE,
                    limits=resources_utils.calculate_new_limits(
                        target_resource.limits,
                        target["allocated_limits"],
                        subtract=False,
                    ),
                    attributes={"old_limits": target_resource.limits},
                    # A target only gains what the source gives up.
                    skip=orders_services.OrderCheckSkip.LIMIT_INCREASE_ONLY,
                )
            )
    return source_order, target_orders


def _lock_for_options_change(
    resource: resources_models.Resource,
    options: dict,
    submitted: Collection[str],
    check_state: Callable[[resources_models.Resource], None],
) -> resources_models.Resource:
    """Lock ``resource`` for a change of its options and re-check the change.

    The offering's unique-options lock comes first, then the resource's: a
    pending update order reserves its unique values, so they are checked
    under the offering's lock in the transaction that writes them or orders
    them. No option change may be unfinished, and the submitted values that
    change must be unique. The caller holds a transaction.
    """
    resources_utils.lock_offering_for_option_changes(resource.offering)
    resource = _lock_resource(resource, check_state)
    if resources_releases.unfinished_option_changes(resource).exists():
        raise IncorrectStateException(
            _("There's a pending order for changing resource options.")
        )
    resources_utils.validate_unique_option_changes(
        resource, {name: options[name] for name in submitted if name in options}
    )
    return resource


def write_resource_options(
    *,
    resource: resources_models.Resource,
    actor: User,
    options: dict | None,
    submitted: Collection[str],
) -> None:
    """Write ``options``, validated in full, onto ``resource`` with no order:
    the provider's own update, in any state.

    A change to an option that sets limits is refused: written straight to the
    resource, the value would no longer match the limits billed for it, so it
    has to be ordered (``update_resource_options``). No ``options`` changes
    nothing.
    """
    if options is None:
        return
    with transaction.atomic():
        resource = _lock_for_options_change(resource, options, submitted, _any_state)
        changed = catalog_limits.changed_derived_inputs(resource, options)
        if changed:
            raise ValidationError(
                {
                    "options": _(
                        "%s sets limits, so a change to it has to be ordered "
                        "(update_options)."
                    )
                    % ", ".join(sorted(changed))
                }
            )
        setattr(resource, "options", options)
        resource.save()
    logger.info(
        "%s has written the options of resource %s", actor.full_name, resource.uuid
    )


def _check_rights_to_order_limit_change(
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    new_options: dict,
) -> set[str]:
    """The changed options of ``resource`` that set limits, once ``actor``
    is found allowed to order the change they make.

    Such a change is always ordered, which needs order creation rights
    whatever the offering says.
    """
    changed = catalog_limits.changed_derived_inputs(resource, new_options)
    if changed:
        orders_permissions.check_order_creation_permission_as_consumer(
            actor.request, None, resource
        )
    return changed


def update_resource_options(
    *,
    resource: resources_models.Resource,
    actor: orders_services.OrderActor,
    options: dict | None,
    submitted: Collection[str],
    secrets: dict | None = None,
    accepting_terms_of_service: bool = False,
) -> orders_models.Order | None:
    """Change ``resource``'s options to ``options``, validated in full.

    ``submitted`` names the options the caller sent; only those are checked
    for uniqueness. The change is ordered when a changed option sets limits
    -- the limits, and so the price, follow it -- or when the offering orders
    option changes; otherwise it is written at once and no order is returned.
    ``secrets`` sent with the values are stored either way: they take effect
    now, also when the change waits for an order.

    No ``options`` -- none sent, or null -- changes nothing: the options are
    replaced as a whole, so writing an empty set would wipe them.
    """
    if options is None:
        return None
    # The rights are checked before anything about the values, as the view
    # checks them before the request body: a caller who may not order the
    # change learns that, not what else is wrong with it.
    _check_rights_to_order_limit_change(
        resource, actor, catalog_releases.without_release(options)
    )
    with transaction.atomic():
        resource = _lock_for_options_change(resource, options, submitted, _OK)

        # The validated options repeat the release the resource runs, which
        # only switch_release changes: an order for other options leaves it
        # out, or it would read as a release change.
        new_options = catalog_releases.without_release(options)
        # Again on the locked copy: what the options set may have changed.
        changed = _check_rights_to_order_limit_change(resource, actor, new_options)
        order = None
        if changed:
            derived_inputs = catalog_limits.derived_limit_inputs(resource)
            order = place_resource_order(
                resource=resource,
                actor=actor,
                accepting_terms_of_service=accepting_terms_of_service,
                plan=resource.plan,
                type=OrderTypes.UPDATE,
                limits=resources_limits.validate_limits(
                    resource.limits or {},
                    resource.offering,
                    resource,
                    attributes=catalog_limits.derived_limit_inputs(
                        resource, new_options
                    ),
                    fallback=resource.limits,
                ),
                attributes={
                    # A resource ordered before its resource option existed
                    # has the old value only in its attributes.
                    "old_options": {
                        **(resource.options or {}),
                        **{name: derived_inputs.get(name) for name in changed},
                    },
                    "new_options": new_options,
                    "old_limits": resource.limits,
                },
            )
        elif resource.offering.plugin_options.get(
            "create_orders_on_resource_option_change"
        ):
            order = place_resource_order(
                resource=resource,
                actor=actor,
                accepting_terms_of_service=accepting_terms_of_service,
                plan=resource.plan,
                type=OrderTypes.UPDATE,
                attributes={
                    "old_options": resource.options or {},
                    "new_options": new_options,
                },
            )
        else:
            setattr(resource, "options", options)
            resource.save()
        option_secrets.store_submitted_secrets(resource, secrets, actor.user)
    return order


# --------------------------------------------------------------------------
# Direct commands


def _any_state(resource: resources_models.Resource) -> None:
    """Direct commands that the view admits in any state."""


def move_resource(
    *,
    resource: resources_models.Resource,
    project: structure_models.Project,
    actor: User | None = None,
) -> resources_models.Resource:
    """Move ``resource``, its backend scope, its orders and its invoice items
    to ``project``.

    All of it moves, or none: ``MoveResourceException`` from moving the
    invoice items undoes what was moved before it.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        resources_utils.move_resource(resource, project)
    logger.info(
        "%s has moved resource %s to project %s",
        actor.full_name if actor else "System",
        resource.uuid,
        project.uuid,
    )
    return resource


def set_slug(
    *,
    resource: resources_models.Resource,
    slug: str,
    actor: User,
    by_staff: bool = False,
) -> bool:
    """Set ``resource``'s slug; whether it changed.

    Only staff (``by_staff``) may change it once the resource is being or has
    been provisioned with a backend account named after it.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        # The creation order too, so an agent cannot set a backend_id or the
        # order start executing before the save.
        list(
            orders_models.Order.objects.select_for_update()
            .filter(resource=resource, type=OrderTypes.CREATE)
            .values_list("pk", flat=True)
        )
        old_slug = resource.slug
        if slug == old_slug:
            return False
        if (
            not by_staff
            and resources_models.Resource.objects.filter(pk=resource.pk)
            .filter(resources_models.slug_locked_q())
            .exists()
        ):
            raise ValidationError(
                {
                    "slug": _(
                        "The slug cannot be changed: the resource is being or "
                        "has been provisioned with a backend account named "
                        "after it."
                    )
                }
            )
        resource.slug = slug
        with reversion.create_revision():
            resource.save(update_fields=["slug"])
            reversion.set_user(actor)
            reversion.set_comment(f"Slug changed from '{old_slug}' to '{slug}'")
    logger.info("%s has changed slug from %s to %s", actor.full_name, old_slug, slug)
    return True


def _set_flag(
    resource: resources_models.Resource,
    field: str,
    value: bool,
    actor: User,
    label: str,
) -> bool:
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        old = getattr(resource, field)
        if value == old:
            return False
        setattr(resource, field, value)
        with reversion.create_revision():
            resource.save(update_fields=[field])
            reversion.set_user(actor)
            reversion.set_comment(f"{label} changed from {old} to {value}")
    logger.info(
        "%s has changed %s from %s to %s for resource %s",
        actor.full_name,
        field,
        old,
        value,
        resource.uuid,
    )
    return True


def set_downscaled(
    *, resource: resources_models.Resource, downscaled: bool, actor: User
) -> bool:
    """Set ``resource``'s downscaled flag; whether it changed."""
    return _set_flag(resource, "downscaled", downscaled, actor, "Downscaled")


def set_restrict_member_access(
    *, resource: resources_models.Resource, restrict: bool, actor: User
) -> bool:
    """Set ``resource``'s restrict_member_access flag; whether it changed."""
    return _set_flag(
        resource, "restrict_member_access", restrict, actor, "Restrict member access"
    )


def set_paused(
    *, resource: resources_models.Resource, paused: bool, actor: User
) -> bool:
    """Set ``resource``'s paused flag; whether it changed.

    The pause is taken over from the project grace period either way: a pause
    set here is not lifted when the end date is extended, and unpausing during
    the grace period lasts until the next grace-period run.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        old = resource.paused
        took_over = resource.paused_by_grace_period
        if paused == old and not took_over:
            return False
        resource.paused = paused
        resource.paused_by_grace_period = False
        with reversion.create_revision():
            resource.save(update_fields=["paused", "paused_by_grace_period"])
            reversion.set_user(actor)
            reversion.set_comment(
                f"Paused changed from {old} to {paused}"
                if paused != old
                else "Pause taken over from the project grace period"
            )
    logger.info(
        "%s has set paused from %s to %s for resource %s",
        actor.full_name,
        old,
        paused,
        resource.uuid,
    )
    return paused != old


_ADJUSTABLE_STATES = (
    ResourceStates.CREATING,
    ResourceStates.UPDATING,
    ResourceStates.OK,
    ResourceStates.ERRED,
)


def _check_dates_adjustable(resource: resources_models.Resource) -> None:
    if resource.state not in _ADJUSTABLE_STATES:
        raise ValidationError(
            _(
                "Dates can only be adjusted on resources in OK, ERRED, "
                "CREATING, or UPDATING state."
            )
        )


def adjust_prepaid_dates(
    *,
    resource: resources_models.Resource,
    start_date: datetime.date,
    end_date: datetime.date,
    actor: User,
    comment: str = "",
) -> None:
    """Move a prepaid resource's service window: the start date of the order
    that created it and its end date, together.

    Regenerates no invoice, issues no credit and sends no notification.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _check_dates_adjustable)
        if not resource.offering.components.filter(is_prepaid=True).exists():
            raise ValidationError(_("Action is only available for prepaid resources."))
        creation_order = (
            orders_models.Order.objects.select_for_update()
            .filter(resource=resource, type=OrderTypes.CREATE)
            .order_by("created")
            .first()
        )
        with reversion.create_revision():
            if creation_order is not None:
                creation_order.start_date = start_date
                creation_order.save(update_fields=["start_date"])
            resource.end_date = end_date
            resource.end_date_requested_by = actor
            resource.save(update_fields=["end_date", "end_date_requested_by"])
            reversion.set_user(actor)
            reversion.set_comment(
                comment
                or f"Staff adjusted dates: start_date={start_date}, end_date={end_date}"
            )
        resources_log.log_resource_end_date_has_been_updated(
            resource,
            actor,
            "End date of marketplace resource %(resource_name)s has been"
            " adjusted by staff. End date: %(end_date)s. User: %(user)s.",
        )
    logger.info(
        "%s adjusted dates of resource %s to start=%s end=%s",
        actor.full_name,
        resource.uuid,
        start_date,
        end_date,
    )


class _Unchanged:
    """``set_end_date`` was given no end date: only who set it is recorded."""


_UNCHANGED = _Unchanged()


def set_end_date(
    *,
    resource: resources_models.Resource,
    actor: User,
    message: str,
    end_date: datetime.date | None | _Unchanged = _UNCHANGED,
    check_bounds: bool = True,
    by_staff: bool = False,
) -> resources_models.Resource:
    """Write ``end_date`` onto ``resource`` and record ``actor`` as who set it.

    ``check_bounds`` re-checks a set date against the resource and its
    offering under the lock (``validate_end_date_for_resource``); the
    deprecated provider and staff actions have bounds of their own and leave
    it off. Only the end date and who set it are written, so nothing a
    concurrent request changed is undone. When a new date is set, the owners
    are told of the termination it schedules after the commit; a date cleared
    or left as it was schedules none. ``message`` is logged either way.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        update_fields = ["end_date_requested_by"]
        schedules_termination = False
        if not isinstance(end_date, _Unchanged):
            if end_date and check_bounds:
                resources_utils.validate_end_date_for_resource(resource, end_date)
            schedules_termination = bool(end_date) and end_date != resource.end_date
            resource.end_date = end_date
            update_fields.append("end_date")
        resource.end_date_requested_by = actor
        resource.save(update_fields=update_fields)
        if schedules_termination:
            resource_uuid, actor_uuid = resource.uuid.hex, actor.uuid.hex
            transaction.on_commit(
                lambda: resources_tasks.notify_about_resource_termination.delay(
                    resource_uuid, actor_uuid, by_staff
                )
            )
        resources_log.log_resource_end_date_has_been_updated(resource, actor, message)
    return resource


# --------------------------------------------------------------------------
# Provider commands


def _set_scope_state(resource: resources_models.Resource, transition: str) -> None:
    """Run ``transition`` on ``resource``'s backend scope, when it has a state
    of its own, and write the state alone.

    The scope is read after the resource's lock but is not locked itself, and
    backend tasks write it meanwhile: saving every field would put back what
    they wrote since it was read.
    """
    scope = resource.scope
    if scope is None or not hasattr(scope, transition):
        return
    getattr(scope, transition)()
    scope.save(update_fields=["state"])


def mark_resource_ok(*, resource: resources_models.Resource, actor: User) -> bool:
    """Set ``resource`` OK and clear its error; whether its state changed.

    Its backend scope, when it has a state of its own, is set OK too.
    """
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        if resource.state == ResourceStates.OK:
            logger.warning("Resource %s is already in OK state", resource)
            return False
        try:
            resource.set_state_ok()
        except TransitionNotAllowed:
            raise ValidationError(
                _("Resource in state %s cannot be set to OK.")
                % getattr(resource, "get_state_display")()
            )
        resource.error_message = ""
        resource.error_traceback = ""
        resource.save(update_fields=["state", "error_message", "error_traceback"])
        _set_scope_state(resource, "set_ok")
    logger.info("%s has set resource %s OK", actor.full_name, resource.uuid)
    return True


def mark_resource_erred(
    *,
    resource: resources_models.Resource,
    actor: User,
    error_message: str = "",
    error_traceback: str = "",
) -> None:
    """Set ``resource`` erred, recording the error given; an empty message or
    traceback keeps the one it has. Its backend scope, when it has a state of
    its own, is set erred too."""
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        update_fields = ["state"]
        if error_message:
            resource.error_message = error_message
            update_fields.append("error_message")
        if error_traceback:
            resource.error_traceback = error_traceback
            update_fields.append("error_traceback")
        resource.set_state_erred()
        resource.save(update_fields=update_fields)
        _set_scope_state(resource, "set_erred")
    logger.info("%s has set resource %s erred", actor.full_name, resource.uuid)


def submit_report(
    *, resource: resources_models.Resource, report: list, actor: User
) -> None:
    """Replace ``resource``'s report, the sections its provider shows the
    consumer."""
    with transaction.atomic():
        resource = _lock_resource(resource, _any_state)
        setattr(resource, "report", report)
        resource.save(update_fields=["report"])
    logger.info(
        "%s has submitted a report for resource %s", actor.full_name, resource.uuid
    )


def set_endpoints(
    *, resource: resources_models.Resource, endpoints: Sequence[dict], actor: User
) -> None:
    """Replace ``resource``'s access endpoints with ``endpoints``, each a
    ``name`` and a ``url`` in a domain the offering allows."""
    for endpoint in endpoints:
        catalog_utils.validate_endpoint_domain(resource.offering, endpoint["url"])
    with transaction.atomic():
        # Two replacements interleaving their deletes and creates would leave
        # the endpoints of both.
        resource = _lock_resource(resource, _any_state)
        resource.endpoints.all().delete()
        resources_models.ResourceAccessEndpoint.objects.bulk_create(
            resources_models.ResourceAccessEndpoint(
                resource=resource, name=endpoint["name"], url=endpoint["url"]
            )
            for endpoint in endpoints
        )
    logger.info(
        "%s has set the endpoints of resource %s", actor.full_name, resource.uuid
    )


def unlink_resource(*, resource: resources_models.Resource, actor: User) -> None:
    """Delete ``resource`` and its backend scope from the database, leaving
    the backend untouched; for resources stuck in a transitioning state.

    The deletion cascades through quota ledgers and can outlast a request, so
    it runs after the commit, in a task that records the audit event and, if
    it fails, leaves the resource erred with the error.
    """
    resource_uuid = resource.uuid.hex
    logger.info("%s has asked to unlink resource %s", actor.full_name, resource_uuid)
    transaction.on_commit(lambda: resources_tasks.unlink_resource.delay(resource_uuid))


# --------------------------------------------------------------------------
# Backend state, policy flags, and external resource creation/deletion

from .backend_sync import (  # noqa: E402
    BACKEND_DICT_FIELDS as BACKEND_DICT_FIELDS,
)
from .backend_sync import (  # noqa: E402
    BACKEND_FIELDS as BACKEND_FIELDS,
)
from .backend_sync import (  # noqa: E402
    POLICY_FLAG_FIELDS as POLICY_FLAG_FIELDS,
)
from .backend_sync import (  # noqa: E402
    apply_policy_flags as apply_policy_flags,
)
from .backend_sync import (  # noqa: E402
    create_resource as create_resource,
)
from .backend_sync import (  # noqa: E402
    delete_resource as delete_resource,
)
from .backend_sync import (  # noqa: E402
    hand_over_pause_to_grace_period as hand_over_pause_to_grace_period,
)
from .backend_sync import (  # noqa: E402
    sync_resource_from_backend as sync_resource_from_backend,
)
