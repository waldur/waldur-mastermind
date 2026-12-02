"""Why a user can or cannot act on an object: the rules and their evaluation.

``RULES`` is the action vocabulary of ``explain_access``. Each entry stands for
one REST endpoint and names what that endpoint checks: a permission held on the
object or on one of its ``sources`` (attribute paths relative to the object,
``"*"`` for the object itself, as ``permission_factory`` takes them), or, for
the read actions, the list filter the endpoint narrows by.

The verdict is never derived from the table alone. It comes from the functions
the endpoint runs -- ``has_permission_on_any_source`` for a permission, the
REST visibility filters for a read, and the endpoint's validators for what
refuses the action whatever the roles -- and the table only says which of them
to call with what. The grant paths explain the verdict: they are the
``UserRole`` rows those same functions match. ``test_explain_access`` runs
every entry against the endpoint itself, so the two cannot drift apart.

Everything is evaluated by roles. Network rules -- an organization that limits
the portal to some networks, an offering that conceals resources outside its
subnets -- depend on where the user connects from, which nothing here knows;
where one applies, the answer says so as a caveat.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from django.contrib.auth.models import AnonymousUser
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.core.exceptions import PermissionDenied as DjangoPermissionDenied
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db.models import Count, Model, Q, QuerySet
from django.http import Http404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound
from rest_framework.exceptions import PermissionDenied as RestPermissionDenied

from waldur_core.configuration import config
from waldur_core.core.models import User
from waldur_core.core.validators import StateValidator
from waldur_core.permissions import global_scope
from waldur_core.permissions.enums import GLOBAL_DENIED_PERMISSIONS, PermissionEnum
from waldur_core.permissions.models import (
    GlobalRoleScope,
    Role,
    RoleAvailability,
    UserRole,
)
from waldur_core.permissions.utils import (
    get_create_permission,
    get_scope_ancestors,
    get_scope_project,
    global_grant_sees_all,
    has_permission,
    has_permission_on_any_source,
    scope_keys_q,
)
from waldur_core.structure import models as structure_models
from waldur_core.structure import utils as structure_utils
from waldur_core.structure import views as structure_views
from waldur_core.structure.managers import (
    filter_queryset_for_user,
    get_connected_customers_by_permission,
)
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.marketplace import permissions as marketplace_permissions
from waldur_mastermind.marketplace import provider_offerings, service_providers
from waldur_mastermind.marketplace.catalog import models as catalog_models
from waldur_mastermind.marketplace.catalog import permissions as catalog_permissions
from waldur_mastermind.marketplace.catalog import serializers as catalog_serializers
from waldur_mastermind.marketplace.catalog import utils as catalog_utils
from waldur_mastermind.marketplace.catalog import views as catalog_views
from waldur_mastermind.marketplace.enums import (
    OfferingStates,
    OrderStates,
    OrderTypes,
)
from waldur_mastermind.marketplace.managers import filter_orders_for_user
from waldur_mastermind.marketplace.orders import models as orders_models
from waldur_mastermind.marketplace.orders import utils as orders_utils
from waldur_mastermind.marketplace.orders import views as orders_views
from waldur_mastermind.marketplace.resources import models as resources_models
from waldur_mastermind.marketplace.resources import permissions as resources_permissions
from waldur_mastermind.marketplace.resources import utils as resources_utils
from waldur_mastermind.marketplace.resources import views as resources_views
from waldur_mastermind.marketplace.resources.filters import (
    ResourceAccessSubnetConcealmentFilterBackend,
)

logger = logging.getLogger(__name__)


class TargetType(StrEnum):
    ORGANIZATION = "organization"
    PROJECT = "project"
    RESOURCE = "resource"
    ORDER = "order"
    OFFERING = "offering"


class Verdict(StrEnum):
    ALLOWED = "allowed"
    DENIED = "denied"
    # No role the caller may see grants it. Platform staff and support and
    # site-wide roles, which only staff see, are not considered.
    DENIED_BY_VISIBLE_ROLES = "denied_by_visible_roles"
    # Something that decides the answer lies outside what the caller may see.
    UNDETERMINED = "undetermined"


# Hidden from every non-staff caller, whoever is asked about: they say nothing
# about the target or the user, so a denial past them is still an answer.
PLATFORM_ROLES = "platform roles (staff and support)"
SITE_WIDE_ROLES = "site-wide roles"
PLATFORM_HIDDEN = frozenset({PLATFORM_ROLES, SITE_WIDE_ROLES})
# The same text for every user, so that it gives nothing away.
VISIBLE_ROLES_NOTE = (
    "Platform staff, support and site-wide roles are not considered; they may "
    "still grant access."
)


class Blocker(StrEnum):
    USER_INACTIVE = "user_inactive"
    PROJECT_TERMINATED = "project_terminated"
    PROJECT_EXPIRED = "project_expired"
    ORGANIZATION_BLOCKED = "organization_blocked"
    ORGANIZATION_ARCHIVED = "organization_archived"
    OFFERING_NOT_AVAILABLE = "offering_not_available"
    OFFERING_RESTRICTED = "offering_restricted"
    RESOURCE_STATE = "resource_state"
    ORDER_NOT_PENDING = "order_not_pending"
    RESOURCE_IN_OTHER_PROJECT = "resource_in_other_project"
    OFFERING_ARCHIVED = "offering_archived"
    OFFERING_LOCKED = "offering_locked"
    OFFERING_NOT_SHARED = "offering_not_shared"
    PROJECT_NOT_EMPTY = "project_not_empty"
    PENDING_ORDER = "pending_order"
    # A check of the endpoint that none of the codes above names.
    ENDPOINT_RULE = "endpoint_rule"


class PathKind(StrEnum):
    ROLE = "role"
    SITE_ROLE = "site_role"
    STAFF = "staff"
    SUPPORT = "support"
    # A visibility rule that is not a role, such as a read-only grant.
    OTHER = "other"


# Readers of the event and the model see these names, not model names.
SCOPE_LABELS = {
    structure_models.Customer: "organization",
    structure_models.Project: "project",
    catalog_models.Offering: "offering",
    catalog_models.ServiceProvider: "service provider",
    resources_models.Resource: "resource",
    GlobalRoleScope: "site",
}


def scope_label(scope) -> str:
    return SCOPE_LABELS.get(type(scope), str(scope._meta.verbose_name))


@dataclass(frozen=True)
class ActionRule:
    target: TargetType
    action: str
    # The REST endpoint the action stands for.
    endpoint: str
    # What the endpoint checks: the permission (None for a read open to any
    # role) and where it may be held, relative to ``on``.
    permission: PermissionEnum | None
    sources: tuple[str, ...]
    # How the verdict is reached: "permission" runs has_permission_on_any_source,
    # "visibility" the list filter of the endpoint (``VISIBILITY_CHECKS``).
    kind: str = "permission"
    # The object the permission is checked on: the target, or the project an
    # offering is ordered into.
    on: str = "target"
    # Only for an order in this state (approval is one endpoint per step).
    order_state: int | None = None
    # Changes something, so a blocked or archived organization refuses it.
    mutating: bool = True
    # The viewset and action whose ``<action>_validators`` the endpoint runs
    # on the object; they are run here too, as blockers.
    view: type | None = None
    view_action: str = ""
    # Support passes the check without a role (has_support_access), as for
    # placing an order.
    support_passes: bool = False

    @property
    def key(self) -> str:
        return f"{self.target.value}.{self.action}"

    @property
    def passes_support(self) -> bool:
        """Whether the support flag alone passes: reads, and support's actions."""
        return self.kind == VISIBILITY or self.support_passes


