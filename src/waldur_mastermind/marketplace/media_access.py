"""Media access rules for files owned by the marketplace app.

See :mod:`waldur_core.media.access`.
"""

from waldur_core.media import access
from waldur_mastermind.marketplace.catalog.models import (
    Category,
    CategoryGroup,
    Offering,
    OfferingFile,
    OfferingGroup,
    Screenshot,
    ServiceProvider,
)
from waldur_mastermind.marketplace.managers import filter_orders_for_user
from waldur_mastermind.marketplace.orders.filters import (
    filter_orders_by_resource_visibility,
)
from waldur_mastermind.marketplace.orders.models import Order

# Everything below is reachable anonymously today through PublicOfferingViewSet
# (permission_classes = []) or a PublicViewsetMixin listing, which is what the
# unauthenticated marketplace catalogue renders from.
#
# The offering, screenshot and thumbnail prefixes must stay unconditionally
# public, and in particular must not be gated on ANONYMOUS_USER_CAN_VIEW_OFFERINGS:
# marketplace_remote.utils pulls those bytes over a bare unauthenticated
# httpx.get of the media URL when importing a remote offering, and swallows
# failures into a log line.
access.register_public(access.upload_prefix(Category, "icon"))
access.register_public(access.upload_prefix(CategoryGroup, "icon"))
access.register_public(access.upload_prefix(Offering, "thumbnail"))
access.register_public(access.image_prefix(Offering))
access.register_public(access.image_prefix(ServiceProvider))
# Screenshot.image and Screenshot.thumbnail both use get_upload_path, so one
# prefix covers both.
access.register_public(access.image_prefix(Screenshot))
# Attached documentation, serialized into the public offering payload.
access.register_public(access.upload_prefix(OfferingFile, "file"))

# Offering group icons are not on any anonymous serializer.
access.register_authenticated(access.upload_prefix(OfferingGroup, "icon"))

# Order attachments carry purchase orders and the provider/consumer message
# threads -- terms of service, agreements, PI details. Gate them on the same
# predicate OrderViewSet lists orders with.


def filter_orders_for_download(queryset, principal):
    """OrderViewSet's order visibility, given a request or, failing that, a user.

    Without a request there is no client to judge by network, so the network
    rules hiding an order with its resource do not apply. A request whose
    address cannot be determined is judged as outside every network instead.
    """
    user = getattr(principal, "user", principal)
    queryset = filter_orders_for_user(queryset, user)
    if principal is user:
        return queryset
    return filter_orders_by_resource_visibility(queryset, principal)


# Each field has its own upload_to, so the prefix identifies the column and the
# lookup stays single-column.
ORDER_ATTACHMENT_FIELDS = (
    "attachment",
    "provider_message_attachment",
    "consumer_message_attachment",
)

for field_name in ORDER_ATTACHMENT_FIELDS:
    access.register(
        access.upload_prefix(Order, field_name),
        access.queryset_rule(Order, [field_name], filter_orders_for_download),
        with_request=True,
    )
