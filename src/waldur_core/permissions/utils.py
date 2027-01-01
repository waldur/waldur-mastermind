import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, cast

from django.apps import apps
from django.contrib.contenttypes.models import ContentType
from django.db.models import CharField, Exists, Q, Subquery, Value
from django.db.models.functions import Coalesce, NullIf
from django.db.models.query import QuerySet
from django.utils import timezone
from modeltranslation.utils import (
    build_localized_fieldname,
    get_language,
    resolution_order,
)
from rest_framework import exceptions
from rest_framework.exceptions import ValidationError

from waldur_core.core import access
from waldur_core.core.auth_utils import is_pat_auth
from waldur_core.core.models import User, UserDetailsMatchMixin
from waldur_core.permissions.settings_groups import RoleSettings

from . import enums, global_scope, models, signals
from .atomic_scopes import role_change_transaction

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.contrib.auth.models import AnonymousUser
    from django.db.models import Model
    from django.http import HttpRequest


# Predicates that exempt a UserRole from the automatic expiration sweep
# (permissions.tasks.check_expired_permissions). Apps register a predicate in
# their AppConfig.ready() to protect scopes whose membership must not be
# auto-revoked when a grant's expiration_time passes.
_expiration_guards: list = []


def register_expiration_guard(predicate) -> None:
    """Register ``predicate(user_role) -> bool``; returning ``True`` exempts the
    role from automatic expiration revocation."""
    _expiration_guards.append(predicate)


def is_expiration_exempt(user_role) -> bool:
    """True if any registered guard opts this role out of auto-expiry."""
    return any(guard(user_role) for guard in _expiration_guards)


@dataclass(frozen=True)
class ActiveAccountGuard:
    """Extension point for apps whose active accounts keep a user active even
    when the user holds no ``UserRole`` (e.g. marketplace ``CourseAccount``).

    - ``has_active_account(user)``: per-user check returning ``True`` when the
      user has an active account that prevents auto-deactivation / triggers
      auto-reactivation.
    - ``deactivation_detail(user)``: optional diagnostic string returned when
      the user has only inactive/removed accounts; ``None`` otherwise.
    - ``active_account_exists()``: returns a Django ``Exists`` expression
      correlated against ``OuterRef("pk")`` on ``User``, used by the periodic
      ``sync_user_deactivation_status`` task to keep query count bounded.
    """

    has_active_account: Callable[[Any], bool]
    deactivation_detail: Callable[[Any], str | None]
    active_account_exists: Callable[[], Exists]


_active_account_guards: list[ActiveAccountGuard] = []


def register_active_account_guard(guard: ActiveAccountGuard) -> None:
    """Register an active-account guard from an app's ``AppConfig.ready()``."""
    if guard not in _active_account_guards:
        _active_account_guards.append(guard)


def get_active_account_guards() -> tuple[ActiveAccountGuard, ...]:
    return tuple(_active_account_guards)


def _pat_allowed_pairs(auth) -> frozenset:
    """Return the frozenset of ``(content_type_id, object_id)`` bindings.

    Cached on the PAT instance after the first call so subsequent
    permission checks on the same request reuse the set. Malformed
    entries are skipped — a bad row must not be able to break auth.
    """
    cached = getattr(auth, "_allowed_pairs_cache", None)
    if cached is not None:
        return cached
    pairs_set = set()
    for b in auth.allowed_scopes or []:
        try:
            pairs_set.add((b["content_type_id"], b["object_id"]))
        except (KeyError, TypeError):
            continue
    pairs = frozenset(pairs_set)
    try:
        auth._allowed_pairs_cache = pairs
    except AttributeError:
        # ``auth`` is not a PAT instance with writable attrs (e.g. a mock).
        pass
    return pairs


def _pat_provider_binding_matches(ancestors, allowed_pairs) -> bool:
    """True if a binding names the service provider of an offering in ``ancestors``.

    A PAT bound to a service provider must reach the offerings it sells and the
    resources sold through them, as ``enums.SCOPE_ANCESTORS`` declares, but
    ``get_scope_ancestors`` stops at the offering's customer. The provider is
    matched here only, not in ``get_scope_ancestors``, which also drives role
    availability and event delivery. Costs no query unless the PAT has a
    service provider binding.
    """
    provider_model = apps.get_model("marketplace", "ServiceProvider")
    provider_ct_id = ContentType.objects.get_for_model(provider_model).id
    bound_ids = {obj_id for ct_id, obj_id in allowed_pairs if ct_id == provider_ct_id}
    if not bound_ids:
        return False
    offering_model = apps.get_model("marketplace", "Offering")
    customer_ids = {
        ancestor.customer_id
        for ancestor in ancestors
        if isinstance(ancestor, offering_model) and ancestor.customer_id
    }
    return bool(customer_ids) and (
        provider_model.objects.filter(
            id__in=bound_ids, customer_id__in=customer_ids
        ).exists()
    )


def _pat_binding_names_any(objects, allowed_pairs) -> bool:
    """True if a binding names one of ``objects``, or the service provider of
    an offering among them."""
    for obj in objects:
        ct_id = ContentType.objects.get_for_model(type(obj)).id
        if (ct_id, obj.id) in allowed_pairs:
            return True
    return _pat_provider_binding_matches(objects, allowed_pairs)


def _pat_entity_check(auth, scope) -> bool:
    """Return True if the PAT's entity bindings allow acting on ``scope``.

    - Empty bindings → always allow.
    - Non-empty bindings + ``scope is None`` → deny (a scoped PAT cannot
      perform scope-less actions).
    - Otherwise → allow iff some ancestor of ``scope`` matches a binding,
      including the service provider of an offering in the chain.
      The walk is upward-only: a binding to a child never authorises
      actions on its parents.
    """
    allowed_pairs = _pat_allowed_pairs(auth)
    if not allowed_pairs:
        return True
    if scope is None:
        return False
    return _pat_binding_names_any(get_scope_ancestors(scope), allowed_pairs)


def _pat_binding_on_paths(request, permission, paths) -> bool:
    """True if a bound PAT carrying ``permission`` may use a role on any source.

    ``paths`` holds, for each source, the objects visited from the target to
    that source. A binding has to name one of them exactly. Walking up from
    them as ``_pat_entity_check`` does would reach the project of a private
    offering, and with it let a consumer binding use provider-only sources.
    """
    if isinstance(request, User):
        return False
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth) or permission.value not in auth.scopes:
        return False
    allowed_pairs = _pat_allowed_pairs(auth)
    if not allowed_pairs:
        return False
    objects = [obj for path in paths for obj in path if obj is not None]
    return _pat_binding_names_any(objects, allowed_pairs)


def _pat_scope_check(
    request, permission: enums.PermissionEnum, scope=None
) -> bool | None:
    """Check the PAT permission allowlist and entity binding for one permission.

    Returns False to short-circuit a deny, None to continue the normal flow
    (either non-PAT request, or PAT passed both checks).
    """
    if isinstance(request, User):
        return None
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return None
    if permission.value not in auth.scopes:
        return False
    if not _pat_entity_check(auth, scope):
        return False
    return None


