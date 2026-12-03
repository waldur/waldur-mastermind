"""Who may act on the marketplace's maintenance."""

from rest_framework import exceptions

from waldur_core.core import access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
)


def has_maintenance_announcement_permission(request, service_provider) -> bool:
    """True if the user may manage maintenance announcements for this SP."""
    return has_permission(
        request,
        PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
        service_provider.customer,
    ) or has_permission(
        request,
        PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
        service_provider,
    )


@access.describes(
    access.permission(
        PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
        ["service_provider", "service_provider.customer"],
    )
)
def check_maintenance_announcement_create_permissions(request, view, obj=None):
    serializer = view.get_serializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    service_provider = serializer.validated_data.get("service_provider")
    if not service_provider or not has_maintenance_announcement_permission(
        request, service_provider
    ):
        raise exceptions.PermissionDenied()


@access.describes(
    access.permission(
        PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
        ["maintenance.service_provider", "maintenance.service_provider.customer"],
    )
)
def check_maintenance_announcement_offering_create_permissions(request, view, obj=None):
    serializer = view.get_serializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    maintenance = serializer.validated_data.get("maintenance")
    if not maintenance or not has_maintenance_announcement_permission(
        request, maintenance.service_provider
    ):
        raise exceptions.PermissionDenied()


@access.describes(
    access.permission(
        PermissionEnum.MANAGE_MAINTENANCE_ANNOUNCEMENT,
        [
            "maintenance_template.service_provider",
            "maintenance_template.service_provider.customer",
        ],
    )
)
def check_maintenance_announcement_offering_template_create_permissions(
    request, view, obj=None
):
    serializer = view.get_serializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    maintenance_template = serializer.validated_data.get("maintenance_template")
    if not maintenance_template or not has_maintenance_announcement_permission(
        request, maintenance_template.service_provider
    ):
        raise exceptions.PermissionDenied()
