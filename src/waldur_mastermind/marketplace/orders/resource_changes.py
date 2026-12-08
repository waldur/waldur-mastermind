"""New limits for a provisioned resource that a decision outside the resource
itself grants, through an update order. Shared by the approval of a
resource's change requests and by the decision on a call's extension request,
so both apply the same rules. A granted end date is written with
``resources.services.set_end_date``.
"""

from waldur_mastermind.marketplace.enums import OrderTypes
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import limits as resources_limits
from waldur_mastermind.marketplace.resources import models as resources_models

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
