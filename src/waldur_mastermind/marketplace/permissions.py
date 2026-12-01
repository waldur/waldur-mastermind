import functools

from django.contrib.contenttypes.models import ContentType
from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions

from waldur_core.configuration import config
from waldur_core.core import access
from waldur_core.core import exceptions as core_exceptions
from waldur_core.core.models import User
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.permissions.enums import PermissionEnum, RoleEnum
from waldur_core.permissions.fixtures import CustomerRole, OfferingRole
from waldur_core.permissions.models import UserRole
from waldur_core.permissions.utils import (
    check_pat_permission,
    has_permission,
    has_permission_on_any_source,
    permission_factory,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure.managers import get_connected_customers_by_permission
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.resources import utils as resources_utils

from . import models, utils
from .orders import order_rules

# Scopes an offering's provider-side settings may be administered from: the
# offering itself, its organization, or that organization's service provider.
# The traversal every update_* action on an offering applies. Shared with the
# read gates below so those — and the flags the detail serializer renders from
# them — cannot drift from the permission required to write.
OFFERING_ADMIN_SOURCES = catalog_utils.OFFERING_ADMIN_SOURCES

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
def is_offering_provider(request, view, obj: models.Offering | None = None):
    if obj is not None:
        ensure_offering_provider_access(request.user, obj)


def has_project_permission(request, permission, project):
    return has_permission(request, permission, project) or has_permission(
        request, permission, project.customer
    )


def restricted_offering_roles(offering) -> list:
    """Role names an offering is restricted to (empty if unrestricted)."""
    return offering.plugin_options.get("restricted_to_roles") or []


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


def user_holds_role_in_project_scope(user, project, role_names) -> bool:
    """True if the user holds one of role_names on the given project or its
    customer. An empty role_names means "no restriction" and returns True."""
    if not role_names:
        return True
    if user.is_anonymous:
        return False
    project_ct = ContentType.objects.get_for_model(structure_models.Project)
    customer_ct = ContentType.objects.get_for_model(structure_models.Customer)
    return (
        UserRole.objects.filter(is_active=True, user=user, role__name__in=role_names)
        .filter(
            Q(content_type=project_ct, object_id=project.id)
            | Q(content_type=customer_ct, object_id=project.customer_id)
        )
        .exists()
    )


def user_holds_restricted_role(user, project, offering) -> bool:
    """True if the user holds one of the offering's restricted roles in the
    given project or its customer. Used for per-project order authorization."""
    return user_holds_role_in_project_scope(
        user, project, restricted_offering_roles(offering)
    )


def offering_auto_approve_roles(offering) -> list:
    """Role names whose orders skip consumer review for this offering
    (plugin_options['auto_approve_for_roles'], empty if none). Independent of
    restricted_to_roles: governs approval, not visibility/ordering."""
    return offering.plugin_options.get("auto_approve_for_roles") or []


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


def user_can_approve_order_as_consumer(request_or_user, order: models.Order) -> bool:
    """Whether ORDER.APPROVE is held on the order's project or its organization.

    The rule of ``approve_by_consumer``. Pass the request where there is one,
    so that a personal access token needs ORDER.APPROVE among its scopes and a
    binding covering the project, and a staff token the staff scope.
    """
    if isinstance(request_or_user, User) and request_or_user.is_staff:
        return True
    return has_permission_on_any_source(
        request_or_user,
        PermissionEnum.APPROVE_ORDER,
        order,
        ["project", "project.customer"],
    )


def order_is_held_for_purchase_order(order: models.Order) -> bool:
    """The offering wants a purchase order document and this order has none.

    Nothing may clear the consumer step while this holds -- not a staff
    creator, not a review recorded up front. Termination is exempt: a purchase
    order covers spending, and there is no way to attach one to a terminate
    order in the first place.

    Callers that decide the consumer step outside
    ``order_should_not_be_reviewed_by_consumer`` -- proposal allocation
    stamping the review up front, and ``order_approval.evaluate_auto_approval``
    deciding whether a project rule may clear it -- ask this first, so the
    copies cannot drift apart.
    """
    return (
        order.type != OrderTypes.TERMINATE
        and order.offering.plugin_options.get("require_purchase_order_upload", False)
        and not order.attachment
    )


def order_autoapprove_is_disabled(order: models.Order) -> bool:
    """The offering forces manual consumer approval for this order.

    ``disable_autoapprove`` overrides every auto-approve mechanism -- the
    per-role and per-organisation skips below, the general APPROVE_ORDER
    fallback that would otherwise let any Owner or Manager self-approve their
    own order, and the project auto-approval rules in ``order_approval``.
    See docs/core-concepts/offering.md "Approval Flow".

    TERMINATE is exempt for the same reason ``require_purchase_order_upload``
    exempts it: the flag gates spend approval, and a termination reduces spend
    rather than committing it. It also avoids stranding a provider-initiated
    termination in TERMINATING with no consumer-side owner action possible to
    clear it.
    """
    return order.type != OrderTypes.TERMINATE and order.offering.plugin_options.get(
        "disable_autoapprove", False
    )


class ConsumerReviewFacts:
    """The facts of a real order that ``order_rules.CONSUMER_RULES`` read.

    Each is computed on first use, so deciding asks only what the rules up to
    the deciding one need.
    """

    def __init__(self, order: models.Order):
        self.order = order

    @functools.cached_property
    def user(self):
        # Read only once a rule needs it, as before the rules were data.
        return self.order.created_by

    @functools.cached_property
    def held_for_purchase_order(self):
        return order_is_held_for_purchase_order(self.order)

    @functools.cached_property
    def placed_automatically_with_review(self):
        return bool(
            self.order.placed_automatically and self.order.consumer_reviewed_by_id
        )

    @functools.cached_property
    def creator_is_staff(self):
        return self.user.is_staff

    @functools.cached_property
    def autoapprove_disabled(self):
        return bool(order_autoapprove_is_disabled(self.order))

    @functools.cached_property
    def offering_is_private(self):
        return self.order.offering.is_private

    @functools.cached_property
    def creator_can_approve_private_order(self):
        return has_project_permission(
            self.user, PermissionEnum.APPROVE_PRIVATE_ORDER, self.order.project
        )

    @functools.cached_property
    def service_provider_project_autoapprove(self):
        offering = self.order.offering
        return bool(
            offering.shared
            and offering.customer == self.order.project.customer
            and offering.plugin_options.get("auto_approve_in_service_provider_projects")
            is True
        )

    @functools.cached_property
    def termination_by_provider_owner(self):
        offering = self.order.offering
        return bool(
            self.order.type == OrderTypes.TERMINATE
            and offering.customer
            and structure_permissions._has_owner_access(self.user, offering.customer)
        )

    @functools.cached_property
    def creator_holds_auto_approve_role(self):
        roles = offering_auto_approve_roles(self.order.offering)
        return bool(
            roles
            and user_holds_role_in_project_scope(self.user, self.order.project, roles)
        )

    @functools.cached_property
    def creator_can_approve_order(self):
        return has_project_permission(
            self.user, PermissionEnum.APPROVE_ORDER, self.order.project
        )


def order_should_not_be_reviewed_by_consumer(order: models.Order):
    """Whether the order goes on without consumer review: the first rule of
    ``order_rules.CONSUMER_RULES`` that holds for it decides."""
    skips, _ = order_rules.decide(
        order_rules.CONSUMER_RULES, ConsumerReviewFacts(order)
    )
    return skips


@access.describes(
    access.any_of(
        access.owned("The order's creator."),
        access.permission(PermissionEnum.REJECT_ORDER, ["project", "project.customer"]),
    ),
    needs_object=True,
)
def user_can_reject_order_as_consumer(request, view, order=None):
    if not order:
        return

    user = request.user

    if user == order.created_by:
        return

    if has_project_permission(request, PermissionEnum.REJECT_ORDER, order.project):
        return

    raise exceptions.PermissionDenied()


@access.describes(
    access.custom(
        "Staff. For an offering that is not shared, also who holds "
        f"{PermissionEnum.LIST_IMPORTABLE_RESOURCES.value} on the offering's "
        "project or organization."
    ),
    needs_object=True,
)
def user_can_list_importable_resources(
    request, view, offering: models.Offering | None = None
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


def check_offering_restriction(request, project, offering):
    """Raise unless the user holds one of the roles the offering is restricted
    to, in the given project or its customer. Staff and support outrank the
    restriction; a personal access token only with the staff or support scope."""
    if has_support_access(request):
        return
    if offering_is_restricted(offering) and not user_holds_restricted_role(
        request.user, project, offering
    ):
        raise exceptions.PermissionDenied(
            _("This offering is restricted to designated project roles.")
        )


def check_order_creation_permission(request, view, resource: models.Resource = None):
    """Authorize the order a resource action is about to create.

    Actions such as limit updates or plan switches do not merely mutate the
    resource, they submit a marketplace order on the consumer's behalf. They
    must therefore satisfy the same authorization as submitting that order
    directly: CREATE_ORDER in the consumer project, plus the offering's role
    restriction. Otherwise a role granted only the resource-level permission
    could mint orders it is not entitled to, and an offering restricted to
    designated roles could be grown by changing an existing resource instead of
    ordering a new one.
    """
    if resource is None:
        return

    if has_support_access(request):
        return

    project = resource.project

    check_offering_restriction(request, project, resource.offering)

    if not has_project_permission(request, PermissionEnum.CREATE_ORDER, project):
        raise exceptions.PermissionDenied(
            _("You are not allowed to create orders in this project.")
        )


def check_order_creation_permission_for_options(
    request, view, resource: models.Resource = None
):
    """Order authorization for resource option changes.

    Option changes only produce an order when the offering opts in; otherwise
    they are written straight to the resource and no order permission applies.
    Service providers acting on their own offering are exempt, because
    CREATE_ORDER is a consumer-side permission that a provider does not hold in
    the consumer's project.
    """
    if resource is None:
        return

    if not resource.offering.plugin_options.get(
        "create_orders_on_resource_option_change"
    ):
        return

    check_order_creation_permission_as_consumer(request, view, resource)


def check_order_creation_permission_as_consumer(request, view, resource):
    """Order creation rights, from which the offering's provider is exempt."""
    if has_permission(
        request, PermissionEnum.UPDATE_RESOURCE_OPTIONS, resource.offering.customer
    ):
        return

    check_order_creation_permission(request, view, resource)


# Provider side of an order: a role on the offering, on the provider
# organization, or on its ServiceProvider (a service provider manager). The
# consumer side (project, project.customer) is deliberately absent, so a
# provider-scoped grant never reaches orders the organization places itself.
ORDER_PROVIDER_SOURCES = [
    "offering",
    "offering.customer",
    "offering.customer.serviceprovider",
]


def may_lower_increase_only_limits(
    request, resource: models.Resource, plan=None
) -> bool:
    """Whether the user may lower the limits of ``resource`` that may only grow.

    True at once when no component of the resource, under ``plan`` if given,
    is restricted, so that the roles are looked up only when it matters. The
    restriction binds the consumer. Staff, and the offering's provider, who
    would approve the update order anyway, are exempt.
    """
    if not utils.increase_only_components(resource, plan):
        return True
    if has_staff_access(request):
        return True
    return has_permission_on_any_source(
        request,
        PermissionEnum.APPROVE_ORDER,
        resource,
        ORDER_PROVIDER_SOURCES,
        binding_on_path=True,
    )


def validate_resource_terminate_state(resource: models.Resource) -> None:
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
    request, view, obj: models.Resource | None = None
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
def can_link_robot_account_users(request, view, obj: models.Resource | None = None):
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
def can_view_resource_team(request, view, obj: models.Resource | None = None):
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


@access.describes(
    access.custom(
        "Staff, or who holds "
        f"{PermissionEnum.UPDATE_OFFERING_THUMBNAIL.value} on the offering's "
        "organization while the offering is active, draft, paused or unavailable."
    ),
    needs_object=True,
)
def user_can_update_thumbnail(request, view, obj: models.Offering | None = None):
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


def _has_offering_admin_permission(request, permission, offering) -> bool:
    """Whether the user holds one provider-side permission on this offering.

    One offering at a time: a list serializer's page is not an offering, and
    deciding for it on any one of them would answer for all the others.
    """
    if not isinstance(offering, models.Offering):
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
    return _has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_INTEGRATION, instance
    )


def can_update_agent_configuration(request, instance) -> bool:
    """Whether the user may change where an offering's site agent connects or
    what it runs: the trust-sensitive part of its agent configuration."""
    return _has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_AGENT_CONFIGURATION, instance
    )


def can_update_offering_options(request, instance) -> bool:
    """Whether the user may change an offering's option settings.

    The other half of what the offering-update page offers: user input,
    resource options, backend ID rules and the compliance checklist. Rendered
    as a flag so the client can drop the controls it may not use instead of
    showing them and collecting a 403.
    """
    return _has_offering_admin_permission(
        request, PermissionEnum.UPDATE_OFFERING_OPTIONS, instance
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

    consent = models.UserOfferingConsent.objects.filter(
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
    if models.ServiceProvider.objects.filter(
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
    if not config.ENABLE_MARKDOWN_IMAGE_UPLOAD:
        raise exceptions.PermissionDenied(_("Markdown image upload is disabled."))


def can_manage_offering_lifecycle(request, view, obj=None):
    """Check if non-staff users are allowed to manage offering lifecycle.

    When ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT is False,
    only staff can perform offering lifecycle operations.
    """
    if has_staff_access(request):
        return
    if not config.ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT:
        raise exceptions.PermissionDenied()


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
