"""Who may act on the marketplace's catalog."""

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions

from waldur_core.core import access
from waldur_core.core.permissions import has_staff_access
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    check_pat_permission,
    has_permission,
    has_permission_on_any_source,
    permission_factory,
    readable_by_support,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure.managers import get_connected_customers_by_permission
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.catalog.settings_groups import OfferingSettings
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
)
from waldur_mastermind.marketplace.managers import OfferingQuerySet
from waldur_mastermind.marketplace.permissions import user_holds_role_in_project_scope
from waldur_mastermind.marketplace.shared.permissions import any_permission

# A service provider manager holds their role on the ServiceProvider itself,
# while organization owners hold theirs on its customer; accept either.
SERVICE_PROVIDER_SOURCES = ["*", "customer"]


def on_url_service_provider(permission, sources=SERVICE_PROVIDER_SOURCES) -> dict:
    """``permission`` on the service provider named in the URL, as the views
    nested under it check it: on any of ``sources`` of the provider, ``"*"``
    being the provider itself."""
    return access.permission(
        permission,
        [
            "service_provider" if source == "*" else f"service_provider.{source}"
            for source in sources
        ],
    )


# Who may call a ProviderOfferingViewSet read action guarded only by its
# lookup: OfferingCustomersFilterBackend narrows it. Change the two together.
OFFERING_SEEN_ACCESS = access.custom(
    "Anyone the provider offering list shows the offering to, with no further "
    "check. It shows: " + OfferingQuerySet.USER_VISIBILITY
)


# Scopes an offering's provider-side settings may be administered from: the
# offering itself, its organization, or that organization's service provider.
# The traversal every update_* action on an offering applies. Shared with the
# read gates below so those — and the flags the detail serializer renders from
# them — cannot drift from the permission required to write.
OFFERING_ADMIN_SOURCES = catalog_utils.OFFERING_ADMIN_SOURCES

# The same two holders, reached from an offering: the provider's organization
# and the ServiceProvider record behind it.
OFFERING_PROVIDER_SOURCES = ["customer", "customer.serviceprovider"]

# Who reads an offering's statistics (its component and state counts): the
# provider's statistics, or the right to list this offering's orders, held on
# the offering (OFFERING.MANAGER and custom offering roles), its customer, or
# that customer's service provider. Either one is enough, so offering managers
# get in and no role or token that could read these before loses them. Staff
# pass through the permission checks themselves.
OFFERING_STATISTICS_PERMISSIONS = [
    readable_by_support(
        any_permission(
            permission_factory(
                PermissionEnum.GET_SERVICE_PROVIDER_STATISTICS,
                OFFERING_PROVIDER_SOURCES,
            ),
            permission_factory(
                PermissionEnum.LIST_ORDERS,
                OFFERING_ADMIN_SOURCES,
            ),
        )
    )
]


# Who can_register_service_provider lets register the organization named in
# the request as a service provider. Change the two together.
REGISTERS_SERVICE_PROVIDER = access.permission(
    PermissionEnum.REGISTER_SERVICE_PROVIDER, ["customer"]
)


def can_register_service_provider(request, customer):
    if has_staff_access(request):
        return

    if has_permission(request, PermissionEnum.REGISTER_SERVICE_PROVIDER, customer):
        return

    raise exceptions.PermissionDenied()


# Who ensure_offering_provider_access lets through. Change the two together.
OFFERING_PROVIDER_ROLES = (
    (RoleEnum.OFFERING_MANAGER, "offering"),
    (RoleEnum.CUSTOMER_OWNER, "customer"),
)


OFFERING_PROVIDER_ACCESS = access.any_of(
    access.staff_or_support(), access.role(OFFERING_PROVIDER_ROLES)
)


# The same, for a request naming several offerings.
OFFERINGS_PROVIDER_ACCESS = access.custom(
    "Staff and support, or who is an offering manager of, or an owner of the "
    "organization of, every offering the request names."
)


