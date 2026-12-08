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
    parts, also used by the actions not yet moved here and by previews.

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

from collections.abc import Callable, Collection, Sequence
from decimal import Decimal
from typing import Any

from django.core.files.uploadedfile import UploadedFile
from django.db import transaction
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.core import validators as core_validators
from waldur_core.core.enums import ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_core.structure import utils as structure_utils
from waldur_core.user_actions.models import UserAction
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import releases as catalog_releases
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
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import option_secrets
from waldur_mastermind.marketplace.resources import permissions as resources_permissions
from waldur_mastermind.marketplace.resources import releases as resources_releases
from waldur_mastermind.marketplace.resources import utils as resources_utils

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
        if resource.limits == requested_limits:
            raise ValidationError(
                _("Requested limits are identical to the current resource limits.")
            )
        # Re-checked here rather than trusted from creation time: the offering
        # may have stopped accepting these while the request waited. Reject
        # and cancel stay open so such requests can still be closed out.
        if not resources_utils.offering_allows_limit_change_requests(resource.offering):
            raise ValidationError(
                _("This offering no longer accepts limit change requests.")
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
        # apply_end_date checks the date against the resource and its offering
        # again: it may have stopped being acceptable while the request waited,
        # for instance because the project end date moved in.
        resource_changes.apply_end_date(resource, requested_end_date, user)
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
        # A pending update order reserves its unique values, so they are
        # checked under the offering's lock in the transaction that creates
        # it, as in the direct write; the offering's lock comes first.
        resources_utils.lock_offering_for_option_changes(resource.offering)
        resource = _lock_resource(resource, _OK)
        if resources_releases.unfinished_option_changes(resource).exists():
            raise IncorrectStateException(
                _("There's a pending order for changing resource options.")
            )
        resources_utils.validate_unique_option_changes(
            resource, {name: options[name] for name in submitted if name in options}
        )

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
