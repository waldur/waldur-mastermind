# Waldur Permission System Guide

## Permission Factory Usage

**ALWAYS use `permission_factory` instead of manual `has_permission` checks in ViewSets.**

### For ViewSet Actions

```python
# Define permissions as class attributes
compliance_overview_permissions = [
    permission_factory(PermissionEnum.UPDATE_CALL)
]

@action(detail=True, methods=["get"])
def compliance_overview(self, request, uuid=None):
    # No manual permission check needed - handled by permission_factory
    pass
```

### Permission Factory Patterns

- **Current Object**: `permission_factory(PermissionEnum.PERMISSION_NAME)` - no path needed
- **Related Object**: `permission_factory(PermissionEnum.PERMISSION_NAME, ["customer"])` - for related objects
- **Nested Path**: `permission_factory(PermissionEnum.PERMISSION_NAME, ["project.customer"])` - for nested relationships

### For perform_create/perform_destroy Methods

```python
# Use declarative permission attributes instead of manual perform_* overrides
def check_create_permissions(request, view, obj=None):
    """Check permissions for creating reviews."""
    serializer = view.get_serializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    proposal = serializer.validated_data["proposal"]

    if not has_permission(
        request.user,
        PermissionEnum.MANAGE_PROPOSAL_REVIEW,
        proposal.round.call,
    ):
        raise exceptions.PermissionDenied()

def check_destroy_permissions(request, view, obj=None):
    """Check permissions for destroying reviews."""
    if obj and not has_permission(
        request.user,
        PermissionEnum.MANAGE_PROPOSAL_REVIEW,
        obj.proposal.round.call,
    ):
        raise exceptions.PermissionDenied()

create_permissions = [check_create_permissions]
destroy_permissions = [check_destroy_permissions]
```

### When to Use Manual Checks

- Complex permission logic that doesn't map to standard object relationships
- Custom validation that requires dynamic permission targets
- Legacy code not yet refactored to declarative patterns

## Adding New Permissions

### 1. Define the Permission Enum

Add the new permission to `PermissionEnum` in `src/waldur_core/permissions/enums.py`:

```python
class PermissionEnum(StrEnum):
    MY_NEW_PERMISSION = "RESOURCE.MY_ACTION"
```

If the permission is for managing team members (creating/updating/deleting roles) on a scope type, also add it to the `CREATE_PERMISSIONS`, `UPDATE_PERMISSIONS`, and `DELETE_PERMISSIONS` dicts in the same file.

`get_create_permission` and its siblings look the scope up by the model's `_meta.model_name` (`serviceprovider`, `callmanagingorganisation`), not by the `TYPE_MAP` alias (`service_provider`, `call_organizer`), so those dicts need the model-name key: an alias-only key leaves the team to staff. When the two differ, map the model name to the alias in `_KEY_REMAP` in `print_permission_enums.py`, so that the frontend's `PermissionMap` keeps the alias. A test checks that every bindable scope type resolves.

### 2. Assign to Roles via permissions.yaml

**Do NOT use data migrations to assign permissions to roles.** Instead, add the permission to the appropriate roles in `docker/rootfs/etc/waldur/permissions.yaml`:

```yaml
- role: CUSTOMER.OWNER
  scope: customer
  permissions:
    - RESOURCE.MY_ACTION   # Add here
```

This file is loaded by the `import_roles` management command, which runs on deployment. The command creates roles and syncs their permissions from the YAML definition.

