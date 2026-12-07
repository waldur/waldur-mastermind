"""Resource commands.

Transactional functions that own changes to a resource and to the requests
filed against it. A view checks permissions and parses the request, then calls
one of these; the command takes its locks, re-checks what the view checked
before it held them, and writes. As in ``orders.services``, a command that
places an order takes an ``OrderActor``, which carries the caller's request
for the checks that read it; the others take the acting user.

Change requests
    A project member who may not change a resource's limits or end date files
    a ``ResourceLimitChangeRequest`` or ``ResourceEndDateChangeRequest``, and
    someone who may decides it here. Approving a limit change places an update
    order through ``orders.services``; approving an end date writes the date
    onto the resource, since moving it provisions nothing.

Locks
    A decision locks the ``Resource`` first and the request second, the
    Resource-first order the order commands keep (``orders.services``). The
    view's ``StateValidator`` ran on an unlocked copy, so the request's state
    and everything checked against the resource are read again under the
    locks: two decisions on one request, a decision racing the author's
    cancel, or two approvals of different requests on one resource, are each
    settled by whichever commits first. A request found already decided is a
    conflict (409), as the view's own state check reports it.
"""

from __future__ import annotations

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from rest_framework.exceptions import ValidationError

from waldur_core.core.enums import ReviewStates
from waldur_core.core.exceptions import IncorrectStateException
from waldur_core.core.models import User
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import permissions as orders_permissions
from waldur_mastermind.marketplace.orders import resource_changes
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models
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
