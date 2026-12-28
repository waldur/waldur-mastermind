from typing import TYPE_CHECKING

from rest_framework import permissions as rf_permissions
from rest_framework.request import Request
from rest_framework.viewsets import GenericViewSet

from waldur_core.core import access
from waldur_mastermind.marketplace.settings_groups import OfferingAccessSettings

if TYPE_CHECKING:
    ViewSetBase = GenericViewSet
else:
    ViewSetBase = object


class PublicViewsetMixin(ViewSetBase):
    """Mixin to allow anonymous access to offerings when configured."""

    if TYPE_CHECKING:
        request: Request  # Anonymous callers may read.

    public_actions = ("list", "retrieve")

    def get_permissions(self):
        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self, "swagger_fake_view", False):
            return super().get_permissions()

        if (
            OfferingAccessSettings.load().anonymous_user_can_view_offerings
            and self.action in self.public_actions
        ):
            return [rf_permissions.AllowAny()]
        else:
            return super().get_permissions()


# Who PublicViewsetMixin lets call its public_actions. Change the two together.
PUBLIC_CATALOG_ACCESS = access.any_of(
    access.authenticated(),
    access.custom(
        "Anonymous callers too, while ANONYMOUS_USER_CAN_VIEW_OFFERINGS is on."
    ),
)
