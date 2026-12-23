"""What one user can reach and has done, as one caller may see it.

Everything the ``list_user_footprint`` tool reports is computed here, on the
server, so the model only explains it: the roles, the projects they reach, the
backend identities and the findings. Access questions are where a guessed
answer does the most damage.

Every section is cut to what the caller may see through REST:

- The user is found only among those ``/api/users/`` lists to the caller.
- Staff and global support (``has_support_access``) see every row. Anyone
  else sees a role only where the team list of its scope would show it
  (``_user_can_view_scope_team``): an organization they see and hold a
  team-view role in, a project of such an organization they see, or a scope
  they hold a role on themselves. A user with no such role reads as not found,
  so that the answer reveals nothing about roles elsewhere.
- A user looking themselves up sees their own roles, as ``/api/users/me``
  lists them.

Nothing here counts or summarises a row the caller can't see.
"""

import re
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import cast

from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ObjectDoesNotExist
from django.db.models import Count, Exists, OuterRef, Q
from django.utils import timezone

from waldur_core.core.models import PersonalAccessToken, SshPublicKey, User
from waldur_core.core.permissions import has_staff_access, has_support_access
from waldur_core.passkeys import policy as passkey_policy
from waldur_core.permissions.enums import (
    CREATE_PERMISSIONS,
    TYPE_KEY_BY_CT,
    PermissionEnum,
)
from waldur_core.permissions.models import RolePermission, UserRole
from waldur_core.structure.filters import UserFilterBackend, filter_visible_users
from waldur_core.structure.managers import (
    get_connected_customers_by_permission,
    get_connected_projects_by_permission,
)
from waldur_core.structure.models import Customer, Project
from waldur_core.structure.utils import get_identity_provider_label
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_orders,
    consumer_resources,
    iso_or_none,
    validate_uuid,
)
from waldur_mastermind.marketplace.accounts.models import OfferingUser
from waldur_mastermind.marketplace.accounts.views import (
    get_allowed_offering_users_for_user,
)
from waldur_mastermind.marketplace.catalog.models import Offering
from waldur_mastermind.marketplace.enums import (
    OfferingUserStates,
    OrderStates,
    OrderTypes,
    ResourceStates,
)
from waldur_mastermind.marketplace.orders.models import Order
from waldur_mastermind.marketplace.resources.models import Resource

# Caps per section. An audit reads more rows than a navigation table, but every
# list stays bounded and says when it was cut.
MAX_ROLES = 50
MAX_PROJECTS = 50
MAX_SENSITIVE_RESOURCES = 15
MAX_OFFERING_USERS = 50
MAX_SSH_KEYS = 25
MAX_TOKENS = 25
MAX_RECENT_ORDERS = 15
MAX_FINDINGS = 50
MAX_CHECKLIST_STEPS = 100

# Finding thresholds.
NO_LOGIN_DAYS = 90
STALE_SSH_KEY_DAYS = 365

# What makes a resource sensitive, from data every deployment has: the
# offering's type, its category's title (free text that staff choose, so it is
# matched by keyword) and the tags staff put on the offering.
SENSITIVE_OFFERING_TYPES = ("Azure.SQLServer",)
SENSITIVE_CATEGORY_KEYWORDS = ("database", "archive", "backup")
SENSITIVE_TAG_NAMES = ("personal data", "personal-data", "personal_data", "pii")
SENSITIVE_TAG_NAMES += ("gdpr", "sensitive")

# Words that mark an account as generic or shared rather than one person's.
# Matched against each word of the username and of the email's local part,
# split on dots, dashes, underscores, plus signs and digits.
GENERIC_ACCOUNT_WORDS = frozenset(
    {
        "admin",
        "administrator",
        "root",
        "test",
        "tester",
        "testing",
        "demo",
        "guest",
        "shared",
        "team",
        "group",
        "info",
        "support",
        "helpdesk",
        "service",
        "svc",
        "noreply",
        "nobody",
        "office",
        "contact",
        "ops",
        "sysadmin",
        "generic",
        "temp",
        "lab",
    }
)
_WORD_SEPARATORS = re.compile(r"[._\-+\d]+")

# Offering accounts still present on the backend.
PRESENT_OFFERING_USER_STATES = (
    OfferingUserStates.CREATION_REQUESTED,
    OfferingUserStates.CREATING,
    OfferingUserStates.PENDING_ACCOUNT_LINKING,
    OfferingUserStates.PENDING_ADDITIONAL_VALIDATION,
    OfferingUserStates.OK,
    OfferingUserStates.ERROR_CREATING,
    OfferingUserStates.ERROR_DELETING,
)