**Operator-defined custom roles** (a deployment's own role, not one shipped with Waldur) go
through a separate file, `docker/rootfs/etc/waldur/custom-roles.yaml`, mounted at
`/etc/waldur/custom-roles.yaml` — same schema, also loaded by `import_roles` on every
deployment, but empty (`[]`) by default. The `waldur-helm` chart exposes it as
`waldur.customRoles`. Don't add operator-specific roles to `permissions.yaml` — that file ships
with the image and is the same for every deployment.

**Reusing a built-in role's name here is also valid**, and is how an operator fully replaces
that role's permission set rather than adding/dropping individual permissions.
`import_roles` matches by name, so an entry for e.g. `CUSTOMER.OWNER` in `custom-roles.yaml`
overwrites its permissions with exactly the list given — the built-in `permissions.yaml` loads
first (in `initdb`), so this always wins. This is a deliberate, one-way handover: from then on
the operator owns that role's full permission set, and any permission mastermind adds to it in
a later release is loaded and then immediately overwritten again on every deployment until the
operator adds it to their own list too. Use `permissions-override.yaml`
(`add_permissions`/`drop_permissions`, below) instead when the goal is to adjust a role while
still tracking future upstream changes to it.

Two more caveats, regardless of which name is used. A role loaded from this file is created as
a **system role**, so it can no longer be renamed or deleted through the API; if a role of that
name was created by hand in the UI, it is converted to a system role and its permission set is
replaced by the file's. And there is no counterpart to `drop_stale_permissions` for roles —
removing a role from the file does **not** remove it from the database, it only stops being
managed. Deactivate roles you no longer want via `permissions-override.yaml`
(`is_active: false`) rather than by deleting the entry.

### 3. Use in ViewSets

```python
my_action_permissions = [
    permission_factory(PermissionEnum.MY_NEW_PERMISSION, ["project.customer"])
]
```

## Site-wide roles

A role is usually granted on one organization, project, offering, or call. A
site-wide role is granted once, and each permission on it applies to every
object.

Define it in `custom-roles.yaml` with `scope: global`. `permissions.yaml` ships
no global role. A deployment opts in, for example:

```yaml
- role: GLOBAL.ORDER_DESK
  description: See every order and approve or reject it
  scope: global
  permissions:
    - ORDER.LIST
    - ORDER.APPROVE
    - ORDER.REJECT
```

Staff can also create the role with `POST /api/roles/` and
`"content_type": "global"`. The role is left out of the organization role
picker (`available_for_customer`).

### Granting

Staff assign and revoke holders at `/api/global-user-roles/`. A personal access
token needs the staff scope.

- `GET` lists the active grants.
- `POST` body: `user` (uuid), `role` (uuid or name), optional `expiration_time`.
- `DELETE /api/global-user-roles/<uuid>/` revokes the grant. The row stays
  inactive for the audit log.

Adding the role through an organization's add-user action fails. The role's
scope has to match the object. The site scope is also not a target for an
invitation, a personal access token's `allowed_scopes`, or an event consumer's
bindings: roles are granted on it, but nothing is bound to it.

### What a site-wide role cannot carry

A site-wide role cannot manage an organization's or a service provider's team:
`CUSTOMER.CREATE_PERMISSION`, `CUSTOMER.UPDATE_PERMISSION` and
`CUSTOMER.DELETE_PERMISSION`. Held on every organization, they would let the
holder make themselves owner of any of them. `POST /api/roles/` and
`PUT /api/roles/<uuid>/` reject them on a global role, `import_roles` drops them
with a warning, and a global grant never satisfies them even when a role
carries one anyway. `waldur check_role_names` reports such a role as
`global-denied-permission`.

Team management below the organization stays grantable. A desk holding
`PROJECT.CREATE_PERMISSION` can invite people into any project. Toggling
`is_staff`, impersonation, site settings and deleting an organization are staff
checks rather than permissions, so no role carries them.

### What the grant does

Staff still passes before this lookup. `is_support` does not enter
`has_permission`. It stays the blanket read, and it combines with a global
write: support can see a row, and the site role supplies the action.

`has_permission` is true on every object for a permission held on the site
scope. A personal access token must list that permission. A token bound to
another organization cannot use the grant.

A list opens only for the permission that list already checks. An action
permission does not open the list. `ORDER.APPROVE` alone cannot list orders,
and `OFFERING.UPDATE` alone cannot open an offering. The holder acts on a row
they can already see, because they also hold the list permission, because they
are support, or because they have a role on that object.

| Permission on the site role | What it lists |
|---|---|
| `ORDER.LIST` | Every order |
| `PROJECT.LIST` | Every project |
| `RESOURCE.LIST` | Every resource |
| `OFFERING.LIST` | Every offering on the provider list, including drafts. The public catalog is unchanged |
| `CALL.LIST` | Every call, and the call lists support can already read, including reviews. Conflict-of-interest disclosures and reviewer bids stay staff-only |
| `ROUND.LIST` | Every round. It does not open calls or disclosures |
| `PROPOSAL.LIST` | Every proposal |
| `INVITATION.LIST` | Every invitation |
| `SERVICE_ACCOUNT.MANAGE` | Every project service account |
| `PROJECT.COURSE_ACCOUNT_MANAGE` | Every course account |

`PROPOSAL.EVALUATE` and `PROPOSAL.REVIEW` on a site role open nothing: they say
what a call's panel members and reviewers are for, and count only held on a
call or one of its rounds (see the call team in the proposal guide).

`PROJECT.CREATE` does not list organizations. Creating a project still needs an
organization the user can see. Support plus `PROJECT.CREATE` can create one in
an organization they do not belong to.

A site role is not membership. `get_connected_customers` and
`get_connected_projects` stay empty for a user whose only role is site-wide.
A site-wide `RESOURCE.SET_LIMITS` sees every limit-change request. Approving
one still needs permission to create the order.

The pending-order dashboard follows the approve rule: an `ORDER.APPROVE` grant
on the project, on its organization, or on the site. This changes the dashboard
for deployments that grant no site-wide role too: an approver whose grant is on
the organization, an organization owner for instance, now sees the orders
waiting in its projects. Before, the dashboard looked at project grants only.

### What it costs

A site-wide grant is consulted on every permission check, so its cost is what
every request pays. Until the first global role is granted, the site scope does
not exist and the checks cost nothing extra: each process notes that once a
minute. After the first grant, a user's site-wide permissions are loaded once
per request, so a request pays one query however many checks it makes. A
Celery task or a shell asks the database on each check.

The first grant on a deployment applies at once in the process that made it,
and within a minute in the other API and worker processes. Until then they
treat the grant as absent, so it never applies early. Grants and revokes after
that apply on the next request.

`OFFERING.LIST` also ships on `CUSTOMER.OWNER`, `CUSTOMER.MANAGER`, and
`OFFERING.MANAGER`. A role on the organization, project, offering, or service
provider still sees the offerings that connection already included.

Homeport's role form keeps its scope list in `ROLE_TYPES`. Add `global` there
before the administration screen can create the role. The grant screen uses
`/api/global-user-roles/`.

## Team visibility

Listing the members of a scope (`GET .../list_users/`) is gated on a
permission, not on role membership. The resource routes that list the same
people, `team_members` and `team` on `marketplace-resources` and `team` on
`marketplace-provider-resources`, apply the same rule; seeing the resource is
not enough. Staff and support always pass. Otherwise
the caller needs an active role that is one of the following:

- on the organization, and grants `CUSTOMER.VIEW_TEAM`
  (`PermissionEnum.VIEW_CUSTOMER_TEAM`);
- on any project of the organization, and grants `PROJECT.VIEW_TEAM`
  (`PermissionEnum.VIEW_PROJECT_TEAM`);
- on the scope itself, when that scope is not an organization or a project
  (resource, offering, call, proposal). No permission is needed here.

Provider-side access to a resource's team takes `OFFERING.UPDATE` on the
offering, on its organization or on that organization's service provider -- the
places a service provider manager's role may be held. Another role on the
provider organization, such as `CUSTOMER.SUPPORT` or `CUSTOMER.READER`, shows
the resource but not its team.

`permissions.yaml` grants `CUSTOMER.VIEW_TEAM` to `CUSTOMER.OWNER`,
`CUSTOMER.SUPPORT` and `CUSTOMER.READER`. It grants `PROJECT.VIEW_TEAM` to
`PROJECT.ADMIN`, `PROJECT.MANAGER` and `PROJECT.MEMBER`. A role without it,
such as a zero-permission placeholder, can no longer see who else is in the
organization. A role cloned into an organization copies its template's
permissions when it is created, and later additions to the template do not
reach it. Migration `permissions.0029_view_team_permissions` therefore adds the
view-team permission to the six system roles above **and to their existing
clones**, so organization owners on a cloned role keep the team listing after
the upgrade. It also covers stacks that never run `import_roles`.

Migration `permissions.0030_view_team_for_existing_roles` does the same for
**every other organization or project role that exists at upgrade time**, such
as roles staff created by hand, because until then any role let its holder list
the team. SRAM placeholder roles are left out: they are meant to be private.
Roles created after the upgrade get the permission only when someone grants it.

Roles defined in `custom-roles.yaml` are different: `import_roles` replaces
their whole permission set on every deployment, so the migration's addition is
dropped again. Add `CUSTOMER.VIEW_TEAM` / `PROJECT.VIEW_TEAM` to those roles'
`permissions` lists, or to `add_permissions` in `permissions-override.yaml`,
which is applied afterwards. `import_roles` warns about every organization or
project role it loads without the matching permission.

The test suite mirrors the YAML grant: an autouse fixture in the root
`conftest.py` adds the matching permission to every customer- and
project-scoped system role that `get_system_role` creates. A test that needs
the permission absent calls `role.delete_permission(...)`.

## Accounting visibility

`CUSTOMER.VIEW_ACCOUNTING` (`PermissionEnum.VIEW_CUSTOMER_ACCOUNTING`) decides
whether HomePort shows an organization's Accounting pages: invoices, payments,
payment profiles and credits. HomePort checks the permission, not the role
name, so a clone of `CUSTOMER.OWNER` with `ORDER.*` removed still sees
Accounting but cannot place orders. Staff always see it.

`permissions.yaml` grants it to `CUSTOMER.OWNER` only, the role that saw these
pages before. `import_roles` adds it to the owner role on the next deployment;
a stack that skips initdb (the local dev stack) needs `waldur import_roles`
run by hand. A clone of the owner copies its template's permissions once, so
clones made after the upgrade have it, but clones that already exist do not:
grant it to them in the role editor. Until then such a clone sees every other
owner screen but not Accounting, as before. Other roles get it only when
someone grants it, in the role editor or in `custom-roles.yaml`.

The API does not enforce the permission yet. Invoice, payment, payment profile
and credit reads are filtered by `GenericRoleFilter`, so any role on the
organization can still list them. Creating, editing and deleting a project
credit stays with owners and their clones (`is_owner`), so a role that only
views accounting sees credits read-only. The permission does widen one read:
a project credit's organization-wide figures (`customer_credit`,
`allocated_customer_credit`, `offerings`) are shown to owners and to roles
that grant `CUSTOMER.VIEW_ACCOUNTING` on the organization, and hidden from
everyone else.