def check_pat_staff_scope(request) -> bool:
    """Return True if the request is allowed staff-level access.

    Non-PAT requests always pass.  PAT requests require the
    STAFF_ACCESS scope.
    """
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return True
    return enums.PermissionEnum.STAFF_ACCESS.value in auth.scopes


def check_pat_support_scope(request) -> bool:
    """Return True if the request is allowed support-level access.

    Non-PAT requests always pass.  PAT requests require either
    STAFF_ACCESS or SUPPORT_ACCESS scope.
    """
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return True
    return (
        enums.PermissionEnum.STAFF_ACCESS.value in auth.scopes
        or enums.PermissionEnum.SUPPORT_ACCESS.value in auth.scopes
    )


def check_pat_permission_on_objects(
    request, permission: enums.PermissionEnum, objects
) -> bool:
    """Return True if the request's token allows ``permission`` on ``objects``.

    Non-PAT requests always pass. A PAT must carry ``permission``; a bound PAT
    must also name one of ``objects`` itself. Unlike ``check_pat_permission``
    this does not walk up from them, so a binding on, say, an offering or its
    service provider does not reach consumer-side objects. Looks up no role.
    """
    if isinstance(request, User):
        return True
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return True
    if permission.value not in auth.scopes:
        return False
    allowed_pairs = _pat_allowed_pairs(auth)
    if not allowed_pairs:
        return True
    return _pat_binding_names_any([obj for obj in objects if obj], allowed_pairs)


def check_pat_permission(request, permission: enums.PermissionEnum, scope=None) -> bool:
    """Return True if the request's token allows ``permission`` on ``scope``.

    Non-PAT requests always pass. This applies the token's limits only and
    looks up no role, so it is for a check that settles the role itself.
    """
    return _pat_scope_check(request, permission, scope) is not False


def check_pat_binding(request, scope) -> bool:
    """Return True if the request's token is bound to ``scope`` or an ancestor.

    Non-PAT requests and unbound tokens always pass. This is for a check that
    settles a role and names no permission: only the token's bindings apply
    to it, as there is no permission to hold its permission list against.
    """
    if isinstance(request, User):
        return True
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return True
    return _pat_entity_check(auth, scope)


def check_pat_binding_on_path(request, path) -> bool:
    """Return True if the request's token is bound to an object on ``path``, or
    to a scope its last object lies under.

    ``path`` holds the objects a role check visits from its target to the
    scope it tests the role on, target first. Walking up from the target as
    ``check_pat_binding`` does would follow links off that path, such as a
    provider's project group to the consumer project it is for, and let a
    binding there act with a role held on the provider. Non-PAT requests and
    unbound tokens always pass.
    """
    if isinstance(request, User):
        return True
    auth = getattr(request, "auth", None)
    if not is_pat_auth(auth):
        return True
    allowed_pairs = _pat_allowed_pairs(auth)
    if not allowed_pairs:
        return True
    path = [obj for obj in path if obj is not None]
    if not path:
        return False
    objects = [*path[:-1], *get_scope_ancestors(path[-1])]
    return _pat_binding_names_any(objects, allowed_pairs)


def get_global_role_scope():
    """The single site-wide scope global roles are granted on.

    Created on first use. Staff grant through ``/api/global-user-roles/``.
    A permission held here satisfies :func:`has_permission` for every object. When that
    permission is a model's ``list_permission``, the list returns every row.
    ``User.is_support`` remains the blanket read.
    """
    scope, _ = models.GlobalRoleScope.objects.get_or_create(singleton=True)
    return scope


def grant_global_role(user, role, created_by=None, expiration_time=None):
    """Grant ``role``, a role on the site scope, to ``user``."""
    return add_user(
        get_global_role_scope(),
        user,
        role,
        created_by=created_by,
        expiration_time=expiration_time,
    )


def holds_global_permission(user, permission) -> bool:
    """Whether ``user`` holds ``permission`` on the site-wide scope.

    List filters call this. :func:`has_permission` answers the same question
    for one object, including a grant on the object itself. Free when the
    deployment has no site scope, and one query per request when it does; see
    :mod:`waldur_core.permissions.global_scope`.
    """
    return permission in global_scope.global_permissions(user)


def global_grant_sees_all(user, list_permission) -> bool:
    """Whether a site-wide grant of ``list_permission`` returns every row.

    ``list_permission`` is the permission the list already checks, such as
    ``PROJECT.LIST`` or ``ORDER.LIST``. An update, approve, or other action
    permission does not open the list: the action runs only on a row the
    list has already returned. ``is_support`` is a separate bypass and is
    not implied here.
    """
    if not list_permission:
        return False
    return holds_global_permission(user, list_permission)


def has_permission(
    request: "HttpRequest | User",
    permission: enums.PermissionEnum,
    scope: "Model | None",
    role_index: "dict | None" = None,
) -> bool:
    """Whether the user may exercise ``permission`` on ``scope``.

    A permission held on the site-wide scope (see :func:`get_global_role_scope`)
    applies to every object. Staff still short-circuits before that lookup.
    ``is_support`` does not.

    ``role_index`` is an optional lookup table from :func:`build_role_index`,
    for callers checking many scopes in a row. It replaces **only** the final
    role query — the PAT ceiling, the inactive-user guard and the staff bypass
    all still run, so a batched caller cannot accidentally widen the answer.
    A key the index does not cover falls through to the query, which makes an
    incomplete index a slow answer rather than a wrong one. The index includes
    site-wide grants, so a ``False`` entry means the user holds the permission
    neither on the scope nor on the site scope.
    """
    if isinstance(request, User):
        user = request
    else:
        user = cast("User | AnonymousUser", request.user)

        # PAT ceiling — checked before is_staff bypass so a scoped PAT
        # narrows even staff users.
        pat_result = _pat_scope_check(request, permission, scope)
        if pat_result is False:
            return False

    # Inactive users should not have any permissions
    if not user.is_active:
        return False

    if user.is_staff:
        return True

    # Handle None scope
    if scope is None:
        return False

    if role_index is not None:
        ct_id = ContentType.objects.get_for_model(type(scope)).id
        cached = role_index.get((permission, ct_id, scope.pk))
        if cached is not None:
            return cached

    if holds_global_permission(user, permission):
        return True

    # Single query with join instead of two separate queries
    return models.UserRole.objects.filter(
        user=user,
        is_active=True,
        scope=scope,
        role__permissions__permission=permission,
    ).exists()