HIGH = "high"
MEDIUM = "medium"
LOW = "low"

FP001 = "FP001_role_no_expiry_sensitive_project"
FP002 = "FP002_no_recent_login_with_roles"
FP003 = "FP003_generic_account"
FP004 = "FP004_self_granted_role"
FP006 = "FP006_orphaned_offering_user"
FP007 = "FP007_stale_ssh_key"

RULES = {
    FP001: (HIGH, "Role without expiry on a project holding sensitive resources"),
    FP002: (MEDIUM, f"No sign-in for over {NO_LOGIN_DAYS} days while holding roles"),
    FP003: (MEDIUM, "Generic or shared-looking account"),
    FP004: (MEDIUM, "Role granted by the user to themselves"),
    FP006: (HIGH, "Offering account left on a backend without access to it"),
    FP007: (LOW, f"SSH key older than {STALE_SSH_KEY_DAYS} days"),
}

_ORDER_STATE_LABELS = dict(OrderStates.choices)
_ORDER_TYPE_LABELS = dict(OrderTypes.choices)
_RESOURCE_STATE_LABELS = dict(ResourceStates.choices)
_OFFERING_USER_STATE_LABELS = {
    state.value: str(state.label) for state in OfferingUserStates
}


def offering_user_state(state: int) -> str:
    return _OFFERING_USER_STATE_LABELS.get(state, "")


class AmbiguousUser(Exception):
    """More than one visible user answers to the reference."""


@dataclass
class Viewpoint:
    """What the caller may see of one target."""

    access: AccessContext
    # Staff or global support, with a token carrying their scope.
    sees_all: bool
    # Staff, with a token carrying the staff scope.
    is_staff: bool
    is_self: bool = False
    # Organizations whose teams the caller sees, and the projects of them the
    # caller sees; None when they see every one. For a user looking themselves
    # up, every organization and project they see.
    team_customer_ids: set[int] | None = None
    project_ids: set[int] | None = None
    # (content type id, object id) of the caller's own active roles.
    own_scopes: set[tuple[int, int]] = field(default_factory=set)
    # What the caller sees whoever the target is, from ``prepare``.
    visible_customer_ids: set[int] = field(default_factory=set)
    visible_project_ids: set[int] = field(default_factory=set)
    team_view_customer_ids: set[int] = field(default_factory=set)
    team_view_project_ids: set[int] = field(default_factory=set)

    @property
    def unrestricted(self) -> bool:
        return self.sees_all or self.is_self


def viewpoint_for(access: AccessContext) -> Viewpoint:
    request = access.request
    view = Viewpoint(
        access=access,
        sees_all=has_support_access(request),
        is_staff=has_staff_access(request),
    )
    _prepare(view)
    return view


def _prepare(view: Viewpoint) -> None:
    """Work out, once per call, what the caller sees of organizations and
    projects and which of them they see the team of."""
    if view.sees_all:
        return
    caller = view.access.user
    view.visible_customer_ids = set(
        view.access.scope(Customer.objects.all()).values_list("id", flat=True)
    )
    view.visible_project_ids = set(
        view.access.scope(Project.available_objects.all()).values_list("id", flat=True)
    )
    team_customers = set(
        get_connected_customers_by_permission(caller, PermissionEnum.VIEW_CUSTOMER_TEAM)
    ) | set(
        Project.objects.filter(
            id__in=get_connected_projects_by_permission(
                caller, PermissionEnum.VIEW_PROJECT_TEAM
            )
        ).values_list("customer_id", flat=True)
    )
    view.team_view_customer_ids = team_customers & view.visible_customer_ids
    view.team_view_project_ids = set(
        Project.available_objects.filter(
            id__in=view.visible_project_ids,
            customer_id__in=view.team_view_customer_ids,
        ).values_list("id", flat=True)
    )
    view.own_scopes = set(
        UserRole.objects.filter(user=caller, is_active=True).values_list(
            "content_type_id", "object_id"
        )
    )


def for_target(view: Viewpoint, target: User) -> Viewpoint:
    """The caller's view of ``target``."""
    # The tool answers signed-in callers only.
    is_self = cast(User, view.access.user).pk == target.pk
    if view.sees_all:
        return replace(view, is_self=is_self)
    if is_self:
        return replace(
            view,
            is_self=True,
            team_customer_ids=view.visible_customer_ids,
            project_ids=view.visible_project_ids,
        )
    return replace(
        view,
        is_self=False,
        team_customer_ids=view.team_view_customer_ids,
        project_ids=view.team_view_project_ids,
    )


# Finding the user