## Reporting visibility

`CUSTOMER.VIEW_REPORTING` (`PermissionEnum.VIEW_CUSTOMER_REPORTING`) decides
which organizations a user sees under Reporting in HomePort. The user gets the
Reporting menu and the organization-scoped reports (Organization summary,
Quotas, Usage, Usage by user, Project detail) for every organization where one
of their roles grants it. The `customer.show_organisation_reporting` feature
must be on as well. Staff and global support users see all reports without it.

`permissions.yaml` grants it to `CUSTOMER.OWNER` and `CUSTOMER.READER`.
`import_roles` adds it to those roles on the next deployment. Clones of the
owner made after the upgrade copy it; clones that already exist need it
granted in the role editor. Other roles get it in the role editor or in
`permissions-override.yaml`.

The API does not enforce the permission. The report endpoints return what the
role can already list, so a role given `CUSTOMER.VIEW_REPORTING` also needs
`PROJECT.LIST` and `RESOURCE.LIST`. Without them the Organization summary and
Project detail reports are empty. `CUSTOMER.SUPPORT`, for example, has neither:

```yaml
- role: CUSTOMER.SUPPORT
  add_permissions:
    - CUSTOMER.VIEW_REPORTING
    - PROJECT.LIST
    - RESOURCE.LIST
```

## Slug permissions

Site agents name backend accounts after slugs: a SLURM account from the resource
or project slug, a Kubernetes namespace from the resource slug. A wrong or late
slug points an account at another allocation, so `PROJECT.SET_SLUG` and
`RESOURCE.SET_SLUG` are granted to **no role** in `permissions.yaml`, and out of
the box only staff can set a slug.

A deployment that wants others to name allocations grants the permission to the
roles it chooses, in `permissions-override.yaml`:

```yaml
- role: OFFERING.MANAGER
  add_permissions:
    - RESOURCE.SET_SLUG
- role: CUSTOMER.OWNER
  add_permissions:
    - PROJECT.SET_SLUG
```

`initdb` runs `import_roles` and then `override_roles` on every deploy, so the
grant is re-applied each time. Do **not** grant them through the role editor in
the UI: `import_roles` resets system roles to `permissions.yaml` on the next
deploy and the grant disappears.

What a holder can do:

| Permission | Checked on | Where it applies |
|---|---|---|
| `RESOURCE.SET_SLUG` | the resource's project or organization, its offering, the offering's organization or service provider | `POST .../marketplace-resources/{uuid}/set_slug/` (and the provider-resources twin); `slug` on order create names the new resource |
| `PROJECT.SET_SLUG` | the project or its organization | `POST /api/projects/{uuid}/set_slug/`; `slug` on project create |

Without the permission, `slug` on create is ignored, even when malformed, and
the slug template applies, as before. Other than staff, a holder cannot change
a slug once a backend account may exist or is being created:

- a resource is locked once it has a `backend_id`, or once its creation order
  is executing, done or erred. While the order still awaits approval or its
  start date, the slug can change;
- a project is locked once any of its non-terminated resources is.

The check and the save run under row locks on the resources and their creation
orders, so an order cannot start executing in between. Slugs must be unique
per model. Every change is recorded in the event log with the old and new slug
and the caller.

## Declaring who may call an endpoint

Every API route must say who may call it. `AccessCoverageTest`
(`src/waldur_core/core/tests/test_access_coverage.py`) walks every DRF route
and method — including `update` (PUT) and `partial_update` (PATCH) separately —
and fails, listing by app the routes that declare nothing and the routes that
rely on a check with neither a description nor a docstring. `IsAuthenticated`
alone does not count, and neither does a check known only by its name. It runs in the `Check API access coverage` CI job, which
is allowed to fail until every app has declared its routes; the sharded unit
suite skips it. Run it locally with:

```bash
DJANGO_SETTINGS_MODULE=waldur_core.server.test_settings_local uv run pytest \
  -m access_coverage src/waldur_core/core/tests/test_access_coverage.py
```

The same resolver, `waldur_core.core.access.access_for`, writes `x-permissions`
into the OpenAPI schema, so what a route declares is what the API reference shows.

A route declares access by any of:

- **A check in `<action>_permissions`, `safe_methods_permissions` or
  `unsafe_methods_permissions`.** `permission_factory` checks describe
  themselves by their permission. The shared checks in
  `waldur_core.structure.permissions` (`is_staff`, `is_owner`,
  `is_administrator`, ...) are built from role tables (`OWNER_ROLES`,
  `PROJECT_ADMIN_ROLES`, ...) that drive both their enforcement and their
  description. Any other check function is described by its docstring's first
  paragraph; to describe it precisely, decorate it:

    ```python
    from waldur_core.core import access

    @access.describes(access.owned("The caller's own SSH key."), needs_object=True)
    def is_key_owner(request, view, obj=None):
        ...
    ```

  A check that needs an object (`permission_factory`, the shared role checks,
  or one declared with `needs_object=True`) does not count on a route without
  one, such as `create`, `list` or a `detail=False` action: `ActionsPermission`
  calls it without an object, and it lets everyone through.

  On a detail route, `ActionsPermission` looks the object up itself only for
  `permission_factory` checks with `sources` (`requires_object`). Every other
  object check — the shared role checks among them — runs in
  `has_object_permission`, which DRF calls from `get_object()`. A detail action
  that never calls `get_object()` therefore skips those checks, although the
  schema lists them; such an action must call `get_object()` or check its
  object itself.
- **A permission class.** Classes that pick by method describe themselves with
  a `describe_access(view, method, requires_authentication)` classmethod;
  others are described by their docstring. A class that narrows how a request
  may be made rather than who makes it (a feature switch, a token-scope rule)
  returns `[]` from `describe_access`, so it does not count.
- **`access_declarations` on the view**, for checks made in a serializer or an
  action body, and for routes that are open on purpose. Keys are action names
  (or lowercase HTTP methods on a plain `APIView`):

    ```python
    access_declarations = {
        "add_user": [access.custom("The serializer requires CUSTOMER.CREATE_PERMISSION on the scope.")],
        "countries": [access.authenticated()],
        "health": [access.public()],
    }
    ```

  A mixin declares the actions it adds: a view's declarations add to those of
  its bases, and its entry for an action replaces theirs. `UserRoleMixin`
  declares `list_users`, `add_user`, `update_user` and `delete_user` this way,
  for every view that uses it.

  Never declare by adding to `<action>_permissions`: an action's own list
  replaces the view-level `unsafe_methods_permissions`, so it would drop the
  checks the action relied on.
- **`GenericRoleFilter`** in `filter_backends` declares that `list` and
  `retrieve` show only what the caller's roles reach (`x-visibility: role`).
  A subclass that shows more says so with its own `access_visibility`, as the
  support issue and comment filters do (`role_caller_or_helpdesk`). A filter
  backend that narrows by a rule of its own sets
  `access_visibility = access.CUSTOM_VISIBILITY`, and the first paragraph of
  its docstring says what it shows (`x-visibility: custom` with
  `x-visibility-description`); without a docstring the route counts as
  undescribed.
