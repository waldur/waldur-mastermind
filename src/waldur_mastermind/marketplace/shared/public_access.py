from rest_framework import permissions as rf_permissions

from waldur_core.configuration import config
from waldur_core.core import access


class PublicViewsetMixin:
    """Mixin to allow anonymous access to offerings when configured."""

    public_actions = ("list", "retrieve")

    def get_permissions(self):
        # Check if this is schema generation context (drf-spectacular)
        # When generating schema, we want to include all fields
        if getattr(self, "swagger_fake_view", False):
            return super().get_permissions()

        if (
            config.ANONYMOUS_USER_CAN_VIEW_OFFERINGS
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