def visible_users(view: Viewpoint):
    """Users ``/api/users/`` lists to the caller.

    ``filter_visible_users`` reads the raw ``user.is_staff``, not the token's
    scopes, as REST does. A staff member's token without the staff scope
    therefore finds every user here, but every section is then cut as for
    anyone else, and a user with no visible role reads as not found.
    """
    caller = view.access.user
    users = User.all_objects.all()
    if view.sees_all:
        return users
    users = users.filter(is_active=True)
    return filter_visible_users(users, caller, UserFilterBackend.get_extra_q(caller))


# How many users one reference may match before it is refused as ambiguous.
MAX_CANDIDATES = 5


def find_candidates(view: Viewpoint, reference: str) -> list[User]:
    """The users ``reference`` names: a UUID, an email or a username. More
    than ``MAX_CANDIDATES`` raises AmbiguousUser."""
    users = visible_users(view)
    if validate_uuid(reference):
        matches = users.filter(uuid=reference.replace("-", "").lower())
    elif "@" in reference:
        matches = users.filter(email__iexact=reference)
    else:
        matches = users.filter(username=reference)
    found = list(matches.order_by("id")[: MAX_CANDIDATES + 1])
    if len(found) > MAX_CANDIDATES:
        raise AmbiguousUser
    return found


# Roles


@dataclass
class ScopeInfo:
    type: str
    uuid: str
    name: str
    customer_id: int | None
    project_id: int | None = None
    created_by_id: int | None = None
    # Whether REST lists the object to the caller; only read for the scope
    # types that aren't an organization, a project or a resource.
    listed: bool = False


@dataclass
class Grant:
    row: UserRole
    scope: ScopeInfo


@dataclass
class TargetRoles:
    """The target's active roles: those the caller sees, and every one, which
    only the server's own checks read."""

    grants: list[Grant]
    rows: list[UserRole]
    scopes: dict[tuple[int, int], ScopeInfo]
    # role id -> the permissions below that the role carries.
    permissions: dict[int, set[str]]


def _related_ids(model, ids, path_name) -> dict[int, int | None]:
    permissions = getattr(model, "Permissions", None)
    path = getattr(permissions, path_name, None)
    if path == "self":
        return {pk: pk for pk in ids}
    if not isinstance(path, str):
        return {}
    return dict(model._base_manager.filter(id__in=ids).values_list("id", f"{path}__id"))


def _listed_ids(view: Viewpoint, model, ids) -> set[int]:
    """The objects among ``ids`` that the REST queryset lists to the caller.

    A model that declares no customer or project path would come back whole
    from the role filter, so none of its objects counts as listed.
    """
    permissions = getattr(model, "Permissions", None)
    if not (
        getattr(permissions, "customer_path", None)
        or getattr(permissions, "project_path", None)
    ):
        return set()
    return set(
        view.access.scope(model.objects.filter(id__in=ids)).values_list("id", flat=True)
    )


def _listed_resource_ids(view: Viewpoint, type_key: str, model, ids) -> set[int]:
    """The resources, or resource projects, whose resource the consumer list
    shows the caller: not concealed by its offering's subnets nor hidden by
    the network rules."""
    resources = consumer_resources(view.access).values("id")
    objects = model.objects.filter(id__in=ids)
    if type_key == "resource":
        objects = objects.filter(pk__in=resources)
    else:
        objects = objects.filter(resource_id__in=resources)
    return set(objects.values_list("id", flat=True))


def _concrete_fields(model) -> set[str]:
    return {f.name for f in model._meta.concrete_fields}


def _scopes(view: Viewpoint, rows) -> dict[tuple[int, int], ScopeInfo]:
    """The scope of every role row, in a few queries per scope type."""
    ids_by_type: dict[int, set[int]] = {}
    for row in rows:
        ids_by_type.setdefault(row.content_type_id, set()).add(row.object_id)
    scopes = {}
    for ct_id, ids in ids_by_type.items():
        content_type = ContentType.objects.get_for_id(ct_id)
        model = content_type.model_class()
        if model is None:
            continue
        type_key = TYPE_KEY_BY_CT.get((content_type.app_label, content_type.model))
        type_key = type_key or content_type.model
        manager = getattr(model, "available_objects", model._base_manager)
        fields = _concrete_fields(model)
        objects = manager.filter(id__in=ids)
        if "name" not in fields and "customer" in fields:
            # Named after its organization, such as a call managing organization.
            objects = objects.select_related("customer")
        customers = _related_ids(model, ids, "customer_path")
        projects = _related_ids(model, ids, "project_path")
        listed = set()
        if not view.unrestricted:
            if type_key in _RESOURCE_SCOPES:
                listed = _listed_resource_ids(view, type_key, model, ids)
            elif type_key not in _STRUCTURE_SCOPES:
                listed = _listed_ids(view, model, ids)
        for obj in objects:
            uuid = getattr(obj, "uuid", None)
            scopes[(ct_id, obj.pk)] = ScopeInfo(
                type=type_key,
                uuid=uuid.hex if uuid else "",
                name=str(getattr(obj, "name", "") or obj),
                customer_id=customers.get(obj.pk),
                project_id=projects.get(obj.pk),
                created_by_id=getattr(obj, "created_by_id", None),
                listed=obj.pk in listed,
            )
    return scopes