PERMISSION = "permission"
VISIBILITY = "visibility"

RULES: tuple[ActionRule, ...] = (
    ActionRule(
        TargetType.ORGANIZATION,
        "view",
        "GET /api/customers/{uuid}/",
        None,
        ("*",),
        kind=VISIBILITY,
        mutating=False,
    ),
    ActionRule(
        TargetType.ORGANIZATION,
        "update",
        "PATCH /api/customers/{uuid}/",
        PermissionEnum.UPDATE_CUSTOMER,
        ("*",),
        view=structure_views.CustomerViewSet,
        view_action="partial_update",
    ),
    ActionRule(
        TargetType.ORGANIZATION,
        "manage_team",
        "POST /api/customers/{uuid}/add_user/",
        PermissionEnum.CREATE_CUSTOMER_PERMISSION,
        ("*",),
    ),
    ActionRule(
        TargetType.ORGANIZATION,
        "see_billing",
        "GET /api/invoices/?customer_uuid={uuid}",
        PermissionEnum.LIST_INVOICES,
        ("*",),
        kind=VISIBILITY,
        mutating=False,
    ),
    ActionRule(
        TargetType.PROJECT,
        "view",
        "GET /api/projects/{uuid}/",
        PermissionEnum.LIST_PROJECTS,
        ("*", "customer"),
        kind=VISIBILITY,
        mutating=False,
    ),
    ActionRule(
        TargetType.PROJECT,
        "update",
        "PATCH /api/projects/{uuid}/",
        PermissionEnum.UPDATE_PROJECT,
        ("*", "customer"),
        view=structure_views.ProjectViewSet,
        view_action="partial_update",
    ),
    ActionRule(
        TargetType.PROJECT,
        "delete",
        "DELETE /api/projects/{uuid}/",
        PermissionEnum.DELETE_PROJECT,
        ("customer",),
        view=structure_views.ProjectViewSet,
        view_action="destroy",
    ),
    ActionRule(
        TargetType.PROJECT,
        "manage_team",
        "POST /api/projects/{uuid}/add_user/",
        PermissionEnum.CREATE_PROJECT_PERMISSION,
        ("*", "customer"),
    ),
    ActionRule(
        TargetType.PROJECT,
        "order",
        "POST /api/marketplace-orders/",
        PermissionEnum.CREATE_ORDER,
        ("*", "customer"),
        support_passes=True,
    ),
    ActionRule(
        TargetType.RESOURCE,
        "view",
        "GET /api/marketplace-resources/{uuid}/",
        PermissionEnum.LIST_RESOURCES,
        ("project", "project.customer"),
        kind=VISIBILITY,
        mutating=False,
    ),
    ActionRule(
        TargetType.RESOURCE,
        "terminate",
        "POST /api/marketplace-resources/{uuid}/terminate/ "
        "(or marketplace-provider-resources for the provider)",
        PermissionEnum.TERMINATE_RESOURCE,
        tuple(resources_utils.TERMINATE_RESOURCE_SOURCES),
        view=resources_views.BaseResourceViewSet,
        view_action="terminate",
    ),
    ActionRule(
        TargetType.ORDER,
        "view",
        "GET /api/marketplace-orders/{uuid}/",
        PermissionEnum.LIST_ORDERS,
        # The consumer's side and the provider's (filter_orders_for_user).
        (
            "project",
            "project.customer",
            *marketplace_permissions.ORDER_PROVIDER_SOURCES,
        ),
        kind=VISIBILITY,
        mutating=False,
    ),
    ActionRule(
        TargetType.ORDER,
        "approve",
        "POST /api/marketplace-orders/{uuid}/approve_by_consumer/",
        PermissionEnum.APPROVE_ORDER,
        ("project", "project.customer"),
        order_state=OrderStates.PENDING_CONSUMER,
        view=orders_views.OrderViewSet,
        view_action="approve_by_consumer",
    ),
    ActionRule(
        TargetType.ORDER,
        "approve",
        "POST /api/marketplace-orders/{uuid}/approve_by_provider/",
        PermissionEnum.APPROVE_ORDER,
        tuple(marketplace_permissions.ORDER_PROVIDER_SOURCES),
        order_state=OrderStates.PENDING_PROVIDER,
        view=orders_views.OrderViewSet,
        view_action="approve_by_provider",
    ),
    ActionRule(
        TargetType.OFFERING,
        "order",
        "POST /api/marketplace-orders/",
        PermissionEnum.CREATE_ORDER,
        ("*", "customer"),
        on="project",
        support_passes=True,
    ),
    ActionRule(
        TargetType.OFFERING,
        "manage",
        "POST /api/marketplace-provider-offerings/{uuid}/update_overview/",
        PermissionEnum.UPDATE_OFFERING,
        tuple(catalog_utils.OFFERING_ADMIN_SOURCES),
        view=provider_offerings.ProviderOfferingViewSet,
        view_action="update_overview",
    ),
    ActionRule(
        TargetType.OFFERING,
        "manage_team",
        "POST /api/marketplace-provider-offerings/{uuid}/add_user/",
        PermissionEnum.CREATE_OFFERING_PERMISSION,
        ("*", "customer"),
    ),
)