def has_unexpired_permission(request, permission, scope) -> bool:
    """:func:`has_permission`, not counting a grant on ``scope`` past its
    expiration time that the expiry task has not deactivated yet.

    For authority reached through a parent of the scope a team change is
    made in, where nothing else looks at the parent grant's expiry.
    """
    if not has_permission(request, permission, scope):
        return False
    user = request if isinstance(request, User) else request.user
    if user.is_staff or holds_global_permission(user, permission):
        return True
    return (
        models.UserRole.objects.filter(
            user=user,
            is_active=True,
            content_type=ContentType.objects.get_for_model(type(scope)),
            object_id=scope.pk,
            role__permissions__permission=permission,
        )
        .filter(Q(expiration_time=None) | Q(expiration_time__gte=timezone.now()))
        .exists()
    )


def has_scope_team_permission(request, permission, scope, parents=()) -> bool:
    """Whether the user holds the team ``permission`` on ``scope`` itself or on
    one of the ``parents`` a view treats as managing it (see
    ``UserRoleMixin.get_role_management_parents``), whose grants count only
    while unexpired. The scope's organization is not looked at: callers check
    it first, as it decides more than this answer."""
    return has_permission(request, permission, scope) or any(
        has_unexpired_permission(request, permission, parent) for parent in parents
    )


def has_any_permission(
    request: "HttpRequest | User",
    permissions: list[enums.PermissionEnum],
    scope: "Model | None",
) -> bool:
    """Check if user has any of the given permissions in scope."""
    if isinstance(request, User):
        user = request
    else:
        user = cast("User | AnonymousUser", request.user)

        # PAT ceiling — narrow the permission set to what the PAT carries
        # and reject if the scope falls outside the PAT's entity bindings.
        auth = getattr(request, "auth", None)
        if is_pat_auth(auth):
            permissions = [p for p in permissions if p.value in auth.scopes]
            if not permissions:
                return False
            if not _pat_entity_check(auth, scope):
                return False

    if not user.is_active:
        return False

    if user.is_staff:
        return True

    if scope is None:
        return False

    held_globally = global_scope.global_permissions(user)
    if any(permission in held_globally for permission in permissions):
        return True

    return models.UserRole.objects.filter(
        user=user,
        is_active=True,
        scope=scope,
        role__permissions__permission__in=permissions,
    ).exists()


def has_all_permissions(
    request: "HttpRequest | User",
    permissions: list[enums.PermissionEnum],
    scope: "Model | None",
) -> bool:
    """Check if user has all of the given permissions in scope."""
    return all(has_permission(request, p, scope) for p in permissions)


def _walk_source_path(scope, path: str) -> list:
    """The objects visited from ``scope`` along ``path``, the source last.

    ``"*"`` stands for scope itself. Raises AttributeError for a path that does
    not exist on scope.
    """
    visited = [scope]
    if path != "*":
        for part in path.split("."):
            visited.append(getattr(visited[-1], part))
    return visited


def has_permission_on_any_source(
    request: "HttpRequest | User",
    permission: enums.PermissionEnum,
    scope: "Model | None",
    sources: list[str] | None = None,
    role_index: "dict | None" = None,
    binding_on_path: bool = False,
) -> bool:
    """Whether the user holds permission on scope or on any of its named sources.

    `sources` are attribute paths relative to scope, with `"*"` standing for
    scope itself — e.g. `["*", "customer"]` accepts the permission held either
    on the object or on its organization. An empty list means scope only.

    This is the traversal `permission_factory` enforces, exposed as a predicate
    so that a read gate and the write gate it has to agree with can be built
    from the same rule instead of restating it.

    A personal access token's binding is checked on each source together with
    the role, so by default a token bound to an offering cannot use a role held
    on the offering's organization.

    ``binding_on_path=True`` adds a second step for such a token: a binding
    counts if it names scope or an object on the way to a source, and the role
    may then be on any source. A binding limits where a token acts and a role
    what it may do. Opt in only for an action that changes scope and what
    belongs to it alone; one creating a sibling of scope or writing a record
    other objects share keeps the default. A read gate or a flag that mirrors a
    write gate passes the same value, so the two cannot disagree.

    ``role_index`` is passed through to every ``has_permission`` call; see there.
    """
    if not scope:
        return False

    if not sources:
        return has_permission(request, permission, scope, role_index)

    paths = []
    attribute_errors = 0
    for path in sources:
        try:
            visited = _walk_source_path(scope, path)
            paths.append(visited)
            if has_permission(request, permission, visited[-1], role_index):
                return True
        except AttributeError:
            # Continue to next path if attribute doesn't exist
            attribute_errors += 1
            continue

    # If all paths failed due to AttributeError, raise AttributeError
    if attribute_errors == len(sources):
        raise AttributeError(
            f"None of the attribute paths {sources} exist on the scope object"
        )

    if not binding_on_path or not _pat_binding_on_paths(request, permission, paths):
        return False

    # The user, deliberately: _pat_binding_on_paths has just applied the
    # token's scope and binding, and the token's binding must not be checked
    # again on the source itself.
    return any(
        has_permission(
            cast("User", cast("HttpRequest", request).user),
            permission,
            path[-1],
            role_index,
        )
        for path in paths
    )


def permission_factory(permission, sources=None, binding_on_path=False):
    if not isinstance(permission, enums.PermissionEnum):
        raise ValueError(f"permission must be PermissionEnum, got {type(permission)}")
    if sources is not None and not isinstance(sources, list):
        raise ValueError(f"sources must be a list or None, got {type(sources)}")

    def permission_function(request, view, scope=None, role_index=None):
        if not scope:
            return

        if has_permission_on_any_source(
            request, permission, scope, sources, role_index, binding_on_path
        ):
            return

        raise exceptions.PermissionDenied()

    # Attach metadata to the function object
    # This makes the raw data available for inspection.
    setattr(permission_function, "permission", permission)
    setattr(permission_function, "sources", sources)
    # Without an object it returns at once, letting everyone through.
    setattr(permission_function, "needs_object", True)

    return permission_function


def get_users(scope, role_name=None):
    users = models.UserRole.objects.filter(is_active=True, scope=scope)
    if role_name:
        users = users.filter(
            Q(role__name=role_name) | Q(role__template__name=role_name)
        )
    user_ids = users.values_list("user_id", flat=True)
    return User.objects.filter(id__in=user_ids)


def get_users_with_permission(scope, permission):
    """Users who hold ``permission`` on ``scope``, or on the site-wide scope.

    A global grant applies to every object, so those users are approvers,
    reviewers and notification recipients for this scope too.
    """
    if (
        permission in enums.GLOBAL_DENIED_PERMISSIONS
        or not global_scope.scope_may_exist()
    ):
        # The manager resolves the generic ``scope`` lookup; a filtered
        # queryset does not, so it has to come in this first call.
        roles = models.UserRole.objects.filter(
            is_active=True, scope=scope, role__permissions__permission=permission
        )
    else:
        roles = models.UserRole.objects.filter(
            Q(
                content_type_id=ContentType.objects.get_for_model(scope).id,
                object_id=scope.pk,
            )
            | Q(content_type_id=global_scope.global_content_type_id()),
            is_active=True,
            role__permissions__permission=permission,
        )
    return User.objects.filter(id__in=roles.values_list("user_id", flat=True))


