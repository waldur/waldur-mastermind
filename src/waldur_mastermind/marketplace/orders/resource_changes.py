"""Changes to a provisioned resource that a decision outside the resource
itself grants: a new end date written directly, new limits through an update
order. Shared by the approval of a resource's change requests and by the
decision on a call's extension request, so both apply the same rules.
"""

from django.db import transaction

from waldur_mastermind.marketplace.enums import OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import limits as resources_limits
from waldur_mastermind.marketplace.resources import log as resources_log
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import tasks as resources_tasks
from waldur_mastermind.marketplace.resources import utils as resources_utils


def apply_end_date(resource: resources_models.Resource, end_date, user, message=None):
    """Write ``end_date`` onto the resource after checking it against the
    resource and its offering (``validate_end_date_for_resource``).

    The end date is a Waldur-side concept: moving it provisions and releases
    nothing, so it is written directly. ``user`` is recorded as the one who
    asked for the date. The caller holds a transaction.
    """
    resources_utils.validate_end_date_for_resource(resource, end_date)
    resource.end_date = end_date
    resource.end_date_requested_by = user
    resource.save(update_fields=["end_date", "end_date_requested_by"])
    transaction.on_commit(
        lambda: resources_tasks.notify_about_resource_termination.delay(
            resource.uuid.hex, user.uuid.hex, False
        )
    )
    resources_log.log_resource_end_date_has_been_updated(
        resource,
        user,
        message
        or (
            "End date of marketplace resource %(resource_name)s has been updated"
            " through an approved change request."
            " End date: %(end_date)s."
            " User: %(user)s."
        ),
    )


#: What an update order that a decision grants does not check again. Access
#: to the offering was settled, and its terms accepted, when the resource was
#: provisioned. The offering type's check and the increase-only rule bind the
#: person who orders, and here the limits were granted by whoever decided.
#: The organization, project and offering must still take the order.
GRANTED_ORDER_SKIP = (
    orders_services.OrderCheckSkip.OFFERING_ACCESS
    | orders_services.OrderCheckSkip.TERMS_OF_SERVICE
    | orders_services.OrderCheckSkip.OFFERING_TYPE
    | orders_services.OrderCheckSkip.LIMIT_INCREASE_ONLY
)


def create_limit_update_order(
    resource: resources_models.Resource,
    limits,
    actor: orders_services.OrderActor,
    skip: orders_services.OrderCheckSkip = GRANTED_ORDER_SKIP,
    consumer_reviewed_by=None,
) -> orders_models.Order:
    """Place the update order that brings ``resource`` to ``limits``.

    The limits are validated against the offering first, which also sets the
    limits the server derives (``validate_limits``). With
    ``consumer_reviewed_by`` the consumer's review is recorded up front -- the
    decision that granted the limits was the consumer's -- unless a purchase
    order is still owed. The provider reviews the order as the offering
    routes any other one.
    """
    limits = resources_limits.validate_limits(limits, resource.offering, resource)
    return orders_services.place_order(
        project=resource.project,
        offering=resource.offering,
        resource=resource,
        actor=actor,
        plan=resource.plan,
        type=OrderTypes.UPDATE,
        limits=limits,
        attributes={"old_limits": resource.limits},
        consumer_reviewed_by=consumer_reviewed_by,
        skip=skip,
    )
