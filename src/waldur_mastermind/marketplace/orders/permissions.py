"""Who may act on the marketplace's orders."""

import functools

from django.utils.translation import gettext_lazy as _
from rest_framework import exceptions, serializers

from waldur_core.core import access
from waldur_core.core.models import User
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.permissions.enums import PermissionEnum
from waldur_core.permissions.utils import (
    has_permission,
    has_permission_on_any_source,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import permissions as structure_permissions
from waldur_core.structure import utils as structure_utils
from waldur_mastermind.marketplace.catalog import limits as catalog_limits
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog.permissions import (
    offering_is_restricted,
    user_holds_restricted_role,
)
from waldur_mastermind.marketplace.catalog.plugin_options import LifecyclePluginOptions
from waldur_mastermind.marketplace.enums import (
    OrderTypes,
)
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import order_rules
from waldur_mastermind.marketplace.orders import queries as order_queries
from waldur_mastermind.marketplace.permissions import (
    ORDER_PROVIDER_SOURCES,
    has_project_permission,
    user_holds_role_in_project_scope,
)
from waldur_mastermind.marketplace.resources import models as resources_models


def check_public_offering_permission(
    offering: catalog_models.Offering, project: structure_models.Project, request
):
    """The project's organization may order the public ``offering``."""
    # Staff can override access policy restrictions
    if has_staff_access(request):
        return

    # Order is ok if organization groups are not defined for offering
    if not offering.organization_groups.count():
        return

    # Order is ok if consumer and provider organization groups match
    if (
        project.customer.organization_groups.exists()
        and offering.organization_groups.filter(
            id__in=project.customer.organization_groups.all()
        ).exists()
    ):
        return

    raise serializers.ValidationError(
        _(
            "This offering is not available for ordering due to the org group limitation."
        )
    )


def may_order_in_project(request, project: structure_models.Project) -> bool:
    """Whether the caller may place orders in ``project``: support and staff
    anywhere, else who holds ORDER.CREATE on the project or its organization."""
    return has_support_access(request) or has_project_permission(
        request, PermissionEnum.CREATE_ORDER, project
    )


def check_plan_permission(
    plan: catalog_models.Plan, project: structure_models.Project, request
):
    """The project's organization may order on ``plan``, by its organization
    groups."""
    plans = catalog_models.Plan.objects.filter(pk=plan.pk)
    if order_queries.plans_open_to(plans, project, request).exists():
        return
    raise serializers.ValidationError(
        {
            "plan": _(
                "This plan is not available for ordering due to the org group "
                "limitation."
            )
        }
    )


def check_private_offering_permission(
    offering: catalog_models.Offering, project: structure_models.Project, request
):
    """The project's organization may order the private ``offering``."""
    # Staff can override access policy restrictions, unless the resource
    # would be rejected later for using private service settings of another
    # organization.
    if has_staff_access(request):
        scope = offering.scope
        if not isinstance(
            scope, structure_models.ServiceSettings
        ) or structure_utils.is_service_settings_available_for_project(scope, project):
            return

    # Order is ok if consumer and provider organization is the same
    if offering.customer == project.customer:
        return

    # Order is ok if consumer and provider project is the same
    if offering.project == project:
        return

    raise serializers.ValidationError(
        _('Offering "%s" is not allowed in organization "%s".')
        % (offering.name, project.customer.name)
    )


def offering_auto_approve_roles(offering) -> list:
    """Role names whose orders skip consumer review for this offering
    (plugin_options['auto_approve_for_roles'], empty if none). Independent of
    restricted_to_roles: governs approval, not visibility/ordering."""
    return list(LifecyclePluginOptions.of(offering).auto_approve_for_roles)


def user_can_approve_order_as_consumer(
    request_or_user, order: orders_models.Order
) -> bool:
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


def order_is_held_for_purchase_order(order: orders_models.Order) -> bool:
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
        and LifecyclePluginOptions.of(order.offering).require_purchase_order_upload
        and not order.attachment
    )


def order_autoapprove_is_disabled(order: orders_models.Order) -> bool:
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
    return (
        order.type != OrderTypes.TERMINATE
        and LifecyclePluginOptions.of(order.offering).disable_autoapprove
    )


class ConsumerReviewFacts:
    """The facts of a real order that ``order_rules.CONSUMER_RULES`` read.

    Each is computed on first use, so deciding asks only what the rules up to
    the deciding one need.
    """

    def __init__(self, order: orders_models.Order):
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
            and LifecyclePluginOptions.of(
                offering
            ).auto_approve_in_service_provider_projects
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


def order_should_not_be_reviewed_by_consumer(order: orders_models.Order):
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


def check_order_creation_permission(
    request, view, resource: resources_models.Resource | None = None
):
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
    request, view, resource: resources_models.Resource | None = None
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

    if not LifecyclePluginOptions.of(
        resource.offering
    ).create_orders_on_resource_option_change:
        return

    check_order_creation_permission_as_consumer(request, view, resource)


def check_order_creation_permission_as_consumer(request, view, resource):
    """Order creation rights, from which the offering's provider is exempt."""
    if has_permission(
        request, PermissionEnum.UPDATE_RESOURCE_OPTIONS, resource.offering.customer
    ):
        return

    check_order_creation_permission(request, view, resource)


@access.describes(
    access.any_of(
        access.permission(
            PermissionEnum.UPDATE_RESOURCE_OPTIONS, ["offering.customer"]
        ),
        access.permission(PermissionEnum.CREATE_ORDER, ["project"]),
    ),
    needs_object=True,
)
def check_order_creation_permission_for_release(
    request, view, resource: resources_models.Resource | None = None
):
    """Order authorization for a release change, which is always an order:
    the consumer needs order creation rights; the offering's provider does not."""
    if resource is None:
        return
    check_order_creation_permission_as_consumer(request, view, resource)


def may_lower_increase_only_limits(
    request, resource: resources_models.Resource, plan=None
) -> bool:
    """Whether the user may lower the limits of ``resource`` that may only grow.

    True at once when no component of the resource, under ``plan`` if given,
    is restricted, so that the roles are looked up only when it matters. The
    restriction binds the consumer. Staff, and the offering's provider, who
    would approve the update order anyway, are exempt.
    """
    if not catalog_limits.increase_only_components(resource, plan):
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