def get_scope_ids(
    user, content_type, role=None, permission=None
) -> "QuerySet[Model, int]":
    """Ids — not objects — of the scopes the user holds a role on.

    Callers routinely feed this to ``filter(scope__in=...)``, which works with
    ids. A membership test does not: ``obj in <queryset of ints>`` is neither a
    type error nor a runtime error, it is silently False.

    When ``permission`` is given and the user holds it on the site-wide scope,
    every object of ``content_type`` is included. ``get_connected_projects_by_permission``
    and the other callers then see the whole set. A lookup with no permission
    stays a membership lookup and does not expand.
    """
    if (
        permission is not None
        and role is None
        and holds_global_permission(user, permission)
    ):
        model = content_type.model_class()
        if model is not None:
            return model._base_manager.order_by().values_list("pk", flat=True)

    qs = models.UserRole.objects.filter(
        is_active=True, user=user, content_type=content_type
    )
    if role:
        if not isinstance(role, list | tuple):
            role = [role]
        # Convert Role objects to their names, but leave strings unchanged
        role_names = []
        for r in role:
            # Check if this is a Role model instance using isinstance
            if isinstance(r, models.Role):
                role_names.append(r.name)
            else:
                # This is a string (like RoleEnum) - use directly
                role_names.append(r)
        qs = qs.filter(
            Q(role__name__in=role_names) | Q(role__template__name__in=role_names)
        )
    if permission:
        qs = qs.filter(role__permissions__permission=permission)
    return qs.order_by().values_list("object_id", flat=True).distinct()


def get_user_ids(content_type, scope_ids, role=None):
    if not isinstance(scope_ids, list | tuple | QuerySet):
        scope_ids = [scope_ids]
    qs = models.UserRole.objects.filter(
        is_active=True, object_id__in=scope_ids, content_type=content_type
    )
    if role:
        if isinstance(role, models.Role):
            qs = qs.filter(Q(role=role) | Q(role__template=role))
        else:
            if not isinstance(role, list | tuple):
                role = [role]
            qs = qs.filter(Q(role__name__in=role) | Q(role__template__name__in=role))
    return qs.values_list("user_id", flat=True)


def count_users(scope):
    return (
        models.UserRole.objects.filter(is_active=True, scope=scope)
        .values_list("user_id")
        .distinct()
        .count()
    )


def has_user(scope, user, role=None, expiration_time=False, *, match_clones=True):
    """
    Checks whether user has role in entity.
    `expiration_time` can have the following values:
        - False (default) - check whether user has role in entity regardless of expiration.
        - None - check whether user has permanent role in entity.
        - Datetime object - check whether user will have role in entity at specific timestamp.
    By default a role cloned from `role` (an organization-scoped clone, linked via
    `Role.template`) also satisfies the check; the reverse never does. Pass
    `match_clones=False` where role identity itself is checked, e.g. duplicate-grant
    guards — otherwise a template holder could never be granted the clone.
    """
    qs = models.UserRole.objects.filter(is_active=True, user=user, scope=scope)
    if role:
        if match_clones:
            qs = qs.filter(Q(role=role) | Q(role__template=role))
        else:
            qs = qs.filter(role=role)
    if expiration_time is None:
        qs = qs.filter(expiration_time=None)
    elif expiration_time is not False:
        # expiration_time is a datetime - check if role will be active at that time
        qs = qs.filter(
            Q(expiration_time=None) | Q(expiration_time__gte=expiration_time)
        )
    # When expiration_time is False, don't filter by expiration at all
    return qs.exists()


def get_permissions(scope, user=None):
    qs = models.UserRole.objects.filter(
        scope=scope, is_active=True, user__is_active=True
    ).select_related("role", "user", "created_by")
    if user:
        qs = qs.filter(user=user)
    return qs


def exclude_removed_project_roles(queryset):
    """Drop roles whose scope is a soft-deleted (terminated) project.

    A ``UserRole`` keeps ``is_active=True`` even after its scope project is
    terminated when the role belonged to an already-inactive user at
    termination time (project termination only revokes the roles of active
    users) or when the row predates the termination handler. Such roles grant
    no real access, so the auto-deactivation policy must not count them — the
    same way course accounts are guarded by ``project__is_removed=False``.

    The scope is a generic relation, so the Project model is resolved via its
    ContentType to avoid importing ``structure`` into this core app.
    """
    project_ct = ContentType.objects.filter(
        app_label="structure", model="project"
    ).first()
    if project_ct is None:
        return queryset
    removed_project_ids = cast("type[Model]", project_ct.model_class()).objects.filter(
        is_removed=True
    )
    return queryset.exclude(
        content_type=project_ct, object_id__in=removed_project_ids.values("pk")
    )


def get_active_roles(user):
    """Active roles that grant real access to a user.

    Excludes roles attached to terminated projects (see
    ``exclude_removed_project_roles``). Used by the auto-deactivation policy.
    """
    return exclude_removed_project_roles(
        models.UserRole.objects.filter(user=user, is_active=True)
    )


def get_scope_ancestors(scope):
    """Walk parent links from scope upward for RoleAvailability checks.

    Resource → Offering / Project → Customer.
    ResourceProject → Resource → … (chain above).
    """
    if isinstance(scope, User):
        # A user has no scope ancestors: identity is the whole chain. The
        # hasattr probing below must never wander into reverse accessors of
        # the user model.
        return [scope]
    ancestors = [scope]
    if hasattr(scope, "resource"):  # ResourceProject -> Resource
        ancestors.append(scope.resource)
        if hasattr(scope.resource, "offering"):
            ancestors.append(scope.resource.offering)
        if hasattr(scope.resource, "project"):
            ancestors.append(scope.resource.project)
            if hasattr(scope.resource.project, "customer"):
                ancestors.append(scope.resource.project.customer)
    if hasattr(scope, "offering"):  # Resource -> Offering
        ancestors.append(scope.offering)
    if hasattr(scope, "project"):  # Resource -> Project
        ancestors.append(scope.project)
        if hasattr(scope.project, "customer"):
            ancestors.append(scope.project.customer)
    if hasattr(scope, "customer"):  # Project -> Customer
        ancestors.append(scope.customer)
    # Nullable parent FKs (e.g. an offering with no customer) append None;
    # drop them so callers can safely resolve each ancestor's content type.
    return [ancestor for ancestor in ancestors if ancestor is not None]


def count_active_project_managers(project):
    now = timezone.now()
    return (
        models.UserRole.objects.filter(
            scope=project,
            is_active=True,
            user__is_active=True,
        )
        .filter(
            Q(role__name=enums.RoleEnum.PROJECT_MANAGER)
            | Q(role__template__name=enums.RoleEnum.PROJECT_MANAGER)
        )
        .filter(Q(expiration_time=None) | Q(expiration_time__gte=now))
        .count()
    )