# Scope types visibility is decided for by organization and project sets.
_RESOURCE_SCOPES = {"resource", "resource_project"}
_STRUCTURE_SCOPES = {"customer", "project", "global", *_RESOURCE_SCOPES}

# Permissions read from the target's roles: listing projects, which is what
# makes a role reach a project, and granting roles on a scope.
_READ_PERMISSIONS = {
    PermissionEnum.LIST_PROJECTS.value,
    *(permission.value for permission in CREATE_PERMISSIONS.values()),
}


def target_roles(view: Viewpoint, target: User) -> TargetRoles:
    """The target's active roles, oldest first, and those the caller sees."""
    rows = list(
        UserRole.objects.filter(user=target, is_active=True)
        .select_related("role", "created_by", "content_type")
        .order_by("created", "id")
    )
    scopes = _scopes(view, rows)
    grants = []
    for row in rows:
        scope = scopes.get((row.content_type_id, row.object_id))
        if scope is None:
            # A deleted scope: REST shows no such role either.
            continue
        if _can_see_grant(view, row, scope):
            grants.append(Grant(row=row, scope=scope))
    permissions: dict[int, set[str]] = {}
    for role_id, permission in RolePermission.objects.filter(
        role_id__in={row.role_id for row in rows},
        permission__in=_READ_PERMISSIONS,
    ).values_list("role_id", "permission"):
        permissions.setdefault(role_id, set()).add(permission)
    return TargetRoles(grants, rows, scopes, permissions)


def _can_see_grant(view: Viewpoint, row: UserRole, scope: ScopeInfo) -> bool:
    """As the team list of the role's scope would show it to the caller: the
    object is listed to them, and they see its team."""
    if view.unrestricted:
        return True
    # None only for a caller who sees everything; ``for_target`` sets both.
    team_customer_ids = cast(set[int], view.team_customer_ids)
    project_ids = cast(set[int], view.project_ids)
    if scope.type == "customer":
        return row.object_id in team_customer_ids
    if scope.type == "project":
        return row.object_id in project_ids
    if scope.type in _RESOURCE_SCOPES:
        return (
            scope.listed
            and scope.project_id is not None
            and scope.project_id in project_ids
        )
    if scope.type == "global":
        return False
    if (row.content_type_id, row.object_id) in view.own_scopes:
        return True
    return (
        scope.listed
        and scope.customer_id is not None
        and scope.customer_id in team_customer_ids
    )


def _user_ref(user: User | None) -> dict | None:
    if user is None:
        return None
    return {"uuid": user.uuid.hex, "full_name": user.full_name}


def _ref(uuid: str, name: str) -> dict:
    return {"uuid": uuid, "name": name}


@dataclass
class Reach:
    """A project the target reaches, and the roles that reach it."""

    project: Project
    direct: list[Grant] = field(default_factory=list)
    inherited: list[Grant] = field(default_factory=list)


def reached_projects(
    view: Viewpoint, roles: TargetRoles, include_inherited: bool
) -> dict[int, Reach]:
    """The projects the target reaches within the caller's view, by id.

    Roles reach projects as ``filter_queryset_for_user`` lists them to their
    holder: any role on a project reaches it, and an organization role reaches
    the organization's projects only when it carries the project list
    permission.
    """
    lists = PermissionEnum.LIST_PROJECTS.value
    project_grants = [g for g in roles.grants if g.scope.type == "project"]
    customer_grants = [
        g
        for g in roles.grants
        if g.scope.type == "customer"
        and lists in roles.permissions.get(g.row.role_id, ())
    ]
    ids = {g.row.object_id for g in project_grants}
    by_customer: dict[int | None, list[Grant]] = {}
    if include_inherited:
        for grant in customer_grants:
            by_customer.setdefault(grant.row.object_id, []).append(grant)
    projects = Project.available_objects.filter(
        Q(id__in=ids) | Q(customer_id__in=by_customer)
    ).select_related("customer")
    if view.project_ids is not None:
        projects = projects.filter(id__in=view.project_ids)
    reach = {
        p.id: Reach(project=p) for p in projects.order_by("customer__name", "name")
    }
    for grant in project_grants:
        if grant.row.object_id in reach:
            reach[grant.row.object_id].direct.append(grant)
    for item in reach.values():
        item.inherited = by_customer.get(item.project.customer_id, [])
    return reach