# The action each target type is asked about when none is given.
DEFAULT_ACTIONS = {
    TargetType.ORGANIZATION: "view",
    TargetType.PROJECT: "view",
    TargetType.RESOURCE: "view",
    TargetType.ORDER: "view",
    TargetType.OFFERING: "manage",
}


def actions_for(target: TargetType) -> list[str]:
    return list(dict.fromkeys(r.action for r in RULES if r.target == target))


ALL_ACTIONS = list(dict.fromkeys(r.action for r in RULES))


def find_rule(target: TargetType, action: str, obj) -> ActionRule | None:
    """The rule for ``action`` on ``obj``; an order's approval by its step."""
    candidates = [r for r in RULES if r.target == target and r.action == action]
    if not candidates:
        return None
    if len(candidates) > 1 and isinstance(obj, orders_models.Order):
        for rule in candidates:
            if rule.order_state == obj.state:
                return rule
    return candidates[0]


# Visibility checks: the list filter of each read endpoint, by the user's roles.


def _customer_visible(user, customer) -> bool:
    return filter_queryset_for_user(
        structure_models.Customer.objects.filter(pk=customer.pk), user
    ).exists()


def _billing_visible(user, customer) -> bool:
    # The invoice list's filter: Invoice.Permissions is customer_path
    # "customer" with LIST_INVOICES as its list permission.
    if not user.is_active:
        return False
    if user.is_staff or user.is_support:
        return True
    if global_grant_sees_all(user, PermissionEnum.LIST_INVOICES):
        return True
    return structure_models.Customer.objects.filter(
        pk=customer.pk,
        id__in=get_connected_customers_by_permission(
            user, PermissionEnum.LIST_INVOICES
        ),
    ).exists()


def _project_visible(user, project) -> bool:
    return filter_queryset_for_user(
        structure_models.Project.objects.filter(pk=project.pk), user, read_only=True
    ).exists()


def _resource_visible(user, resource) -> bool:
    # The roles part of the consumer resource list (filter_resources_for_consumer
    # adds the network rules on top).
    if not user.is_active:
        return False
    return (
        resources_models.Resource.objects.get_queryset()
        .filter(pk=resource.pk)
        .filter_for_service_consumer(user, read_only=True)
        .exists()
    )


def _order_visible(user, order) -> bool:
    # The roles part of the order list (filter_orders_by_resource_visibility
    # adds the network rules on top).
    if not user.is_active:
        return False
    return filter_orders_for_user(
        orders_models.Order.objects.filter(pk=order.pk), user
    ).exists()


VISIBILITY_CHECKS: dict[str, Callable] = {
    "organization.view": _customer_visible,
    "organization.see_billing": _billing_visible,
    "project.view": _project_visible,
    "resource.view": _resource_visible,
    "order.view": _order_visible,
}