- **`@access.shows(...)` on `get_queryset`**, for a view that narrows its
  queryset itself rather than in a filter backend. It says what list and
  retrieve show (`x-visibility: custom`), in place of what the filter backends
  say. It describes `get_queryset` alone. A backend that narrows further
  says how in a sentence of its own, `access_visibility_note`, which is added
  to a custom visibility on the routes that run the backend; an action
  declared with `filter_backends=[]` drops it, as it drops the narrowing. A
  subclass that overrides `get_queryset` says what its own shows.

    ```python
    @access.shows("Resources of projects and organizations where the caller holds a role.")
    def get_queryset(self):
        return self.queryset.filter_for_service_consumer(self.request.user)
    ```

- **`access_filtered_actions` on the view**, for other read actions that look
  their object up with `get_object()` as retrieve does, or list
  `filter_queryset(get_queryset())` as list does. They share the visibility
  of list and retrieve. Name no action that reads past the queryset (a
  `get_queryset()` without `filter_queryset`, a model manager, another
  view's objects): the schema would call it narrowed when it is not. Any
  other read action declares its own access.

    ```python
    access_filtered_actions = ("details", "offering", "plan_periods")
    ```

### How to declare an app's routes

Prefer a check that both enforces a rule and describes it over a declaration
next to a check made elsewhere: one statement of the rule cannot drift apart
from itself.

- A check made in an action body against the object (`get_object()` followed
  by a test) moves into `<action>_permissions` as a check function decorated
  with `@access.describes(..., needs_object=True)`, or as a shared check such
  as `structure_permissions.is_staff`. It then runs while the object is looked
  up, before the request data is validated.
- A check that needs the validated request (the scope named in a create
  request, say) stays where it is, and the view declares it in
  `access_declarations`. Keep the description next to the function that makes
  the check, so that both change together; `waldur_core.users.utils` does this
  for `can_manage_invitation_with`.
- A route open on purpose declares `access.public()` or `access.authenticated()`.

Once every route of an app says who may call it, give the app a
`tests/test_access_declarations.py` that calls `assert_app_routes_declared`
(from `test_access_coverage.py`) with the app's name as the report gives it, as
`waldur_core/users` does. The unit suite then fails if one of its routes stops
saying so, while the report job is still allowed to fail. The test lives with
the app because CI selects tests by the app a change touches.

## Updates that name another object

The checks of `update_permissions` look at the object as it is now. When the
request may also name a new parent, such as another project or offering, the
caller's rights on that one are a separate question. In this order of
preference:

1. Keep the field read-only on update: list it in `Meta.protected_fields`. The
   serializer needs `AugmentedSerializerMixin`, or `ProtectedFieldsMixin`, before
   `ModelSerializer` in its bases. The field is then ignored, so a client may
   still send back what it read. Not for a field that create requires: the API
   schema has one request component per serializer, and the one of update, which
   lacks the field, may take the place of the one of create. Check the schema.
2. Refuse a changed value in `validate_<field>()`.
3. Check the caller's rights on the new object in `validate_<field>()`, as when
   creating.

Test it with a target the caller has no rights on, for PUT as well as PATCH, and
on every endpoint that uses the serializer.

`waldur_core/core/tests/test_update_relations.py` lists every relation an update
accepts and fails for one that is not in `update_relations.txt`, where each line
says what makes it safe. It does not know whether that is true: review a new line
as you would a permission check. An action other than update that takes PUT or
PATCH is read by its `<action>_serializer_class`, which it must therefore declare.
Not covered: staff-only endpoints, actions taking POST, plain `APIView`s, and
fields that name an object as plain text.

## Permission System Behavior

### Expiration Handling

- Basic permission queries (`get_users_with_permission`, `get_scope_ids`) include all roles regardless of expiration
- Expiration checking is explicit via `has_user(expiration_time=False)`, not implicit in `has_permission()`
- Use `has_user(expiration_time=current_time)` for time-based validation

### Grant reason

A grant can record why it was made, for example the signed contract a
reviewer's access to a call rests on ("Contract EHPC-2026-123 signed on
2026-12-01"). Every `add_user` action of a scope using `UserRoleMixin`
(organisations, projects, offerings, calls, ...) and the site-wide
`/api/global-user-roles/` accept an optional `reason` (at most 500
characters). It is stored on the grant as `UserRole.grant_reason` and returned
by `list_users`. It is kept out of the audit events: project and proposal event
feeds reach members who may not see it, so the `role_granted` event says "Manual
role assignment via API" as before. Nor is it in `/api/user-permissions/`, whose
serializer is also every user's `permissions` in `/api/users/`.

In code, `permissions.utils.add_user(..., grant_reason=...)` stores a reason
without logging it. A system's own account of a grant, `reason=...` ("SRAM
project rule …", "Accepted the call's reviewer pool invitation."), goes into
the event as before and is stored as the grant's reason when no `grant_reason`
is given. Copying a call team to another round, or moving it between the call
and its rounds, keeps each grant's reason; a move that merges several rounds'
grants joins their different reasons with "; ".

The portal asks for and shows a reason only in call and proposal teams, and
only while the `marketplace.show_call_grant_reason` feature is on, which it is
by default. Turned off, the add-member dialog has no reason field and the team
list no column. Organization, project and offering teams have neither. The API
accepts and returns reasons for every scope either way, so integrations and
auto-provisioning rules can still record one.

Without a reason the grant's `grant_reason` stays empty. The event's generic
"Manual role assignment via API" or "System-initiated role assignment" is not
stored.

A reason is changed in two places, and kept everywhere else:

- `update_user` with a non-empty `reason` replaces it; the `role_updated`
  event does not record it. Left out or blank, the grant keeps its reason. The
  action sets `expiration_time` as sent, so send it along.
- `/api/user-permissions/<uuid>/restore/` with a non-empty `grant_reason`
  replaces it. Its `reason` says why the grant is restored, for the event, and
  leaves the stored reason alone. Without a `grant_reason` the restored grant
  keeps the reason it was first made for. A rule of auto-provisioning that
  restores a grant it revoked stores its own reason, as on a fresh grant.

`export_structure` / `import_structure` carry it in `user_roles`.

**Who sees it.** A reason may name a contract or another private
arrangement, so `list_users` shows other members' reasons only to those who
manage the team: staff, support, and holders of the scope's add-member
permission (`CREATE_PERMISSIONS` for the scope type) on its organization, on
the scope or on a management parent. Everyone else who may list the team sees
the reason on their own grant only; the others' read as empty, the same as a
grant made without one. A viewset extends this through
`UserRoleMixin.can_see_grant_reasons`; the proposal team adds those overseeing
the call. Reviewer-only viewers of a proposal team get no `grant_reason`
field at all, as they get no expiry.

### Error Handling

- `permission_factory` doesn't catch `AttributeError` and convert to `PermissionDenied`
- Test for actual exceptions the system raises, not ideal ones
- Handle `AttributeError` when accessing missing nested attributes

## Data Accuracy Critical Areas

- **User counting**: Always use `distinct()` on user_id to avoid double-counting users with multiple roles
- **Permission checks**: Handle edge cases (None scope, missing attributes) gracefully
- **Financial calculations**: Never approximate - exact calculations required

## Performance Optimization

### Query Optimization Strategy

- Use `select_related()` for foreign keys
- Use `prefetch_related()` for reverse relationships
- Use `distinct()` for deduplication instead of manual logic
- Accept 20-30 queries for complex operations rather than approximations
- Verify permission checks use reasonable query counts (≤3 for most operations)

## Personal Access Tokens — entity scoping

`PersonalAccessToken` has two scope layers:

1. `scopes` — the permission allowlist (subset of `PermissionEnum`). A PAT
   can only ever exercise permissions that the user holds *and* that are
   listed here.
2. `allowed_scopes` — optional list of entity bindings restricting *where*
   the PAT can act. Stored as `[{content_type_id, object_id}, …]`. Created
   from `[{type, uuid}, …]` where `type` is a key of
   `permissions.enums.TYPE_MAP` (e.g. `customer`, `project`, `offering`,
   `resource`, `resource_project`, `call`, `proposal`, `service_provider`,
   `call_organizer`).

### Enforcement

`_pat_scope_check` (and the `_pat_entity_check` helper in
`waldur_core.permissions.utils`) runs ahead of the `is_staff` bypass so a
scoped PAT narrows even staff users. The rules:

- Empty `allowed_scopes` → no entity restriction (legacy behaviour).
- `scope=None` request + non-empty bindings → denied. A scoped PAT cannot
  perform scope-less / global actions.
- Otherwise → allowed iff the request scope, or any of its ancestors per
  `get_scope_ancestors`, matches one of the PAT's bindings, or the binding is
  on the service provider of an offering among them. The walk is upward-only:
  a PAT bound to a child entity does **not** authorise actions on its parent.

The shared role checks in `waldur_core.structure.permissions` (`is_owner`,
`is_administrator`, `is_service_manager`, `is_offering_manager`) apply the
bindings too, through `check_pat_binding_on_path`. The check walks the object's
permission path (`customer_path` for the organization roles, `project_path` for
the project roles) to the scope it tests the role on, and a binding has to name
the object, an object on that path, or a scope the last one lies under. So an
owner's token bound to one project passes `is_owner` on that project and on the
objects whose path runs through it, such as its resources and cost policies,
and on no other project's, nor on the organization itself. The walk does not
follow other links up from the object, so a token bound to a consumer project
does not pass `is_owner` on a provider's project group for that project, while
one bound to the service provider does. Nor does a token bound to a marketplace
resource pass `is_administrator` on the backend resource behind it, such as an
OpenStack instance: that object's path runs to its project and does not pass
through the marketplace resource.

These checks name no permission, so the token's `scopes` do not limit them yet:
within its bindings, a token acts with its user's full role on an endpoint
gated by a role check, whatever permissions it lists.

A binding limits where a token acts and a role says what it may do, so the two
need not sit on the same object. `has_permission_on_any_source` and
`permission_factory` check them in up to two steps:

1. For each source, the rules above apply to the source and the role is looked
   up on it. Any source passing both allows the action.
2. Only with `binding_on_path=True`: a binding still counts if it **exactly
   names** the target or an object on the way to a source, or the provider of an
   offering among those. The role may then be on any source.

Step 2 lets an organization owner's token bound to an offering act on that
offering's resources through `["offering", "offering.customer"]`, and one bound to
a project update it through `["*", "customer"]`. It does not walk upward:
`get_scope_ancestors` reaches a resource's project and a private offering's
project, and following them would let a consumer binding use provider-only
sources.

Opt in only for an action that changes its target and what belongs to it alone.
An action creating a sibling of its target, writing a record other objects share
(an offering's scope, a provider-wide account), or naming both the consumer and
the provider side among its sources keeps the default. A read gate or a flag
that mirrors a write gate passes the same value, so it cannot show what the
write refuses:

```python
set_as_ok_permissions = [
    permission_factory(
        PermissionEnum.SET_RESOURCE_STATE,
        OFFERING_SCOPED_SOURCES,
        binding_on_path=True,
    )
]
```

The flag does not touch step 1: a token bound to the object that holds the role,
such as an offering manager's token bound to their offering, passes on that
source either way. A direct `has_permission(request, permission, parent)` keeps
the binding on `parent`.

Opted in today: the provider's actions on a resource that use
`OFFERING_SCOPED_SOURCES`, the offering updates behind `can_update_offering`,
updating a project, and approving or rejecting a project end date change
request, which changes the project as updating it does.

### Restrictions

- `STAFF.ACCESS` / `SUPPORT.ACCESS` cannot be combined with `allowed_scopes` —
  those scopes are global by design.
- Non-staff users may only bind a PAT to entities where they hold at least
  one of the requested permissions (directly or via an ancestor) — this
  guard prevents privilege escalation through binding.
- Bindings are immutable. `rotate` preserves them; there is no PATCH
  endpoint. To change bindings, create a new PAT.
- The AI assistant's chat and tool endpoints (`TokenNotBound`) and the MCP
  server (`authorize_mcp_pat`) refuse a bound PAT: their tools read through
  the user rather than `filter_queryset`, so the bindings can't be applied.
- Bindings do **not** auto-revoke when the granting role is removed. The
  stored `allowed_scopes` continue to surface entity names in the PAT
  list/detail response, but enforcement falls through to the user's
  current roles — the binding can only narrow access, never grant it.
  If a user is removed from a customer, their PAT may still display the
  customer's name (a minor info-leak about an entity they used to have
  access to); to scrub it, revoke and recreate the PAT.

### List-endpoint result filtering

`PATScopeListFilter` in `waldur_core.permissions.pat_filtering` narrows
both list and detail querysets so a scoped PAT only sees entities reachable
from its bindings. It is installed once at app ready by
monkey-patching `GenericAPIView.filter_queryset` — viewsets that override
`filter_backends` are still covered, since the patch wraps the original
implementation and applies the PAT filter after the viewset's own
backends. Detail endpoints inherit the same narrowing because DRF's
`get_object` calls `filter_queryset` before `get_object_or_404`.

**Coverage**: the nine `TYPE_MAP` entity models are filtered:

| Model | Reachable from binding type |
|---|---|
| `structure.Customer` | `customer` |
| `structure.Project` | `customer`, `project` |
| `marketplace.Offering` | `customer`, `offering`, `service_provider` |
| `marketplace.Resource` | `customer` (the consumer's), `project`, `offering`, `resource`, `service_provider` |
| `marketplace.Order` | `customer` (the consumer's), `project`, `offering`, `resource`, `service_provider` |
| `marketplace.ResourceProject` | `customer` (the consumer's), `project`, `offering`, `resource`, `resource_project`, `service_provider` |
| `marketplace.ServiceProvider` | `customer`, `service_provider` |
| `proposal.CallManagingOrganisation` | `customer`, `call_organizer` |
| `proposal.Call` | `call` (no ancestor inheritance) |
| `proposal.Proposal` | `proposal` (no ancestor inheritance) |

**Public catalog**: on a view that sets `pat_public_catalog = True` — the
`marketplace-public-offerings` endpoints, including `k8s_sites` — the
`Offering` rule also keeps the shared offerings that the organizations the
token is bound to could see, so a token bound to a consumer organization or
project can still find what to order. The view has already limited its
queryset to what the user may see, so this only narrows it:

- The bound organizations are those the token names, plus the organizations
  of bound projects and service providers. Organization groups count only
  through them, not through the user's other organizations.
- In the `hide_inaccessible` and `require_membership` visibility modes, a
  shared offering needs no organization groups or one of the bound ones, and
  an unarchived plan with no groups or one of the bound ones.
- An offering restricted to roles is kept if the user holds a listed role
  where the token can order, or has a resource of it there. The token can
  order in a bound project, or in any project of an organization bound
  directly or through a service provider; a role counts on such a project or
  on its organization, as order creation checks it, and on an organization
  bound directly or through a service provider even before it has a project.
  A project binding does not lend its organization's other projects.
- The catalog's plan lists (offering details, `plans/`, `plans/<uuid>/` and
  `is_accessible`) show a bound token only the plans with no organization
  groups or one of the bound organizations' groups that is also the user's.
  The same serializer elsewhere, such as a resource's `offering/` details,
  shows the user's plans as before.

Staff and support are not narrowed. Non-shared offerings still need a binding
that reaches them, and `marketplace-provider-offerings` applies the rule
unchanged. The rules live in `marketplace.catalog.pat_catalog`.

Apps register rules for their own models from `ready()`:
`structure.AccessSubnet` is reachable from `customer` only, and
`matrix_chat.MatrixHistoryExport` from the room's `customer` or `project`.
The credit models of `invoices` follow the rule that an organization's money is
reached from the organization only:

| Model | Reachable from binding type |
|---|---|
| `invoices.CustomerCredit` | `customer` |
| `invoices.ProjectCredit` | `customer`, `project` |
| `invoices.CreditTransaction` | a row of the organization credit: `customer`; a row of an allocation: `customer`, `project`; a row of a deleted allocation: none |

Endpoints whose model has no rule (e.g. `/api/invoices/`) currently pass
through unfiltered. Add a builder via
`register_pat_filter`, in `pat_filtering.py` or the app's `ready()`, to extend
coverage.

**Lists nested under a parent**: the rules only follow an object's own
ancestors, so they would empty a list of one parent's children that belong
to other organizations. An example is a service provider's consumers under
`/api/marketplace-service-providers/{uuid}/`: `projects/`, `customers/`,
`customer_projects/` and `user_customers/`. Such a view names its parent in
`get_pat_binding_parent()`. When the PAT's binding covers that parent
(`_pat_entity_check`), the filter returns the view's queryset unchanged;
otherwise the model's rule applies as usual. Define it only on a view whose
`get_queryset` already limits the queryset to the parent's children. The
service provider views share it through `ServiceProviderConsumersMixin` in
`marketplace/resources/provider_consumers.py`.

**Codepath limit**: the install only wraps `GenericAPIView.filter_queryset`.
Views that bypass that codepath — `APIView` subclasses, custom actions
that call `Model.objects.filter(...)` directly without going through
`self.filter_queryset(self.get_queryset())`, or bespoke CSV/export
endpoints — are **not** filtered. If you add such a view and it returns
data for an entity in `TYPE_MAP`, call `PATScopeListFilter().filter_queryset(...)`
on the queryset yourself before serialising.
The `facets` action of `FacetsMixin` (`waldur_core.core.facets`) runs the
view's backends itself, so it does this for the rows it counts: facets count
what the list shows a bound token.

### Performance notes for scoped-PAT hot paths

`_pat_entity_check` calls `get_scope_ancestors(scope)`, which dereferences
foreign-key attributes on the request scope. If the view's queryset
doesn't `select_related` those FKs, each scoped-PAT permission check
incurs an extra DB round-trip per ancestor. Views that are hot under
PAT auth should `select_related("customer", "project__customer",
"offering")` (or whichever ancestors apply) — scoped PATs walk the
ancestor chain on every permission check, so each missed `select_related`
multiplies into one query per ancestor per check.

## Role definition history

Changes to what a role means (permissions, name, description, scope, status, template)
are recorded as events, and `GET /api/events/?role_uuid=<uuid>` lists those of one role.
Homeport shows them under **History log** on each role in Administration → Roles. Grants
and revocations are not included: they are in the log of the scope they apply to.

| Changed by | Recorded as |
|---|---|
| A user, through the API (offering roles included) | That user |
| A deployment (`initdb`), including its data migrations | `System (deployment)` |
| `import_roles`, `override_roles` or `drop_stale_permissions` run by hand | `System (<name> command)` |
| The SRAM sync | The account SRAM connects with, or `System (SRAM sync)` |

`initdb` resets system roles to `permissions.yaml` and then re-applies the overrides, so
it records the net change only: it snapshots the role definitions before the migrations,
runs the commands with `--no-audit`, and compares at the end. A deployment that leaves
every role as it was records nothing. An edit made in the UI to a system role that the
deployment resets does show up, as a change made by the deployment. An edit made while
the deployment runs is recorded twice: under the user who made it, and in the net change
of the deployment.

A migration cannot record its own changes. When you migrate outside `initdb`, wrap it:

```bash
waldur audit_role_changes --snapshot roles.json
waldur migrate
waldur audit_role_changes --compare roles.json
```

Code that changes a role outside the API should use
`waldur_core.permissions.audit.recorded_changes`. Not recorded:

- edits made directly in the database, unless they fall between the two steps above;
- which organizations or offerings a role is available in;
- what an `initdb` changed if it is killed before it can compare;
- a system role created on first use;
- roles loaded or removed by the demo tools `import_structure` and `cleanup_structure`.

A role that SRAM moves to another organization is recorded as deleted in the old one and
created in the new one, so that neither log names the other organization.

## Role hygiene report

`waldur_core/permissions/hygiene.py` checks the role catalogue for names that
are not machine codes, system roles this release does not define, clones whose
name or organization binding drifted, custom roles that are silently offered in
every organization, permissions that can never apply to a role's scope, and
project roles that can add people but lack a permission of `PROJECT.MEMBER`, so
their holders cannot grant it.
Offering catalog roles (`resource` / `resource_project`) are exempt — their
names are the provider's to choose.

Two entry points, both read-only:

```bash
waldur check_role_names                       # text, exits 1 on errors
waldur check_role_names --severity warning    # errors and warnings only
waldur check_role_names --format json
```

```http
GET /api/roles/hygiene_report/                # staff only
```

Only the findings that cannot be legitimately deployment-specific carry the
error severity that fails the command: a name that is not a machine code, a
system role bound to the wrong scope, a clone whose name drifted from its
organization, a clone that lost its organization binding, and a role bound to
more than one organization. A role name this release does not define is a
warning — `import_roles` marks every role in a deployment's own
`permissions.yaml` as a system role, and a deployment cannot add its roles to
`SYSTEM_ROLE_SCOPES`.

Two tables drive the scope checks and are the place to extend when a scope type
or permission category is added, both in `permissions/enums.py`:
`SCOPE_ANCESTORS` (which scopes a role governs from where it is granted) and
`PERMISSION_TARGET_SCOPES` (the scope each permission category acts on). A
permission is meaningful on its target scope and on every ancestor of it; a
category missing from the table is skipped rather than guessed at.

## Quiet grant sources

`UserRole.source` records who issued a machine-made grant (`rule:<uuid>`, `sram:<uuid>`, ...). Role events carry it as `role_source`. `import_structure` gives `import:unknown-granter` to a role that a person granted whom the target database does not have. An app can register a source prefix with `waldur_core.permissions.utils.register_quiet_grant_source(prefix)` in `AppConfig.ready`: grants and revocations with that prefix are still logged, but their events carry `suppress_email: true` and email hooks skip them. The SRAM integration registers `sram:` and `sram-rule:`, since its membership sync would otherwise email on every change.