def role_entries(grants: list[Grant], reach: dict[int, Reach], include_inherited):
    """Direct roles, then the project access organization roles give."""
    customers = {
        c.id: c
        for c in Customer.objects.filter(
            id__in={g.scope.customer_id for g in grants if g.scope.customer_id}
        )
    }
    entries = []
    for grant in grants:
        customer = customers.get(grant.scope.customer_id)
        entries.append(
            {
                "uuid": grant.row.uuid.hex,
                "role": grant.row.role.name,
                "kind": "direct",
                "scope_type": grant.scope.type,
                "scope": _ref(grant.scope.uuid, grant.scope.name),
                "organization": (
                    _ref(customer.uuid.hex, customer.name) if customer else None
                ),
                "inherited_from": None,
                "granted_by": _user_ref(grant.row.created_by),
                "granted_at": iso_or_none(grant.row.created),
                "expires_at": iso_or_none(grant.row.expiration_time),
                "source": grant.row.source,
            }
        )
    if include_inherited:
        for item in reach.values():
            project = item.project
            for grant in item.inherited:
                entries.append(
                    {
                        "uuid": grant.row.uuid.hex,
                        "role": grant.row.role.name,
                        "kind": "inherited",
                        "scope_type": "project",
                        "scope": _ref(project.uuid.hex, project.name),
                        "organization": _ref(
                            project.customer.uuid.hex, project.customer.name
                        ),
                        "inherited_from": {
                            "scope_type": "customer",
                            "scope": _ref(grant.scope.uuid, grant.scope.name),
                            "role": grant.row.role.name,
                        },
                        "granted_by": _user_ref(grant.row.created_by),
                        "granted_at": iso_or_none(grant.row.created),
                        "expires_at": iso_or_none(grant.row.expiration_time),
                        "source": grant.row.source,
                    }
                )
    return entries


# Resources


def _sensitive_tag():
    names = "|".join(re.escape(name) for name in SENSITIVE_TAG_NAMES)
    return Exists(
        Offering.tags.through.objects.filter(
            offering_id=OuterRef("offering_id"), tag__name__iregex=rf"^({names})$"
        )
    )


_CATEGORY_PATTERN = "(" + "|".join(SENSITIVE_CATEGORY_KEYWORDS) + ")"
# On a queryset annotated with ``sensitive_tag``.
_SENSITIVE_Q = (
    Q(offering__type__in=SENSITIVE_OFFERING_TYPES)
    | Q(offering__category__title__iregex=_CATEGORY_PATTERN)
    | Q(sensitive_tag=True)
)


def sensitive_reasons(type_: str, category: str | None, tagged: bool) -> list[str]:
    reasons = []
    if type_ in SENSITIVE_OFFERING_TYPES:
        reasons.append(f"offering type {type_}")
    if category and re.search(_CATEGORY_PATTERN, category, re.IGNORECASE):
        reasons.append(f"category {category}")
    if tagged:
        reasons.append("offering tagged as personal or sensitive data")
    return reasons


def live_resources(view: Viewpoint, project_ids):
    resources = Resource.objects.filter(project_id__in=project_ids).exclude(
        state=ResourceStates.TERMINATED
    )
    if not view.sees_all:
        # Also what the offerings conceal and the network rules hide.
        resources = resources.filter(
            id__in=consumer_resources(view.access).values("id")
        )
    return resources


def resource_summary(view: Viewpoint, project_ids):
    """Resource counts by project and category, and the sensitive resources."""
    resources = live_resources(view, project_ids)
    counts: dict[int, dict[str, int]] = {}
    for row in resources.values("project_id", "offering__category__title").annotate(
        count=Count("id")
    ):
        category = row["offering__category__title"] or "Uncategorized"
        counts.setdefault(row["project_id"], {})[category] = row["count"]

    sensitive = (
        resources.annotate(sensitive_tag=_sensitive_tag())
        .filter(_SENSITIVE_Q)
        .select_related("offering__category", "project")
        .order_by("project_id", "name", "id")
    )
    flagged: dict[int, list[dict]] = {}
    for resource in sensitive:
        category = resource.offering.category.title if resource.offering else None
        flagged.setdefault(resource.project_id, []).append(
            {
                "uuid": resource.uuid.hex,
                "name": resource.name,
                "project": _ref(resource.project.uuid.hex, resource.project.name),
                "offering": _ref(resource.offering.uuid.hex, resource.offering.name),
                "state": _RESOURCE_STATE_LABELS.get(resource.state, ""),
                "reasons": sensitive_reasons(
                    resource.offering.type, category, resource.sensitive_tag
                ),
            }
        )
    return counts, flagged