def validate_only_one_project_manager(scope, role):
    if not RoleSettings.load().only_one_project_manager:
        return

    if scope._meta.model_name != "project":
        return

    is_manager_role = role.name == enums.RoleEnum.PROJECT_MANAGER or (
        role.template_id is not None
        and role.template.name == enums.RoleEnum.PROJECT_MANAGER
    )
    if not is_manager_role:
        return

    if count_active_project_managers(scope) >= 1:
        raise ValidationError("Project already has an active project manager.")


def validate_single_role_per_scope(scope, user):
    """Reject a second role in one scope when INVITATION_DISABLE_MULTIPLE_ROLES is on.

    Unlike the duplicate-grant guard in ``validate_role_grant``, this counts any
    active role the user holds in ``scope``, not only the one being granted.
    """
    if not RoleSettings.load().invitation_disable_multiple_roles:
        return

    if has_user(scope, user):
        raise ValidationError("User already has role within this scope.")


def check_grant_policy(scope, role):
    """Enforce the org-scoping policy for granting ``role`` on ``scope``.

    Two rules, both resolved by walking ``get_scope_ancestors(scope)`` so a
    record bound to a Customer also governs its Projects:

    - **RoleAvailability** (allow-list): if the role has any availability
      records, the scope or an ancestor must match one, else the role is not
      usable here.
    - **CustomerRoleConcealment** (deny-list): if an ancestor conceals the role,
      the grant is refused.

    Raises ``ValidationError`` on violation. Shared by ``validate_role_grant``
    (rich, early errors on the DRF/invitation paths) and ``add_user`` (the
    backstop that also covers direct callers).
    """
    ancestors = get_scope_ancestors(scope)

    if role.availability.exists():
        has_valid = any(
            models.RoleAvailability.objects.filter(
                role=role,
                content_type=ContentType.objects.get_for_model(ancestor),
                object_id=ancestor.id,
            ).exists()
            for ancestor in ancestors
        )
        if not has_valid:
            raise ValidationError("Role is not available for this scope.")

    is_concealed = any(
        models.CustomerRoleConcealment.objects.filter(
            role=role,
            content_type=ContentType.objects.get_for_model(ancestor),
            object_id=ancestor.id,
        ).exists()
        for ancestor in ancestors
    )
    if is_concealed:
        raise ValidationError("Role is concealed for this organization.")


def validate_scope_available(scope):
    """Reject a grant on a scope that does not accept role assignments.

    Currently only marketplace offerings: a private (non-shared) offering is
    owned by a single organization and its roles are not handed out, which
    ``UserRoleCreateSerializer.validate`` already enforces on the direct
    add_user path. Checked here as well so the invitation path
    (``Invitation.accept``) and ``PermissionRequest.approve`` cannot be used to
    reach the same grant through the back door.

    Guarded on the attribute rather than the model because this helper is
    generic across every scope type in TYPE_MAP; only Offering defines
    ``shared``.
    """
    if getattr(scope, "shared", None) is False:
        raise ValidationError("Offering is not available.")


def validate_role_grant(scope, user, role):
    """Validate a role can be granted to a user on scope.

    Mirrors the role/scope checks in UserRoleCreateSerializer.validate so
    non-DRF callers (Invitation.accept, PermissionRequest.approve) enforce the
    same invariants. Permission/auth checks stay with the caller — this helper
    only validates the (scope, user, role) triple.

    The duplicate check ignores expiration: any active grant of the role counts,
    however soon it expires. A second active row for the same (user, role, scope)
    would break update_user and delete_user, which expect exactly one; changing
    how long a role lasts goes through update_user instead.
    """
    if has_user(scope, user, role, match_clones=False):
        raise ValidationError("User has already the same role in this scope.")

    if not isinstance(scope, role.content_type.model_class()):
        raise ValidationError("Role is not valid for this scope.")

    if not role.is_active:
        raise ValidationError("Role is not active.")

    validate_scope_available(scope)

    check_grant_policy(scope, role)

    validate_single_role_per_scope(scope, user)
    validate_only_one_project_manager(scope, role)
    validate_user_restrictions(scope, user)


class RoleChange:
    GRANT = "grant"
    UPDATE = "update"
    REVOKE = "revoke"
    # An invitation accepted: a grant whose inviter's authority was checked
    # when the invitation was created and is not checked again. Guards about
    # who may hand out the role skip it; guards about the invitee and the
    # scope treat it as a grant.
    ACCEPT = "accept"
    GRANTS = (GRANT, ACCEPT)


# Guards consulted before a role is granted, updated or revoked through the
# API, or offered and granted through an invitation or a permission request.
# Each is ``guard(scope, role, acting_user, change, user, email=None)`` and
# raises ``ValidationError`` (or ``PermissionDenied``) to refuse; apps register
# theirs in ``AppConfig.ready``. ``user`` is the user whose role changes, or
# None for an invitation not yet accepted, in which case ``email`` is the
# address invited, when there is one. ``acting_user`` is the inviter for an
# invitation, also on ``RoleChange.ACCEPT``, where ``invitation`` is the
# invitation accepted (None otherwise).
_role_change_guards: list = []


def register_role_change_guard(guard) -> None:
    _role_change_guards.append(guard)