def walk(obj: Model, path: str) -> Model | None:
    """The object at ``path`` from ``obj``, or None where the chain ends."""
    if path == "*":
        return obj
    current = obj
    for part in path.split("."):
        try:
            current = getattr(current, part)
        except (AttributeError, ObjectDoesNotExist):
            return None
        if current is None:
            return None
    return current


def real_verdict(rule: ActionRule, user, obj) -> bool:
    """What the endpoint's own check answers for ``user``'s roles on ``obj``."""
    if rule.kind == VISIBILITY:
        return VISIBILITY_CHECKS[rule.key](user, obj)
    if rule.permission is None:
        return False
    if rule.support_passes and user.is_active and user.is_support:
        return True
    try:
        return has_permission_on_any_source(
            user, rule.permission, obj, list(rule.sources)
        )
    except AttributeError:
        return False


# The scopes a grant can sit on


def _key(scope: Model) -> tuple[int, int]:
    return ContentType.objects.get_for_model(type(scope)).id, scope.pk


def _row_key(row: UserRole) -> tuple[int, int]:
    """The scope key of a grant, from its own columns (no query)."""
    # ScopeMixin declares the content_type foreign key; Django adds its
    # content_type_id column attribute, which the stubs do not declare.
    content_type_id = row.content_type_id  # pyright: ignore[reportAttributeAccessIssue]
    return content_type_id, int(row.object_id or 0)


@dataclass
class RuleScopes:
    """Where a grant passing the rule can sit. ``sources`` need the rule's
    permission; ``extra`` scopes open a read with any role."""

    sources: list[tuple[str, Model]]
    extra: list[tuple[str, Model]]

    def all(self) -> list[tuple[str, Model]]:
        return [*self.sources, *self.extra]


def source_scopes(rule: ActionRule, obj: Model) -> list[tuple[str, Model]]:
    """(source path, object) for each source the chain reaches."""
    result = []
    for path in rule.sources:
        scope = walk(obj, path)
        if scope is not None:
            result.append((path, scope))
    return result


def _scopes_with_roles(model, queryset) -> list[Model]:
    """The objects of ``queryset`` someone holds an active role on."""
    ct = ContentType.objects.get_for_model(model)
    held = UserRole.objects.filter(is_active=True, content_type=ct).values("object_id")
    return list(queryset.filter(id__in=held))


def rule_scopes(rule: ActionRule, obj: Model) -> RuleScopes:
    """The rule's sources on ``obj``, plus the scopes whose roles open a read
    beyond them: any role in a project of an organization opens the
    organization, a role on a resource opens its project
    (managers.filter_queryset_for_user), and any role on a resource opens the
    resource itself (filter_for_service_consumer)."""
    extra: list[tuple[str, Model]] = []
    if rule.key == "organization.view":
        projects = structure_models.Project.available_objects.filter(
            customer=obj
        ).select_related("customer")
        extra = [
            ("contained", p)
            for p in _scopes_with_roles(structure_models.Project, projects)
        ]
    elif rule.key == "project.view":
        resources = resources_models.Resource.objects.filter(project=obj)
        extra = [
            ("contained", r)
            for r in _scopes_with_roles(resources_models.Resource, resources)
        ]
    elif rule.key == "resource.view":
        extra = [("*", obj)]
    return RuleScopes(source_scopes(rule, obj), extra)


def _site_scope() -> GlobalRoleScope | None:
    if not global_scope.scope_may_exist():
        return None
    return GlobalRoleScope.objects.first()


def _site_applies(permission) -> bool:
    return permission is not None and permission not in GLOBAL_DENIED_PERMISSIONS


# Grant paths


def _ref(obj) -> dict:
    return {"uuid": obj.uuid.hex, "name": str(getattr(obj, "name", obj))}


def _user_ref(user) -> dict | None:
    if user is None:
        return None
    return {"uuid": user.uuid.hex, "name": user.full_name or user.username}


@dataclass
class GrantPath:
    kind: PathKind
    description: str
    scope: Model | None = None
    user_role: UserRole | None = None
    source: str | None = None

    @property
    def inherited(self) -> bool:
        return self.source not in (None, "*")

    def as_dict(self) -> dict:
        role = self.user_role
        now = timezone.now()
        expiry = role.expiration_time if role else None
        return {
            "kind": self.kind.value,
            "description": self.description,
            "role": role.role.name if role else None,
            "scope_type": scope_label(self.scope) if self.scope is not None else None,
            "scope": (
                _ref(self.scope)
                if self.scope is not None
                and not isinstance(self.scope, GlobalRoleScope)
                else None
            ),
            "inherited": self.inherited,
            "granted_by": _user_ref(role.created_by) if role else None,
            "granted_at": role.created.isoformat() if role else None,
            "expires_at": expiry.isoformat() if expiry else None,
            # Expired, but the expiry sweep (check_expired_permissions) has
            # not revoked it yet: the check still counts it until then.
            "expired": bool(expiry and expiry <= now),
        }


def _describe(row: UserRole, scope: Model, source: str, target: Model) -> str:
    if isinstance(scope, GlobalRoleScope):
        return f"{row.role.name}, a site-wide role, which holds it on every object"
    text = f"{row.role.name} on {scope_label(scope)} '{scope}'"
    if source == "contained":
        return f"{text}, which opens the {scope_label(target)} to read"
    if source != "*":
        return f"{text}, which reaches the {scope_label(target)}"
    return text