def ensure_offering_provider_access(user, offering):
    """Raise PermissionDenied unless the user is staff/support, a service
    manager of the offering, or an owner of the offering's customer."""
    if user.is_staff or user.is_support:
        return
    if offering.has_user(user, OfferingRole.MANAGER) or offering.customer.has_user(
        user, CustomerRole.OWNER
    ):
        return
    raise exceptions.PermissionDenied()


@access.describes(OFFERING_PROVIDER_ACCESS, needs_object=True)
def is_offering_provider(request, view, obj: catalog_models.Offering | None = None):
    if obj is not None:
        ensure_offering_provider_access(request.user, obj)


def restricted_offering_roles(offering) -> list:
    """Role names an offering is restricted to (empty if unrestricted)."""
    return list(LifecyclePluginOptions.of(offering).restricted_to_roles)


def offering_is_restricted(offering) -> bool:
    """True if the offering limits access to specific roles via
    plugin_options['restricted_to_roles']."""
    return bool(restricted_offering_roles(offering))


def user_active_role_names(user) -> set:
    """Names of all active roles held by the user, in any scope."""
    if user.is_anonymous:
        return set()
    return set(
        UserRole.objects.filter(is_active=True, user=user).values_list(
            "role__name", flat=True
        )
    )


def user_holds_restricted_role(user, project, offering) -> bool:
    """True if the user holds one of the offering's restricted roles in the
    given project or its customer. Used for per-project order authorization."""
    return user_holds_role_in_project_scope(
        user, project, restricted_offering_roles(offering)
    )


def user_holds_restricted_role_anywhere(user, offering, held_role_names=None) -> bool:
    """True if the user holds one of the offering's restricted roles in any
    scope. Used for the coarse catalog/is_accessible visibility check. Pass
    held_role_names (from user_active_role_names) to avoid a per-offering query."""
    role_names = restricted_offering_roles(offering)
    if not role_names:
        return True
    if held_role_names is None:
        held_role_names = user_active_role_names(user)
    return bool(set(role_names) & held_role_names)


@access.describes(
    access.custom(
        "Staff, or who holds "
        f"{PermissionEnum.UPDATE_OFFERING_THUMBNAIL.value} on the offering's "
        "organization while the offering is active, draft, paused or unavailable."
    ),
    needs_object=True,
)
def user_can_update_thumbnail(
    request, view, obj: catalog_models.Offering | None = None
):
    if not obj:
        return

    offering = obj

    if has_staff_access(request):
        return

    if offering.state not in (
        OfferingStates.ACTIVE,
        OfferingStates.DRAFT,
        OfferingStates.PAUSED,
        OfferingStates.UNAVAILABLE,
    ):
        raise exceptions.PermissionDenied(_("You are not allowed to update a logo."))
    else:
        if has_permission(
            request, PermissionEnum.UPDATE_OFFERING_THUMBNAIL, offering.customer
        ):
            return

    raise exceptions.PermissionDenied()


def has_offering_admin_permission(request, permission, offering) -> bool:
    """Whether the user holds one provider-side permission on this offering.

    One offering at a time: a list serializer's page is not an offering, and
    deciding for it on any one of them would answer for all the others.
    """
    if not isinstance(offering, catalog_models.Offering):
        return False

    return has_permission_on_any_source(
        request,
        permission,
        offering,
        OFFERING_ADMIN_SOURCES,
    )


def can_see_secret_options(request, instance) -> bool:
    """Whether the user may see an offering's secret options.

    Gated on the same permission, held on the same scopes, as changing them —
    so whoever may edit the integration settings may read them back. Anything
    narrower means a user editing a field rendered empty, overwriting a value
    they were never shown.
    """
    return has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_INTEGRATION, instance
    )


def can_update_offering_options(request, instance) -> bool:
    """Whether the user may change an offering's option settings.

    The other half of what the offering-update page offers: user input,
    resource options, backend ID rules and the compliance checklist. Rendered
    as a flag so the client can drop the controls it may not use instead of
    showing them and collecting a 403.
    """
    return has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_OPTIONS, instance
    )


def can_manage_tag(request, view, tag=None):
    """
    Check if user can update/delete a tag.
    Staff can manage any tag.
    Service providers can only manage tags they created.
    """
    if not tag:
        return

    user = request.user

    # Staff can manage any tag
    if has_staff_access(request):
        return

    # Creator can manage their own tag
    if tag.created_by and tag.created_by == user:
        return

    raise exceptions.PermissionDenied(_("You can only modify tags you created."))