def validate_role_change(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """Run the registered role change guards."""
    for guard in _role_change_guards:
        guard(
            scope, role, acting_user, change, user, email=email, invitation=invitation
        )


# Scopes below a project whose teams the project's own team may run: the
# permission to manage their team counts when held on their project too.
PROJECT_DESCENDANT_SCOPES = ("resource", "resourceproject")


def get_scope_project(scope):
    """The project a resource or resource project belongs to; None for any
    other scope."""
    meta = getattr(scope, "_meta", None)
    if meta is None or meta.model_name not in PROJECT_DESCENDANT_SCOPES:
        return None
    return get_parent_by_permission_path(scope, "project_path")


def guard_project_role_escalation(
    scope, role, acting_user, change, user=None, email=None, invitation=None
):
    """On a project, or a resource or resource project of one, whoever
    manages the team through a role on it or on the project hands out no role
    that lets its holder do more than they can.

    The team permissions say who may manage people, not which roles: without
    this, an awarded project's principal investigator could make a
    collaborator a project manager, who changes what the call awarded. Staff,
    and those managing the team through the organization, are not narrowed;
    roles today's project managers hand out are all within their own.
    """
    if change in (RoleChange.REVOKE, RoleChange.ACCEPT) or acting_user is None:
        # An accepted invitation was checked against the inviter when it was
        # created; it stays valid if they have since lost that authority.
        return
    model_name = getattr(getattr(scope, "_meta", None), "model_name", None)
    if model_name == "project":
        project = scope
        own_scopes = [scope]
    elif model_name in PROJECT_DESCENDANT_SCOPES:
        project = get_scope_project(scope)
        own_scopes = [scope, project]
    else:
        return
    if acting_user.is_staff:
        return
    permission = (
        get_update_permission(type(scope))
        if change == RoleChange.UPDATE
        else get_create_permission(type(scope))
    )
    if permission and has_permission(acting_user, permission, project.customer):
        return
    scope_q = Q()
    for own_scope in own_scopes:
        scope_q |= Q(
            content_type=ContentType.objects.get_for_model(own_scope),
            object_id=own_scope.pk,
        )
    held_roles = models.UserRole.objects.filter(
        scope_q,
        user=acting_user,
        is_active=True,
        role__is_active=True,
    )
    own_roles = held_roles.filter(
        Q(expiration_time=None) | Q(expiration_time__gte=timezone.now())
    ).values("role_id")
    if not own_roles.exists():
        if held_roles.exists():
            # Every role they manage the team through has expired; the expiry
            # task has not deactivated it yet, but it no longer counts.
            raise ValidationError(
                "Your role here has expired, so you can no longer grant roles."
            )
        # Not managing the team through a role on the project at all: the
        # grant was authorised otherwise (an invitation's auto-approval, a
        # permission request), and is that path's to decide.
        return
    own = set(
        models.RolePermission.objects.filter(role_id__in=own_roles).values_list(
            "permission", flat=True
        )
    )
    granted = set(role.permissions.values_list("permission", flat=True))
    if not granted <= own:
        if model_name == "project":
            raise ValidationError(
                "You can only grant roles that allow no more than your own role "
                "on this project."
            )
        raise ValidationError(
            "You can only grant roles that allow no more than your own roles "
            f"on this {scope._meta.verbose_name} and its project."
        )


@dataclass(frozen=True)
class RoleEventDetails:
    """What a scope adds to the generic role granted/updated/revoked event.

    ``context`` is merged into the event context. ``role_label``, when set,
    stands in for the role's name in the message (and is recorded as
    ``role_description``); ``scope_note`` is appended after the scope's name.
    """

    context: dict = field(default_factory=dict)
    role_label: str = ""
    scope_note: str = ""


# Describers enrich the generic role event for one scope model, so the event
# can carry what that scope knows without the permissions app importing it.
# Each is ``describer(user_role) -> RoleEventDetails | None``; apps register
# theirs in ``AppConfig.ready``.
_role_event_describers: dict = {}


def register_role_event_describer(model, describer) -> None:
    _role_event_describers[model] = describer


def describe_role_event(user_role) -> RoleEventDetails | None:
    describer = _role_event_describers.get(type(user_role.scope))
    return describer(user_role) if describer else None


def role_label(role_name: str, default: str, description: str | None = None) -> str:
    """What to call a system role in a sentence: the name staff gave it, or
    ``default`` while it keeps its shipped one.

    Read from the database each time: ``get_system_role`` may still hold the
    name from before a rename. A list passes the ``description`` its queryset
    read (``role_description_expression``).
    """
    if description is None:
        role = models.Role.objects.filter(name=role_name, is_system_role=True).first()
        description = role.description if role else ""
    if not description or description == enums.ROLE_DESCRIPTIONS.get(role_name):
        return default
    return description


def role_description_expression(role_name: str) -> Coalesce:
    """A system role's description as ``role_label`` reads it, for a queryset
    to read along with its rows: in the active language, else in those
    modeltranslation falls back to. Empty for a role that does not exist."""
    descriptions = [
        NullIf(
            build_localized_fieldname("description", language),
            Value(""),
            output_field=CharField(),
        )
        for language in resolution_order(get_language())
    ]
    role = models.Role.objects.filter(name=role_name, is_system_role=True)
    return Coalesce(
        Subquery(
            role.annotate(
                text=Coalesce(*descriptions, Value(""), output_field=CharField())
            ).values("text")[:1]
        ),
        Value(""),
        output_field=CharField(),
    )


def build_org_role_name(template, slug):
    """Build the ``PREFIX.<slug>.SUFFIX`` name for a customer-scoped clone.

    The owning organization's slug is embedded (instead of an opaque UUID) so the
    name is human-readable; it is kept in sync when the slug changes (see the
    Customer slug-change handler). The scope prefix stays first so
    ``name__startswith="PROJECT."`` filters keep working.
    """
    base = template.name
    if "." in base:
        prefix, suffix = base.split(".", 1)
    else:
        prefix, suffix = template.content_type.model.upper(), base
    return f"{prefix}.{slug}.{suffix}"


def ensure_unique_role_name(name, exclude_id=None):
    """Return ``name``, or ``name-2``/``name-3``/... if it collides.

    Role names must be globally unique. Since a slug is not database-unique and
    can be freed up and reused by another organization, this guards the embedded
    slug against name clashes.
    """
    qs = models.Role.objects.all()
    if exclude_id is not None:
        qs = qs.exclude(id=exclude_id)
    if not qs.filter(name=name).exists():
        return name
    index = 2
    while qs.filter(name=f"{name}-{index}").exists():
        index += 1
    return f"{name}-{index}"


# Prefixes of ``UserRole.source`` values whose grants and revocations must not
# email anyone: machine-driven membership syncs that would otherwise notify on
# every change. The events are still logged. Apps register their prefixes in
# ``AppConfig.ready``.
QUIET_GRANT_SOURCE_PREFIXES: set[str] = set()


def register_quiet_grant_source(prefix: str) -> None:
    QUIET_GRANT_SOURCE_PREFIXES.add(prefix)


def is_quiet_grant_source(source: str) -> bool:
    return bool(source) and any(
        source.startswith(prefix) for prefix in QUIET_GRANT_SOURCE_PREFIXES
    )


def add_user(
    scope,
    user,
    role,
    created_by=None,
    expiration_time=None,
    force=False,
    source="",
    reason=None,
    acting_user=None,
    audit_context=None,
    grant_reason=None,
):
    """Grant ``role`` to ``user`` on ``scope`` (low-level write primitive).

    Enforces the org-scoping policy (:func:`check_grant_policy`) so direct
    callers that bypass ``validate_role_grant`` still respect availability and
    concealment. Pass ``force=True`` for the few internal grants that must bypass
    the policy (e.g. onboarding's initial owner grant).

    ``source`` records the provenance of a machine-issued grant (e.g.
    ``rule:<uuid>``) and is what makes automatic revocation safe: reconciliation
    only ever touches rows it recognises as its own. ``reason`` goes into the
    audit event, so an automatic grant can say what caused it instead of the
    generic "System-initiated role assignment". ``grant_reason`` is stored on
    the grant (``UserRole.grant_reason``) and kept out of the event, whose
    feeds reach people who may not see it; left out, the grant stores
    ``reason``, a system's own account of it. ``acting_user`` records who
    performed the grant when that is not ``created_by``, whose authority the
    role is granted on (e.g. staff accepting an invitation for the invitee).
    ``audit_context`` adds fields to the audit event's context, so that what
    the reason describes can also be filtered on. These are appended last on
    purpose — several callers pass
    ``created_by`` and ``expiration_time`` positionally.
    """
    if not force:
        check_grant_policy(scope, role)
    content_type = ContentType.objects.get_for_model(scope)
    with role_change_transaction(scope):
        permission = models.UserRole.objects.create(
            user=user,
            role=role,
            content_type=content_type,
            object_id=scope.id,
            expiration_time=expiration_time,
            created_by=created_by,
            source=source,
            grant_reason=(reason or "") if grant_reason is None else grant_reason,
        )
        signals.role_granted.send(
            sender=models.UserRole,
            instance=permission,
            current_user=created_by,
            reason=reason,
            acting_user=acting_user,
            audit_context=audit_context,
        )
    return permission


def add_user_or_skip(
    scope, user, role, created_by=None, expiration_time=None, source="", reason=None
):
    """Grant ``role`` respecting the org-scoping policy, skipping on rejection.

    For non-interactive callers — signal handlers, auto-provisioning, group sync,
    team-restore — where one policy rejection (concealed or org-unavailable role)
    must not abort the whole operation. The grant is skipped and logged instead of
    raising. Returns the created ``UserRole`` or ``None`` if it was skipped.
    """
    try:
        return add_user(
            scope,
            user,
            role,
            created_by=created_by,
            expiration_time=expiration_time,
            source=source,
            reason=reason,
        )
    except ValidationError as exc:
        logger.warning(
            "Skipped granting role %s to user %s on %s: %s",
            role,
            getattr(user, "uuid", user),
            scope,
            exc,
        )
        return None


def update_user(
    scope,
    user,
    role,
    expiration_time=None,
    current_user=None,
    reason=None,
    grant_reason=None,
):
    """Set the expiration time of ``user``'s active ``role`` on ``scope``.

    ``grant_reason``, when given, replaces the reason stored on the grant;
    without one the grant keeps its reason. It stays out of the audit event,
    which records ``reason`` only.
    """
    try:
        permission = models.UserRole.objects.get(
            user=user,
            role=role,
            scope=scope,
            is_active=True,
        )
    except models.UserRole.DoesNotExist:
        return False
    if grant_reason:
        permission.grant_reason = grant_reason
        permission.save(update_fields=["grant_reason"])
    permission.set_expiration_time(expiration_time, current_user, reason=reason)
    return permission


def delete_user(scope, user, role, current_user=None, reason=None):
    try:
        permission = models.UserRole.objects.get(
            user=user,
            role=role,
            scope=scope,
            is_active=True,
        )
    except models.UserRole.DoesNotExist:
        return False

    if not reason:
        if current_user:
            reason = "Manual user removal via API"
        else:
            reason = "System-initiated user removal"

    permission.revoke(current_user, reason=reason)
    return True


def get_customer(scope):
    model_name = scope._meta.model_name
    if model_name == "customer":
        return scope
    else:
        return scope.customer


def get_role_customers(role) -> list:
    """Organizations the role is bound to through :class:`RoleAvailability`.

    A deployment-wide role has no binding and yields an empty list; an
    organization-private role (a clone) yields exactly its owning organization.
    The content type is resolved through ``TYPE_MAP`` so the permissions app
    stays independent of ``structure``.
    """
    customer_ct = ContentType.objects.get_by_natural_key(*enums.TYPE_MAP["customer"])
    customer_ids = list(
        models.RoleAvailability.objects.filter(
            role=role, content_type=customer_ct
        ).values_list("object_id", flat=True)
    )
    if not customer_ids:
        return []
    return list(
        cast("type[Model]", customer_ct.model_class()).objects.filter(
            id__in=customer_ids
        )
    )


def get_valid_content_types():
    """Content types an invitation or a binding may target. Not the site scope."""
    return [
        ContentType.objects.get_by_natural_key(*pair)
        for pair in enums.BINDABLE_TYPE_MAP.values()
    ]


def get_valid_models():
    return [ct.model_class() for ct in get_valid_content_types()]


def get_create_permission(model_class):
    return enums.CREATE_PERMISSIONS.get(model_class._meta.model_name)


def get_delete_permission(model_class):
    return enums.DELETE_PERMISSIONS.get(model_class._meta.model_name)


def get_update_permission(model_class):
    return enums.UPDATE_PERMISSIONS.get(model_class._meta.model_name)


def validate_user_restrictions(scope, user):
    """
    Validate user matches scope's email/affiliation/identity_source/AAI restrictions.

    For Projects, also validates against parent Customer restrictions; for a
    resource or resource project, against those of its project.
    User must match restrictions at each level (AND logic across levels).
    Within a level, user must match any email pattern OR any affiliation
    OR any identity source (OR logic for basic filters).
    AAI filters (nationality, organization_type, assurance) are additional requirements.

    Raises ValidationError if user doesn't match restrictions.
    """
    # A resource or resource project takes in only those its project would.
    project = get_scope_project(scope)
    if project is not None:
        validate_user_restrictions(project, user)
        return

    # Check if scope supports restrictions
    if not hasattr(scope, "user_email_patterns"):
        return

    # For projects, first check customer restrictions
    if hasattr(scope, "customer"):
        validate_user_restrictions(scope.customer, user)

    # Check basic restrictions (email/affiliation/identity_source)
    has_basic_restrictions = (
        scope.user_email_patterns
        or scope.user_affiliations
        or getattr(scope, "user_identity_sources", None)
    )

    basic_match = False
    if not has_basic_restrictions:
        basic_match = True
    else:
        # Check affiliation match (OR logic within affiliations)
        if scope.user_affiliations:
            if set(user.affiliations or []) & set(scope.user_affiliations):
                basic_match = True

        # Check email pattern match (OR logic within patterns)
        if not basic_match and scope.user_email_patterns:
            for pattern in scope.user_email_patterns:
                if UserDetailsMatchMixin._is_pattern_match(pattern, user.email):
                    basic_match = True
                    break

        # Check identity source match (OR logic within identity sources)
        if not basic_match:
            identity_sources = getattr(scope, "user_identity_sources", None)
            if identity_sources:
                if user.identity_source and user.identity_source in identity_sources:
                    basic_match = True

    if not basic_match:
        scope_name = scope._meta.model_name
        raise ValidationError(
            f"User email, affiliation, or identity source does not match the {scope_name} restrictions."
        )

    # Check AAI restrictions (additional requirements on top of basic match)
    # These are AND logic - each configured restriction must be satisfied

    # Check nationality restriction (OR logic - user must have one of the allowed)
    user_nationalities = getattr(scope, "user_nationalities", None)
    if user_nationalities:
        user_nat = getattr(user, "nationality", "") or ""
        user_nats = getattr(user, "nationalities", []) or []
        all_user_nats = {user_nat} | set(user_nats)
        all_user_nats.discard("")  # Remove empty string if present
        if not (all_user_nats & set(user_nationalities)):
            scope_name = scope._meta.model_name
            raise ValidationError(
                f"User nationality does not match the {scope_name} restrictions."
            )

    # Check organization type restriction (OR logic)
    user_organization_types = getattr(scope, "user_organization_types", None)
    if user_organization_types:
        user_org_type = getattr(user, "organization_type", "") or ""
        if user_org_type not in user_organization_types:
            scope_name = scope._meta.model_name
            raise ValidationError(
                f"User organization type does not match the {scope_name} restrictions."
            )

    # Check assurance level restriction (AND logic - user must have ALL required)
    user_assurance_levels = getattr(scope, "user_assurance_levels", None)
    if user_assurance_levels:
        user_assurance = set(getattr(user, "eduperson_assurance", []) or [])
        required_assurance = set(user_assurance_levels)
        if not required_assurance.issubset(user_assurance):
            scope_name = scope._meta.model_name
            raise ValidationError(
                f"User assurance level does not match the {scope_name} restrictions."
            )


# --- Pub/sub scope bindings (scope bindings / dispatch) ---------------------------------------
# One rule for BOTH "what you may bind a consumer to" (registration) and "who
# may still receive an event" (delivery): the user must hold an active role on
# the entity or one of its ancestors. get_scope_ancestors(offering) yields
# [offering, offering.project, project.customer, offering.customer], which is
# exactly what OfferingQuerySet.filter_for_user ORs over — so the unified path
# is never narrower than the legacy path it replaces. A scope type whose events
# follow a different chain (calls and proposals) registers it with
# logging.event_dispatch.register_event_chain, and both sides use that instead.


def scope_keys_for(scope) -> list[tuple[int, int]]:
    """(content_type_id, object_id) for `scope` and each of its ancestors."""
    keys = []
    for ancestor in get_scope_ancestors(scope):
        ct = ContentType.objects.get_for_model(ancestor.__class__)
        keys.append((ct.id, ancestor.id))
    return keys


def scope_keys_q(
    scope_keys, content_type_field="content_type_id", object_id_field="object_id"
):
    """OR of one Q per content_type, each with an ``object_id IN (...)``.

    Index-friendly on a (content_type, object_id) index and plain public API —
    deliberately not Django's private tuple-lookup machinery.
    """
    by_ct: dict[int, list[int]] = {}
    for ct_id, object_id in scope_keys:
        by_ct.setdefault(ct_id, []).append(object_id)
    query = Q()
    for ct_id, object_ids in by_ct.items():
        query |= Q(**{content_type_field: ct_id, f"{object_id_field}__in": object_ids})
    return query


def holds_any_role_on_scope_or_ancestor(user, scope) -> bool:
    """Registration guard: may this user bind a consumer to `scope`?"""
    if not user.is_active:
        return False
    if user.is_staff or user.is_support:
        return True
    if isinstance(scope, User):
        # Self-referential user scope: identity, not a UserRole. A user may
        # always bind to themselves; binding to anyone else is staff/support
        # only (handled above).
        return scope.id == user.id
    keys = scope_keys_for(scope)
    if not keys:
        return False
    return (
        models.UserRole.objects.filter(user=user, is_active=True)
        .filter(scope_keys_q(keys))
        .exists()
    )


def build_role_index(user, pairs) -> dict:
    """Answer many ``has_permission`` checks for one user in a few queries.

    The scope axis of :func:`users_with_role_on_any_scope_key`: that one asks
    "which of these users hold a role in this scope chain", this one asks
    "which of these scopes does this user hold each permission on". Takes an
    iterable of ``(permission, scope)`` pairs and returns a dict keyed
    ``(permission, content_type_id, object_id)``, suitable for passing to
    ``has_permission(..., role_index=index)``.

    One query per **distinct permission**, not per pair, so the cost is flat in
    the number of scopes. Callers may over-collect: a pair that never gets
    checked only widens an ``object_id IN (...)``, while a pair that is checked
    but missing from the index falls back to its own query.

    A site-wide grant of the permission marks every requested scope ``True``,
    so a batched check agrees with :func:`has_permission`.
    """
    scopes_by_permission: dict = {}
    for permission, scope in pairs:
        if permission is None or scope is None:
            continue
        ct_id = ContentType.objects.get_for_model(type(scope)).id
        scopes_by_permission.setdefault(permission, set()).add((ct_id, scope.id))

    held_globally = global_scope.global_permissions(user)
    index: dict = {}
    for permission, scope_keys in scopes_by_permission.items():
        if permission in held_globally:
            for ct_id, object_id in scope_keys:
                index[(permission, ct_id, object_id)] = True
            continue
        for ct_id, object_id in scope_keys:
            index[(permission, ct_id, object_id)] = False
        held = (
            models.UserRole.objects.filter(
                user=user, is_active=True, role__permissions__permission=permission
            )
            .filter(scope_keys_q(scope_keys))
            .values_list("content_type_id", "object_id")
        )
        for ct_id, object_id in held:
            index[(permission, ct_id, object_id)] = True
    return index


def users_with_role_on_any_scope_key(user_ids, scope_keys) -> set[int]:
    """Delivery re-auth, batched: which of `user_ids` still hold an active role
    somewhere in this event's scope chain. ONE query for the whole fan-out.

    Because `scope_keys` are the keys of a single event (entity + ancestors), a
    role on an unrelated binding cannot grant access to this event.
    """
    if not user_ids or not scope_keys:
        return set()
    return set(
        models.UserRole.objects.filter(is_active=True, user_id__in=list(user_ids))
        .filter(scope_keys_q(scope_keys))
        .values_list("user_id", flat=True)
    )


def walk_permission_path(obj, permission_path: str) -> list:
    """The objects visited from ``obj`` along its permission path, ``obj``
    first and the scope the path names last; empty when it names none."""
    path = getattr(obj.Permissions, permission_path, None)
    if path is None:
        return []
    visited = [obj]
    if path != "self":
        for part in path.split("__"):
            visited.append(getattr(visited[-1], part))
    return visited


def get_parent_by_permission_path(obj, permission_path: str):
    visited = walk_permission_path(obj, permission_path)
    return visited[-1] if visited else None


def get_scope_customer(obj):
    """Resolve the owning organization (Customer) along ``obj.Permissions.customer_path``."""
    return get_parent_by_permission_path(obj, "customer_path")


def readable_by_support(permission_function):
    """Let global support through a read gate otherwise held by scoped roles.

    Support can read every other reporting endpoint; an oversight body given
    that role should not lose the provider-level reports.
    """

    def check(request, view, scope=None):
        user = request.user
        if user.is_active and user.is_support and check_pat_support_scope(request):
            return
        permission_function(request, view, scope)

    # ActionsPermission hands the object to checks that carry `sources`.
    for attribute in ("permission", "sources"):
        if hasattr(permission_function, attribute):
            setattr(check, attribute, getattr(permission_function, attribute))
    # Read by access.py off the check itself.
    check.access_entries = [  # ty: ignore[missing-attribute]
        access.any_of(
            access.staff_or_support(), *access.describe_check(permission_function)
        )
    ]
    # Read by access.py off the check itself.
    check.needs_object = access.needs_object(  # ty: ignore[missing-attribute]
        permission_function
    )

    return check