class GrantIndex:
    """The grants that pass a rule on one object, in as few queries as the
    number of scope types: one query for the rows, the scopes already known."""

    def __init__(
        self,
        rule: ActionRule,
        obj: Model,
        scopes: RuleScopes,
        visible: Callable[[Model], bool] = lambda scope: True,
        include_site: bool = True,
    ):
        self.rule = rule
        self.obj = obj
        self.by_key: dict[tuple[int, int], tuple[str, Model, bool]] = {}
        for source, scope in scopes.sources:
            if visible(scope):
                self.by_key.setdefault(_key(scope), (source, scope, True))
        for source, scope in scopes.extra:
            if visible(scope):
                self.by_key.setdefault(_key(scope), (source, scope, False))
        site = (
            _site_scope() if include_site and _site_applies(rule.permission) else None
        )
        if site is not None:
            self.by_key[_key(site)] = ("site", site, True)

    def rows(self) -> QuerySet[UserRole]:
        needs_permission = [k for k, v in self.by_key.items() if v[2]]
        any_role = [k for k, v in self.by_key.items() if not v[2]]
        query = Q()
        if needs_permission:
            part = scope_keys_q(needs_permission)
            if self.rule.permission is not None:
                part &= Q(role__permissions__permission=self.rule.permission)
            query |= part
        if any_role:
            query |= scope_keys_q(any_role)
        if not query:
            return UserRole.objects.none()
        return (
            UserRole.objects.filter(query, is_active=True)
            .select_related("user", "role", "created_by")
            .distinct()
        )

    def path(self, row: UserRole) -> GrantPath:
        source, scope, _ = self.by_key[_row_key(row)]
        kind = PathKind.SITE_ROLE if source == "site" else PathKind.ROLE
        return GrantPath(
            kind,
            _describe(row, scope, source, self.obj),
            scope=scope,
            user_role=row,
            source=source,
        )


def grant_paths(rule: ActionRule, user, obj, scopes: RuleScopes) -> list[GrantPath]:
    """Every route by which ``user`` passes the rule's check on ``obj``.

    All of them, redundant ones included. A revoked role is no path; a role
    whose expiry passed is one until the sweep revokes it, as the check reads.
    """
    if not user.is_active:
        return []
    paths: list[GrantPath] = []
    if user.is_staff:
        paths.append(GrantPath(PathKind.STAFF, "Staff: passes every check."))
    if rule.passes_support and user.is_support and not user.is_staff:
        paths.append(
            GrantPath(PathKind.SUPPORT, "Support: passes this check without a role.")
        )
    index = GrantIndex(rule, obj, scopes)
    rows = index.rows().filter(user=user).order_by("created", "id")
    paths.extend(index.path(row) for row in rows)
    return paths


def holders(
    rule: ActionRule,
    obj: Model,
    scopes: RuleScopes,
    visible: Callable[[Model], bool],
    include_site: bool,
    limit: int,
) -> tuple[list[tuple[User, list[GrantPath]]], int]:
    """The active users with a grant passing the rule on scopes the caller
    sees, the first ``limit`` by username, and how many there are in all.
    A fixed number of queries, however many members."""
    index = GrantIndex(rule, obj, scopes, visible, include_site)
    rows = index.rows().filter(user__is_active=True)
    people = User.objects.filter(id__in=rows.values("user_id")).order_by("username")
    total = people.count()
    page = list(people[:limit])
    by_user: dict[int, list[GrantPath]] = {person.id: [] for person in page}
    for row in rows.filter(user_id__in=by_user).order_by("created", "id"):
        by_user[row.user.id].append(index.path(row))
    return [(person, by_user[person.id]) for person in page], total


# Blockers


@dataclass
class Found:
    code: Blocker
    message: str
    refs: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"code": self.code.value, "message": self.message, "objects": self.refs}


def _project_of(obj) -> structure_models.Project | None:
    if isinstance(obj, structure_models.Project):
        return obj
    if isinstance(obj, resources_models.Resource | orders_models.Order):
        return obj.project
    return None


def _customer_of(obj) -> structure_models.Customer | None:
    """The organization an object belongs to: the consumer's for projects and
    what is in them, the provider's for an offering."""
    if isinstance(obj, structure_models.Customer):
        return obj
    project = _project_of(obj)
    if project is not None:
        return project.customer
    return getattr(obj, "customer", None)