def is_service_provider_or_staff(request, view, obj=None):
    """
    Check if user is staff or has service provider role.
    Used for tag creation - only service providers and staff can create tags.
    """
    from waldur_core.structure.managers import get_connected_customers

    user = request.user

    if has_staff_access(request):
        return

    # Check if user belongs to any service provider organization
    connected_customers = get_connected_customers(user)
    if catalog_models.ServiceProvider.objects.filter(
        customer_id__in=connected_customers,
    ).exists():
        return

    raise exceptions.PermissionDenied(
        _("Only staff and service providers can create tags.")
    )


@access.describes(
    access.custom("The route is open only while ENABLE_MARKDOWN_IMAGE_UPLOAD is on.")
)
def markdown_image_upload_is_enabled(request, view, obj=None):
    if not OfferingSettings.load().enable_markdown_image_upload:
        raise exceptions.PermissionDenied(_("Markdown image upload is disabled."))


def can_manage_offering_lifecycle(request, view, obj=None):
    """Check if non-staff users are allowed to manage offering lifecycle.

    When ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is False,
    only staff can perform offering lifecycle operations.
    """
    if has_staff_access(request):
        return
    if not OfferingSettings.load().allow_service_provider_offering_management:
        raise exceptions.PermissionDenied()


def can_view_offering_user_attribute_config(request, view, obj=None):
    """The owner, as before, or whoever manages the offering's users.

    A site agent runs as OFFERING.MANAGER and reads this config to learn which
    offering-user fields (e.g. email) it may request, so the read follows
    OFFERING.UPDATE_USER, held on the offering, its customer or its service
    provider (the latter covers CUSTOMER.MANAGER, which lives on the
    ServiceProvider and whose offering-user dialog in homeport fetches this
    config). Changing the config stays owner-only.
    """
    if not obj:
        return
    if structure_permissions._has_owner_access(
        request.user, obj.customer, has_staff_access(request)
    ):
        return
    if has_permission_on_any_source(
        request, PermissionEnum.UPDATE_OFFERING_USER, obj, OFFERING_ADMIN_SOURCES
    ):
        return
    raise exceptions.PermissionDenied()


def may_create_offerings(request) -> bool:
    """Whether the request may create an offering for some organization: the
    people a published offering template is for.

    A personal access token limits it as ``has_permission`` does: without
    CREATE_OFFERING among its permissions it may not, not even a staff
    user's, and a token bound to some objects may only for an organization
    it reaches.
    """
    user = request.user
    if not user.is_active:
        return False
    permission = PermissionEnum.CREATE_OFFERING
    # Without a token, or with an unbound one carrying the permission.
    unbound = check_pat_permission(request, permission)
    if user.is_staff and unbound:
        return True
    customer_ids = get_connected_customers_by_permission(user, permission)
    if unbound:
        return customer_ids.exists()
    return any(
        check_pat_permission(request, permission, customer)
        for customer in structure_models.Customer.objects.filter(id__in=customer_ids)
    )


@access.describes(
    access.permission(
        PermissionEnum.UPDATE_OFFERING, ["*", "customer", "customer.serviceprovider"]
    ),
    access.custom(
        "While ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is off, only staff may "
        "change an offering that is not a draft."
    ),
    needs_object=True,
)
def can_update_offering(request, view, obj: catalog_models.Offering | None = None):
    offering = obj

    if not offering:
        return

    if has_staff_access(request):
        return

    # Every action behind this gate changes the offering alone, so a token bound
    # to it or to its provider may use a role on its organization.
    has_update_permission = catalog_utils.can_update_offering_in_any_scope(
        request, offering, binding_on_path=True
    )

    if OfferingSettings.load().allow_service_provider_offering_management:
        if has_update_permission:
            return
        raise exceptions.PermissionDenied()
    else:
        if has_update_permission and offering.state == OfferingStates.DRAFT:
            return
        raise exceptions.PermissionDenied()
