"""Who may act on the marketplace's resources."""

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions

from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import exceptions as core_exceptions
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    permission_factory,
)
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.enums import (
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import utils as resources_utils

# Where RESOURCE.SET_SLUG may be held to set a resource's slug: on the consumer
# side (project, organization) or the provider side (offering, its organization,
# that organization's service provider). Shared by set_slug and order create.
RESOURCE_SLUG_PERMISSION_SOURCES = [
    "project",
    "project.customer",
    "offering",
    "offering.customer",
    "offering.customer.serviceprovider",
]


@access.describes(
    access.custom(
        "Staff. For an offering that is not shared, also who holds "
        f"{PermissionEnum.LIST_IMPORTABLE_RESOURCES.value} on the offering's "
        "project or organization."
    ),
    needs_object=True,
)
def user_can_list_importable_resources(
    request, view, offering: catalog_models.Offering | None = None
):
    if not offering:
        return

    if has_staff_access(request):
        return

    if offering.shared:
        raise exceptions.PermissionDenied(
            "Import is limited to staff for shared offerings."
        )

    # Import private offerings must be available for admins and managers
    if offering.project and has_permission(
        request, PermissionEnum.LIST_IMPORTABLE_RESOURCES, offering.project
    ):
        return

    if not has_permission(
        request, PermissionEnum.LIST_IMPORTABLE_RESOURCES, offering.customer
    ):
        raise exceptions.PermissionDenied()


user_can_terminate_resource = permission_factory(
    PermissionEnum.TERMINATE_RESOURCE,
    resources_utils.TERMINATE_RESOURCE_SOURCES,
)


def validate_resource_terminate_state(resource: resources_models.Resource) -> None:
    """Allow terminate on OK/ERRED resources and on TERMINATING with pending approval."""
    if resource.state in (ResourceStates.OK, ResourceStates.ERRED):
        return
    if (
        resource.state == ResourceStates.TERMINATING
        and orders_utils.get_pending_consumer_terminate_order(resource)
    ):
        return

    states_names = dict(ResourceStates.CHOICES)
    ok_or_erred = ", ".join(
        str(states_names[state]) for state in (ResourceStates.OK, ResourceStates.ERRED)
    )
    terminating_pending = str(states_names[ResourceStates.TERMINATING])
    raise core_exceptions.IncorrectStateException(
        _(
            "Valid states for operation: %(ok_or_erred)s, or %(terminating)s "
            "when a termination order is pending consumer approval."
        )
        % {"ok_or_erred": ok_or_erred, "terminating": terminating_pending}
    )


@access.describes(
    access.any_of(
        access.staff_or_support(),
        access.permission(
            PermissionEnum.SET_RESOURCE_END_DATE, ["offering.customer", "offering"]
        ),
    ),
    needs_object=True,
)
def user_can_set_end_date_by_provider(
    request, view, obj: resources_models.Resource | None = None
):
    # Deprecated endpoint, kept in step with user_can_set_end_date_as_provider:
    # the same permission on either provider-side scope. Checking only
    # offering.customer would reject an offering-scoped identity that the
    # non-deprecated action accepts.
    if not obj:
        return
    if has_support_access(request):
        return
    if any(
        has_permission(request, PermissionEnum.SET_RESOURCE_END_DATE, scope)
        for scope in (obj.offering.customer, obj.offering)
    ):
        return
    raise exceptions.PermissionDenied()


@access.describes(
    access.any_of(
        access.permission(
            PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT, ["offering.customer"]
        ),
        access.permission(
            PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT, ["offering.customer"]
        ),
    ),
    needs_object=True,
)
def can_link_robot_account_users(
    request, view, obj: resources_models.Resource | None = None
):
    # Listing who a robot account may link is part of creating or editing one,
    # so it takes the same permissions as RobotAccountSerializer.validate.
    if not obj:
        return
    if any(
        has_permission(request, permission, obj.offering.customer)
        for permission in (
            PermissionEnum.CREATE_RESOURCE_ROBOT_ACCOUNT,
            PermissionEnum.UPDATE_RESOURCE_ROBOT_ACCOUNT,
        )
    ):
        return
    raise exceptions.PermissionDenied()


# Who UserRoleMixin.can_view_scope_team (_user_can_view_scope_team in
# waldur_core.permissions.views) lets list a resource's team. Change the two
# together.
RESOURCE_TEAM_VIEW_ACCESS = access.custom(
    "Staff and support. Otherwise a caller with an active role on the resource "
    f"itself; with a role granting {PermissionEnum.VIEW_CUSTOMER_TEAM.value} on "
    "the resource's organization; with a role granting "
    f"{PermissionEnum.VIEW_PROJECT_TEAM.value} on any project of that "
    f"organization; or with {PermissionEnum.UPDATE_OFFERING.value} on the "
    "resource's offering, on the offering's organization or on its service "
    "provider. A role on one of the resource's resource projects is not enough."
)


@access.describes(RESOURCE_TEAM_VIEW_ACCESS, needs_object=True)
def can_view_resource_team(request, view, obj: resources_models.Resource | None = None):
    # The rule list_users and team_members apply, through the view so that a
    # view's own can_view_scope_team applies too. Like them it is given the
    # user, not the request.
    if obj is not None and not view.can_view_scope_team(request.user, obj):
        raise exceptions.PermissionDenied(
            _("You do not have permission to list team members of this resource.")
        )


# Setting a resource end date from the consumer side takes one permission and
# only that one. Everyone else asks, through ResourceEndDateChangeRequest, and a
# holder of this same permission decides — so approving is never harder than
# doing it yourself, and no role can reach the outcome while bypassing review.
user_can_set_end_date_as_consumer = permission_factory(
    PermissionEnum.SET_RESOURCE_END_DATE,
    ["project.customer", "project"],
)


user_can_set_end_date_as_provider = permission_factory(
    PermissionEnum.SET_RESOURCE_END_DATE,
    ["offering.customer", "offering"],
)


def check_tos_consent_permission(request, view, obj=None):
    """
    Check if user has consented to Terms of Service for the resource's offering.
    """
    if not obj:
        return

    if not config.ENFORCE_USER_CONSENT_FOR_OFFERINGS:
        return

    user = request.user
    offering = obj.offering
    if has_support_access(request):
        return

    if not offering.plugin_options.get(
        "service_provider_can_create_offering_user", False
    ):
        return

    if not offering.has_terms_of_service():
        return

    consent = catalog_models.UserOfferingConsent.objects.filter(
        user=user,
        offering=offering,
        revocation_date__isnull=True,
    ).first()

    if not consent:
        raise exceptions.PermissionDenied(
            f"Terms of Service consent required for offering '{offering.name}'. "
            f"Please accept the Terms of Service before accessing this resource."
        )

    # If grace period has expired and consent version doesn't match,
    active_tos = offering.terms_of_service_configs.filter(is_active=True).first()
    if (
        active_tos
        and active_tos.requires_reconsent
        and not active_tos.is_grace_period_active()
        and consent.version != active_tos.version
    ):
        raise exceptions.PermissionDenied(
            f"Your Terms of Service consent for '{offering.name}' has expired. "
            f"Please accept the updated Terms of Service (version {active_tos.version}) "
        )