# Identity and backend identities


def identity(view: Viewpoint, target: User) -> dict:
    """Mirrors what UserSerializer shows the caller."""
    flags_visible = view.sees_all
    if passkey_policy.is_enabled():
        # A reverse relation of the passkeys app, which User cannot declare.
        passkeys = target.passkey_credentials.filter(  # ty: ignore[missing-attribute]
            is_active=True
        ).count()
    else:
        passkeys = 0
    return {
        "uuid": target.uuid.hex,
        "username": target.username,
        "full_name": target.full_name,
        "email": target.email,
        "registration_method": target.registration_method or "",
        "identity_provider": get_identity_provider_label(target.registration_method)
        or "",
        "date_joined": iso_or_none(target.date_joined),
        "is_service_account": target.is_service_account,
        "is_active": target.is_active if flags_visible else None,
        "is_staff": target.is_staff if flags_visible else None,
        "is_support": target.is_support if flags_visible else None,
        "last_login": iso_or_none(target.last_login) if flags_visible else None,
        "passkey_count": passkeys,
        "mfa_status_known": False,
    }


def offering_users(view: Viewpoint, target: User):
    # get_allowed_offering_users_for_user reads the raw user.is_staff, not the
    # token's scopes, as OfferingUsersViewSet does: a staff member's token
    # without the staff scope sees every account here, exactly as on REST.
    accounts = OfferingUser.objects.filter(user=target)
    if not view.sees_all:
        allowed = get_allowed_offering_users_for_user(
            view.access.user, include_consent_filtering=True, action="list"
        )
        accounts = accounts.filter(id__in=allowed.values("id"))
    return list(accounts.select_related("offering").order_by("created", "id"))


def ssh_keys(view: Viewpoint, target: User):
    keys = SshPublicKey.objects.filter(user=target)
    if not view.unrestricted:
        keys = keys.filter(is_shared=True)
    return list(keys.order_by("created", "id"))


def personal_access_tokens(view: Viewpoint, target: User):
    """None when the caller may not see them: REST shows only one's own, and
    staff see everyone's in the admin."""
    if not (view.is_staff or view.is_self):
        return None
    return list(
        PersonalAccessToken.objects.filter(user=target).order_by("-created", "id")
    )


def api_token(view: Viewpoint, target: User) -> dict | None:
    """Whether a session API token exists, as has_active_session shows it."""
    if not view.unrestricted:
        return None
    try:
        token = target.auth_token
    except ObjectDoesNotExist:
        token = None
    if token is None:
        return {"exists": False, "created": None, "expires_at": None}
    expires = None
    if target.token_lifetime:
        expires = token.created + timedelta(seconds=target.token_lifetime)
    return {
        "exists": True,
        "created": iso_or_none(token.created),
        "expires_at": iso_or_none(expires),
    }


# Ownership and activity


def placed_orders(view: Viewpoint, target: User):
    orders = Order.objects.filter(created_by=target)
    if not view.sees_all:
        orders = orders.filter(project_id__in=view.project_ids).filter(
            id__in=accessible_orders(view.access).values("id")
        )
    return orders


def activity(view: Viewpoint, target: User) -> dict:
    orders = placed_orders(view, target)
    by_state = {
        _ORDER_STATE_LABELS.get(row["state"], str(row["state"])): row["count"]
        for row in orders.values("state").annotate(count=Count("id")).order_by()
    }
    total = sum(by_state.values())
    recent = [
        {
            "uuid": order.uuid.hex,
            "type": _ORDER_TYPE_LABELS.get(order.type, ""),
            "state": _ORDER_STATE_LABELS.get(order.state, ""),
            "offering": _ref(order.offering.uuid.hex, order.offering.name),
            "project": _ref(order.project.uuid.hex, order.project.name),
            "created": iso_or_none(order.created),
        }
        for order in orders.select_related("offering", "project").order_by(
            "-created", "-id"
        )[:MAX_RECENT_ORDERS]
    ]
    created = orders.filter(type=OrderTypes.CREATE, state=OrderStates.DONE)
    created_total = created.count()
    created_resources = [
        {
            "uuid": order.resource.uuid.hex,
            "name": order.resource.name,
            "state": _RESOURCE_STATE_LABELS.get(order.resource.state, ""),
            "project": _ref(order.project.uuid.hex, order.project.name),
            "created": iso_or_none(order.created),
        }
        for order in created.select_related("resource", "project").order_by(
            "-created", "-id"
        )[:MAX_RECENT_ORDERS]
    ]
    return {
        "orders_placed": {
            "total": total,
            "by_state": by_state,
            "recent": recent,
            "_truncated": total > len(recent),
            "_total_count": total,
        },
        "resources_created": {
            "total": created_total,
            "recent": created_resources,
            "_truncated": created_total > len(created_resources),
            "_total_count": created_total,
        },
    }