def _message(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    if detail is None:
        detail = getattr(exc, "messages", None) or str(exc)
    if isinstance(detail, dict):
        detail = [item for value in detail.values() for item in value]
    if isinstance(detail, list | tuple):
        return " ".join(str(item) for item in detail)
    return str(detail)


REFUSALS = (APIException, DjangoValidationError)

# The code each validator an endpoint runs is reported under.
VALIDATOR_CODES: dict[Callable, Blocker] = {
    structure_utils.project_is_empty: Blocker.PROJECT_NOT_EMPTY,
    structure_utils.check_project_end_date: Blocker.PROJECT_EXPIRED,
    resources_permissions.validate_resource_terminate_state: Blocker.RESOURCE_STATE,
    catalog_views.validate_offering_update: Blocker.OFFERING_ARCHIVED,
}


def _blocked_or_archived(customer) -> Found | None:
    try:
        structure_utils.check_customer_blocked_or_archived(customer)
    except REFUSALS:
        blocked = customer.blocked
        return Found(
            Blocker.ORGANIZATION_BLOCKED if blocked else Blocker.ORGANIZATION_ARCHIVED,
            f"Organization '{customer}' is {'blocked' if blocked else 'archived'}.",
            [_ref(customer)],
        )
    return None


def _validator_code(rule: ActionRule, validator) -> Blocker:
    if validator is structure_utils.check_customer_blocked_or_archived:
        return Blocker.ORGANIZATION_BLOCKED
    if isinstance(validator, StateValidator):
        if rule.target == TargetType.ORDER:
            return Blocker.ORDER_NOT_PENDING
        return Blocker.RESOURCE_STATE
    return VALIDATOR_CODES.get(validator, Blocker.ENDPOINT_RULE)


def endpoint_validators(rule: ActionRule) -> list:
    if rule.view is None:
        return []
    return list(getattr(rule.view, f"{rule.view_action}_validators", None) or [])


@dataclass
class BlockerReport:
    found: list[Found] = field(default_factory=list)
    # What could refuse the action but rests on roles the caller may not see.
    unknown: list[str] = field(default_factory=list)

    def add(self, item: Found | None) -> None:
        if item is not None and item.code not in {f.code for f in self.found}:
            self.found.append(item)


def _offering_order_refusals(user, offering, project) -> list[Found]:
    """What the order serializer refuses before it reads the order's content
    (plan, attributes, limits), for an order of ``offering`` into ``project``
    placed by ``user`` (serializers.validate_order)."""
    found = []
    refs = [_ref(offering), _ref(project.customer)]
    if offering.state not in (OfferingStates.ACTIVE, OfferingStates.PAUSED):
        found.append(
            Found(
                Blocker.OFFERING_NOT_AVAILABLE,
                f"Offering '{offering}' is {offering.get_state_display()}.",
                refs,
            )
        )
        return found
    order = orders_models.Order(
        offering=offering, project=project, type=OrderTypes.CREATE
    )
    request = AccessContext(user if user is not None else AnonymousUser()).as_request()
    check = (
        catalog_serializers.validate_public_offering
        if offering.shared
        else catalog_serializers.validate_private_offering
    )
    try:
        check(order, request)
    except REFUSALS as exc:
        found.append(Found(Blocker.OFFERING_NOT_AVAILABLE, _message(exc), refs))
    return found


def blockers(
    rule: ActionRule, user, target, checked_on, sight: Sight | None = None
) -> BlockerReport:
    """What refuses the action whatever roles the user holds: the endpoint's
    own validators and the serializer checks of team and order requests."""
    report = BlockerReport()
    if user is not None and not user.is_active:
        report.add(Found(Blocker.USER_INACTIVE, "The user is deactivated."))
    project = _project_of(checked_on)
    if project is not None and project.is_removed:
        report.add(
            Found(
                Blocker.PROJECT_TERMINATED,
                f"Project '{project}' is terminated.",
                [_ref(project)],
            )
        )
    customer = _customer_of(checked_on)
    if rule.mutating and customer is not None:
        report.add(_blocked_or_archived(customer))

    for validator in endpoint_validators(rule):
        if validator is structure_utils.check_customer_blocked_or_archived:
            continue
        try:
            validator(checked_on)
        except REFUSALS as exc:
            report.add(
                Found(_validator_code(rule, validator), _message(exc), [_ref(target)])
            )

    if rule.action == "order" and project is not None:
        try:
            structure_utils.check_project_end_date(project)
        except REFUSALS as exc:
            report.add(Found(Blocker.PROJECT_EXPIRED, _message(exc), [_ref(project)]))
    if rule.key == "offering.order" and project is not None:
        for item in _offering_order_refusals(user, target, project):
            report.add(item)
        if catalog_permissions.offering_is_restricted(target) and user is not None:
            _restriction(report, user, target, project, sight)
    if rule.key == "resource.terminate":
        if orders_utils.check_pending_order_exists(
            target
        ) and not orders_utils.get_pending_consumer_terminate_order(target):
            report.add(
                Found(
                    Blocker.PENDING_ORDER,
                    "Pending order for resource already exists.",
                    [_ref(target)],
                )
            )
    if rule.key == "offering.manage":
        if (
            not config.ALLOW_SERVICE_PROVIDER_OFFERING_MANAGEMENT
            and target.state != OfferingStates.DRAFT
            and not (user is not None and user.is_staff)
        ):
            report.add(
                Found(
                    Blocker.OFFERING_LOCKED,
                    "Service providers may change only draft offerings here; "
                    f"offering '{target}' is {target.get_state_display()}, so "
                    "only staff may change it.",
                    [_ref(target)],
                )
            )
    if rule.key == "offering.manage_team" and not target.shared:
        report.add(
            Found(
                Blocker.OFFERING_NOT_SHARED,
                f"Offering '{target}' is not shared, so its team cannot be "
                "managed here.",
                [_ref(target)],
            )
        )
    return report


def _restriction(report, user, offering, project, sight: Sight | None) -> None:
    """An offering restricted to some roles refuses a user holding none of
    them in the project or its organization. Whether they hold one is read
    only from roles the caller may see."""
    if user.is_staff or user.is_support:
        return
    if sight is not None and not (
        sight.sees_roles_on(project) and sight.sees_roles_on(project.customer)
    ):
        report.unknown.append("the roles the offering is restricted to")
        return
    if not catalog_permissions.user_holds_restricted_role(user, project, offering):
        roles = ", ".join(catalog_permissions.restricted_offering_roles(offering))
        report.add(
            Found(
                Blocker.OFFERING_RESTRICTED,
                f"Offering '{offering}' is restricted to these roles in the "
                f"project or its organization: {roles}.",
                [_ref(offering)],
            )
        )


def network_caveats(rule: ActionRule, target, checked_on) -> list[str]:
    """Network rules that can hide the target from the user wherever they
    connect from outside an allowed network. They are facts about the
    target, not about any user."""
    caveats = []
    customer = _customer_of(checked_on)
    if (
        customer is not None
        and structure_models.AccessSubnet.objects.filter(
            customer=customer, applies_to_portal=True
        ).exists()
    ):
        caveats.append(
            f"Organization '{customer}' limits the portal to some networks: "
            "this answer is by roles, and holds only from inside them "
            "(staff and support are exempt)."
        )
    resource = target if isinstance(target, resources_models.Resource) else None
    if isinstance(target, orders_models.Order):
        resource = target.resource
    if resource is not None and resource.offering.plugin_options.get(
        ResourceAccessSubnetConcealmentFilterBackend.FLAG
    ):
        caveats.append(
            f"Offering '{resource.offering}' hides its resources from callers "
            "outside its access subnets."
        )
    return caveats


def other_project_paths(rule: ActionRule, user, target, sight: Sight):
    """For a resource: the user's grants of the permission on the other
    projects of its organization, which the caller may see: the access they
    have, but in the wrong place."""
    if rule.target != TargetType.RESOURCE or rule.permission is None:
        return []
    project = target.project
    others = {
        p.pk: p
        for p in structure_models.Project.available_objects.filter(
            customer=project.customer
        ).exclude(pk=project.pk)
    }
    if not others:
        return []
    rows = (
        UserRole.objects.filter(
            user=user,
            is_active=True,
            content_type=ContentType.objects.get_for_model(structure_models.Project),
            object_id__in=list(others),
            role__permissions__permission=rule.permission,
        )
        .select_related("role")
        .distinct()
    )
    return [
        (row, others[row.object_id])
        for row in rows
        if sight.sees_roles_on(others[row.object_id])
    ]


# Nearest missing role and who grants it


def _available_on(role: Role, scope) -> bool:
    """Whether ``role`` may be granted on ``scope`` (RoleAvailability)."""
    rows = RoleAvailability.objects.filter(role=role)
    if not rows.exists():
        return True
    for ancestor in get_scope_ancestors(scope):
        ct = ContentType.objects.get_for_model(type(ancestor))
        if rows.filter(content_type=ct, object_id=ancestor.id).exists():
            return True
    return False


def nearest_missing_role(rule: ActionRule, obj) -> tuple[Role, Model] | None:
    """The least-privileged grantable role that would pass the check, on the
    source closest to the object."""
    ordered = sorted(
        source_scopes(rule, obj),
        key=lambda pair: 0 if pair[0] == "*" else pair[0].count(".") + 1,
    )
    for _, scope in ordered:
        if isinstance(scope, GlobalRoleScope):
            continue
        roles = Role.objects.filter(
            content_type=ContentType.objects.get_for_model(type(scope)),
            is_active=True,
        )
        if rule.permission is not None:
            roles = roles.filter(permissions__permission=rule.permission)
        roles = roles.annotate(n=Count("permissions", distinct=True)).order_by(
            "n", "name"
        )
        for role in roles:
            if _available_on(role, scope):
                return role, scope
    return None


def granters(scope: Model, sight: Sight, limit: int):
    """(grant, scope) for the people who may add members to ``scope``: the
    scope's team permission held on the scope, on the project of a resource
    or resource project, or on its organization, as UserRoleCreateSerializer
    checks it -- only on teams the caller may list."""
    permission = get_create_permission(type(scope))
    if permission is None:
        return []
    candidates = [scope]
    project = get_scope_project(scope)
    if project is not None:
        candidates.append(project)
    customer = _customer_of(scope)
    if customer is not None and customer != scope:
        candidates.append(customer)
    shown = {_key(item): item for item in candidates if sight.team(item)}
    if not shown:
        return []
    rows = (
        UserRole.objects.filter(
            scope_keys_q(list(shown)),
            is_active=True,
            user__is_active=True,
            role__permissions__permission=permission,
        )
        .select_related("user", "role")
        .distinct()
        .order_by("user__username", "id")[:limit]
    )
    return [(row, shown[_row_key(row)]) for row in rows]


# What the caller may see

TEAM_VIEWS: dict[type[Model], type] = {
    structure_models.Customer: structure_views.CustomerViewSet,
    structure_models.Project: structure_views.ProjectViewSet,
    catalog_models.Offering: provider_offerings.ProviderOfferingViewSet,
    catalog_models.ServiceProvider: service_providers.ServiceProviderViewSet,
    resources_models.Resource: resources_views.ConsumerResourceViewSet,
}


class Sight:
    """What the caller may see of other people's roles: a scope's team exactly
    when REST would list it to them -- ``list_users`` looks the scope up as
    the viewset shows it to the caller's request, network rules included, and
    then asks ``can_view_scope_team`` -- and site-wide roles and the staff and
    support flags only as staff. Asking about themselves, a user sees their
    own roles, and nothing more of anyone else's."""

    def __init__(self, access: AccessContext, caller: User, target_user=None):
        self.access = access
        self.caller = caller
        self.target_user = target_user
        self._cache: dict = {}

    @property
    def is_self(self) -> bool:
        return self.target_user is not None and self.target_user == self.caller

    @property
    def is_staff(self) -> bool:
        return self.caller.is_staff

    def _team_view(self, view_class, lookup: str):
        """The viewset as the ``list_users`` route sets it up for ``lookup``."""
        view = view_class(
            detail=True,
            action="list_users",
            action_map={"get": "list_users"},
            basename=None,
        )
        view.request = self.access.request
        view.args = ()
        view.kwargs = {view.lookup_url_kwarg or view.lookup_field: lookup}
        view.format_kwarg = None
        return view

    def _listed(self, view_class, scope) -> bool:
        """Whether ``list_users`` on ``scope`` finds it for the caller: the
        viewset set up as the route sets it up, then ``get_object()``, which
        is what the action calls -- including a viewset's own lookup, such as
        the project one that finds terminated projects."""
        view = self._team_view(view_class, scope.uuid.hex)
        try:
            found = view.get_object()
        except (Http404, NotFound, RestPermissionDenied, DjangoPermissionDenied):
            return False
        return found.pk == scope.pk

    def team(self, scope) -> bool:
        """Whether the caller may list the team of ``scope``."""
        if scope is None:
            return False
        if self.is_staff:
            return True
        if isinstance(scope, GlobalRoleScope):
            return False
        key = (type(scope), scope.pk)
        if key not in self._cache:
            view_class = TEAM_VIEWS.get(type(scope))
            visible = (
                view_class is not None
                and self._listed(view_class, scope)
                and view_class().can_view_scope_team(self.caller, scope)
            )
            self._cache[key] = bool(visible)
        return self._cache[key]

    def project_teams(self, customer, projects) -> Callable[[Model], bool]:
        """``team`` for many projects of one organization. A caller listing
        the organization's team through a role there that reads its projects
        and their teams lists every project's team; anyone else is asked
        project by project."""
        # Support lists every team (_user_can_view_scope_team), sees every
        # project and is exempt from the network rule, as staff is.
        if self.is_staff or self.caller.is_support:
            return lambda scope: True
        request = self.access.request
        if self.team(customer) and all(
            has_permission(request, permission, customer)
            # A role on the organization with its team permission lets its
            # holder list every project team there (_user_can_view_scope_team),
            # and LIST_PROJECTS finds each project.
            for permission in (
                PermissionEnum.LIST_PROJECTS,
                PermissionEnum.VIEW_CUSTOMER_TEAM,
            )
        ):
            ids = {project.pk for project in projects}
            return lambda scope: (
                (isinstance(scope, structure_models.Project) and scope.pk in ids)
                or self.team(scope)
            )
        # Anyone else: the projects the project viewset shows the caller's
        # request, found in one query -- for a live project get_object()
        # looks it up in exactly this queryset, and these are all live -- and
        # the per-project check only for those.
        view = self._team_view(structure_views.ProjectViewSet, "")
        found = set(
            view.filter_queryset(view.get_queryset())
            .filter(pk__in=[project.pk for project in projects])
            .values_list("pk", flat=True)
        )

        def check(scope) -> bool:
            if isinstance(scope, structure_models.Project):
                return scope.pk in found and self.team(scope)
            return self.team(scope)

        return check

    def sees_roles_on(self, scope) -> bool:
        """Whether the caller may see the queried user's roles on ``scope``."""
        return self.is_staff or self.is_self or self.team(scope)

    def path(self, path: GrantPath) -> bool:
        if path.kind == PathKind.ROLE:
            return self.sees_roles_on(path.scope)
        # Site-wide roles, the staff and support flags (REST shows is_support
        # to staff only, and lists staff users to staff and support only),
        # and visibility rules that are not roles.
        return self.is_staff or self.is_self

    def hidden_scopes(
        self,
        rule: ActionRule,
        scopes: RuleScopes,
        team: Callable[[Model], bool] | None = None,
    ) -> list[str]:
        """Where a grant could lie that the caller may not see. It depends on
        the object and the caller, never on the queried user's roles."""
        if self.is_staff or self.is_self:
            return []
        hidden = list(
            dict.fromkeys(
                f"the team of the {scope_label(scope)}"
                if source != "contained"
                else f"the teams of {scope_label(scope)}s in it"
                for source, scope in scopes.all()
                if not (team or self.team)(scope)
            )
        )
        if _site_applies(rule.permission) and global_scope.scope_may_exist():
            hidden.append(SITE_WIDE_ROLES)
        if rule.passes_support:
            hidden.append(PLATFORM_ROLES)
        return hidden
