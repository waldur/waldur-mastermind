from celery import shared_task
from django.utils import timezone

from waldur_core.core import utils as core_utils
from waldur_mastermind.marketplace.enums import (
    BOOKING_OFFERING,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import services as orders_services
from waldur_mastermind.marketplace.resources import models as resources_models

from . import utils


@shared_task(
    name="waldur_mastermind.booking.send_notifications_about_upcoming_bookings"
)
def send_notifications_about_upcoming_bookings():
    """Send email notifications to users about their upcoming bookings."""
    for info in utils.get_info_about_upcoming_bookings():
        user = info["user"]
        # One user without mail must not cost the others theirs.
        if not user.email or not user.notifications_enabled:
            continue
        resources = info["resources"]
        core_utils.broadcast_mail(
            "booking",
            "notification",
            info,
            [user],
            scope=resources[0] if len(resources) == 1 else None,
        )


@shared_task(name="waldur_mastermind.booking.reject_past_bookings")
def reject_past_bookings():
    """Reject booking resources that have start times in the past."""
    resources = resources_models.Resource.objects.filter(
        offering__type=BOOKING_OFFERING,
        state=ResourceStates.CREATING,
    )
    for resource in resources:
        if resource.attributes["schedules"][-1]["start"] < str(timezone.now()):
            orders_services.cancel_executing_order(
                order_or_resource=resource,
                order_type=OrderTypes.CREATE,
                validate=True,
            )