# Findings. Each rule is a function of data already scoped to the caller, so
# a finding never reflects a row the caller can't see.


def _finding(
    rule_id: str, detail: str, subject: dict | None = None, confidence: str = HIGH
) -> dict:
    """A finding. ``detail`` is built from fixed text, numbers and labels the
    server defines only: names people choose go in ``subject``, so that none
    of them reads as part of the server's verdict."""
    severity, title = RULES[rule_id]
    return {
        "rule_id": rule_id,
        "severity": severity,
        "confidence": confidence,
        "title": title,
        "detail": detail,
        "subject": subject,
    }


def reaches_all_projects(view: Viewpoint, roles: TargetRoles) -> bool:
    """Whether a site-wide role lets the user list every project. Only staff
    and support see site-wide roles, so only they are told."""
    return view.sees_all and bool(_global_list_grants(roles))


def _global_list_grants(roles: TargetRoles) -> list[Grant]:
    lists = PermissionEnum.LIST_PROJECTS.value
    return [
        g
        for g in roles.grants
        if g.scope.type == "global"
        and lists in roles.permissions.get(g.row.role_id, ())
    ]


def count_sensitive_resources() -> int:
    """Every live sensitive resource: what a site-wide reach covers."""
    return (
        Resource.objects.exclude(state=ResourceStates.TERMINATED)
        .annotate(sensitive_tag=_sensitive_tag())
        .filter(_SENSITIVE_Q)
        .count()
    )


def rule_role_no_expiry_sensitive_project(
    view, roles: TargetRoles, reach, flagged
) -> list[dict]:
    findings = []
    if reaches_all_projects(view, roles):
        open_ended = [
            g for g in _global_list_grants(roles) if g.row.expiration_time is None
        ]
        sensitive = count_sensitive_resources() if open_ended else 0
        if sensitive:
            findings.append(
                _finding(
                    FP001,
                    f"{len(open_ended)} site-wide role(s) without expiry reach "
                    f"every project, among them {sensitive} sensitive resource(s).",
                )
            )
    for project_id, item in reach.items():
        if not flagged.get(project_id):
            continue
        open_ended = [
            g for g in [*item.direct, *item.inherited] if g.row.expiration_time is None
        ]
        if not open_ended:
            continue
        project = item.project
        findings.append(
            _finding(
                FP001,
                f"{len(open_ended)} role(s) without expiry reach this project, "
                f"which holds {len(flagged[project_id])} sensitive resource(s).",
                {"type": "project", "uuid": project.uuid.hex, "name": project.name},
            )
        )
    return findings


def rule_no_recent_login_with_roles(view, target, grants, now) -> list[dict]:
    if not view.sees_all or not grants:
        return []
    last = target.last_login or target.date_joined
    if last is None or last > now - timedelta(days=NO_LOGIN_DAYS):
        return []
    days = (now - last).days
    what = "Last sign-in" if target.last_login else "Never signed in; joined"
    return [
        _finding(
            FP002,
            f"{what} {days} days ago, while holding {len(grants)} active role(s).",
        )
    ]


def generic_words(value: str) -> set[str]:
    return {w for w in _WORD_SEPARATORS.split(value.lower()) if w} & (
        GENERIC_ACCOUNT_WORDS
    )


def rule_generic_account(target) -> list[dict]:
    if target.is_service_account:
        # A declared machine account, such as a dedicated token user.
        return []
    words = generic_words(target.username or "")
    words |= generic_words((target.email or "").split("@")[0])
    if not words:
        return []
    return [
        _finding(
            FP003,
            "Username or email names a role rather than a person: "
            f"{', '.join(sorted(words))}.",
        )
    ]


def _held_authority(view, target, roles: TargetRoles, grant: Grant) -> bool:
    """Whether the user could grant this role through another of their roles:
    one on the same scope, or on its organization, carrying the permission to
    grant roles there.

    Only roles the caller sees count, unless they see everything: a hidden
    role must not change whether the finding fires."""
    if target.is_staff:
        return True
    rows = roles.rows if view.unrestricted else [g.row for g in roles.grants]
    # A grant's scope was found by its content type.
    model = cast(ContentType, grant.row.content_type).model_class()
    permission = CREATE_PERMISSIONS.get(model._meta.model_name) if model else None
    if permission is None:
        return False
    for row in rows:
        if row.pk == grant.row.pk:
            continue
        if permission.value not in roles.permissions.get(row.role_id, ()):
            continue
        same_scope = (row.content_type_id, row.object_id) == (
            grant.row.content_type_id,
            grant.row.object_id,
        )
        scope = roles.scopes.get((row.content_type_id, row.object_id))
        on_organization = (
            scope is not None
            and scope.type == "customer"
            and row.object_id == grant.scope.customer_id
        )
        if same_scope or on_organization:
            return True
    return False


def rule_self_granted_role(view, target, roles: TargetRoles) -> list[dict]:
    """A role the user granted themselves, unless it came with an object they
    created (a proposal's manager role, say) or they already held the right to
    grant it."""
    return [
        _finding(
            FP004,
            f"A role on this {g.scope.type} was granted by the user themselves.",
            {"type": g.scope.type, "uuid": g.scope.uuid, "name": g.scope.name},
        )
        for g in roles.grants
        if g.row.created_by_id == target.pk
        and g.scope.created_by_id != target.pk
        and not _held_authority(view, target, roles, g)
    ]


def rule_orphaned_offering_user(view, accounts, reach) -> list[dict]:
    live = [a for a in accounts if a.state in PRESENT_OFFERING_USER_STATES]
    if not live:
        return []
    reached = set(
        live_resources(view, list(reach))
        .filter(offering_id__in={a.offering_id for a in live})
        .values_list("offering_id", flat=True)
        .distinct()
    )
    # Judged on what the caller sees: an account may still be in use through
    # an organization outside their view.
    confidence = HIGH if view.sees_all else LOW
    return [
        _finding(
            FP006,
            "This offering account is "
            f"{_OFFERING_USER_STATE_LABELS.get(account.state, '')}, but the user "
            "reaches no live resource of its offering"
            + ("." if view.sees_all else " within your view."),
            {
                "type": "offering_user",
                "uuid": account.uuid.hex,
                "name": account.offering.name,
            },
            confidence,
        )
        for account in live
        if account.offering_id not in reached
    ]


def rule_stale_ssh_key(keys, now) -> list[dict]:
    cutoff = now - timedelta(days=STALE_SSH_KEY_DAYS)
    return [
        _finding(
            FP007,
            f"This key was added {(now - key.created).days} days ago.",
            {"type": "ssh_key", "uuid": key.uuid.hex, "name": key.name},
        )
        for key in keys
        if key.created and key.created < cutoff
    ]


# Offboarding


_SCOPE_ORDER = {"project": 0, "customer": 2}


def offboarding_checklist(view, target, grants, accounts, keys, tokens, api) -> list:
    """The removals offboarding would take, in order. A preview: nothing here
    runs, and executing it is left to the write tools that confirm first."""
    steps = []

    def add(action, object_type, uuid, name, note=""):
        steps.append(
            {
                "order": len(steps) + 1,
                "action": action,
                "object_type": object_type,
                "object": _ref(uuid, name),
                "note": note,
            }
        )

    now = timezone.now()
    for token in tokens or []:
        if token.is_active and token.expires_at > now:
            add(
                "revoke_personal_access_token",
                "personal_access_token",
                token.uuid.hex,
                token.name,
            )
    if api and api["exists"]:
        add("delete_api_token", "api_token", target.uuid.hex, target.username)
    for grant in sorted(grants, key=lambda g: _SCOPE_ORDER.get(g.scope.type, 1)):
        note = ""
        if grant.scope.type == "customer":
            note = "Also ends the access it gives to the organization's projects."
        add(
            "revoke_role",
            grant.scope.type,
            grant.scope.uuid,
            grant.scope.name,
            f"{grant.row.role.name}. {note}".strip(),
        )
    for account in accounts:
        if account.state in PRESENT_OFFERING_USER_STATES:
            add(
                "remove_offering_user",
                "offering_user",
                account.uuid.hex,
                account.offering.name,
            )
    if view.unrestricted:
        for key in keys:
            add("remove_ssh_key", "ssh_key", key.uuid.hex, key.name)
    if view.is_staff and target.is_active:
        add("deactivate_user", "user", target.uuid.hex, target.username)
    return steps
