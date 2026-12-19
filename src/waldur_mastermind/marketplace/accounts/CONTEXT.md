# Provider accounts

Provider accounts owns how Waldur users, projects, and automated workloads are represented at a service provider: offering and provider-wide user accounts, robot/service/course accounts, POSIX UID/GID pools and project groups, the GLAuth LDAP configuration tree, and sub-projects inside a resource.

## Owns

- Packages: `accounts`, `posix`, `resource_projects`
- User & workload account models in `accounts.models`: `ServiceProviderAccount`, `OfferingUser`, `OfferingUserGroup`, `OfferingRoleGroup`, `AccountCreationFailure`, `ScopedServiceAccount`, `ProjectServiceAccount`, `CustomerServiceAccount`, `RobotAccount`, `CourseAccount`
- POSIX identity & group models in `posix.models`: `PosixIdPool`, `PosixIdentity`, `ServiceProviderProjectGroup`
- Resource sub-project models in `resource_projects.models`: `ResourceProject`, `ResourceMemberSyncStatus`, `ResourceMemberSyncReport`

## Ubiquitous language

- **Offering user** (`accounts.models.OfferingUser`): a `User`'s account on a specific `Offering` (`username`, lifecycle `state`, restriction flag, backend metadata), optionally backed by a shared `ServiceProviderAccount` when the offering shares provider-level usernames (`accounts.provider_accounts`).
- **Account creation failure** (`accounts.models.AccountCreationFailure`): the latest reason Waldur could not create a user's account on an offering, written by `accounts.utils.record_account_failure`, cleared when the account appears, and read by `accounts.warnings` for the offering's missing-accounts warning.
- **Service / Robot / Course account**: non-personal or temporary provider credentials — `ProjectServiceAccount` and `CustomerServiceAccount` (managed via external account APIs in `accounts.service_accounts`), `RobotAccount` (resource-scoped automation account with authorized keys/users), and `CourseAccount` (short-lived project teaching account).
- **POSIX pool & identity** (`posix.models.PosixIdPool`, `posix.models.PosixIdentity`): an offering- or provider-scoped integer range allocating collision-free numeric UIDs and GIDs (`posix.ids.allocate`) to users, robot accounts, and groups.
- **Provider project group** (`posix.models.ServiceProviderProjectGroup`): a provider-wide POSIX group (`gid`, group name) representing a Waldur `Project` across qualifying offerings (`posix.project_groups`), rendered into LDAP via `posix.glauth.render_glauth_toml`.
- **Resource project** (`resource_projects.models.ResourceProject`): a sub-project namespace within a single `Resource` that holds its own role grants (`resource_projects.role_scope.ResourceProjectRoleScope`) and tracks member sync status reported by providers.

## Public interface

- **Read models**: `accounts.models.OfferingUser`, `accounts.models.ServiceProviderAccount`, `accounts.models.RobotAccount`, `accounts.models.ProjectServiceAccount`, `accounts.models.CustomerServiceAccount`, `accounts.models.CourseAccount`, `posix.models.PosixIdPool`, `posix.models.PosixIdentity`, `posix.models.ServiceProviderProjectGroup`, `resource_projects.models.ResourceProject`.
- **Account provisioning & directory helpers**:
  - `accounts.services`: transactional account commands owning row locks, FSM state transitions, audit logging and propagation: `create_offering_user`, `update_offering_user`, `update_provider_account`, `set_posix_attributes`, `set_offering_user_restricted`, `begin_creating_offering_user`, `set_offering_user_pending_additional_validation`, `set_offering_user_pending_account_linking`, `complete_offering_user_validation`, `mark_offering_user_ok`, `mark_offering_user_error_creating`, `mark_offering_user_error_deleting`, `request_offering_user_deletion`, `begin_deleting_offering_user`, `acknowledge_offering_user_deletion`, `update_offering_user_comments`, `set_initial_password`, `clear_initial_password`, `update_offering_user_runtime_state`, `create_course_accounts_bulk`, `request_course_account_closure`, `retry_course_account`, `set_provider_username`, `refresh_offering_usernames`.
  - `accounts.locks`: multi-table row-lock protocol enforcing `[PosixIdPool ->] ServiceProviderAccount -> OfferingUser` (`lock_offering_user_with_parents`).
  - `accounts.utils`: `create_offering_user`, `generate_username`, `get_or_create_provider_account`, `get_resource_users`, `get_resource_team_users`, `resolve_posix_uid`.
  - `accounts.service_accounts`: external service/course account lifecycle and username validation (`validate_account_username`).
  - `accounts.provider_accounts`: `account_offerings`, `preview_account_options`, `build_provider_glauth`.
  - `posix.services`: transactional pool and project-group commands owning provider/pool/group row locks: `build_pool_candidate`, `check_pool_allocated_values`, `create_pool`, `update_pool`, `adopt_project_group`, `set_project_group_gid`, `import_project_groups`.
  - `posix.ids` (`allocate`, `set_value`, `validate_pool`), `posix.project_groups` (`get_or_create_group`, `adoptable_projects`), `posix.maintenance` (`plan_collapse`, `apply_collapse`, `plan_repoint`, `apply_repoint`), `posix.glauth` (`build_glauth_tree`, `render_glauth_toml`).
  - `resource_projects.services`: transactional sub-project commands (`delete_resource_project`, `recover_resource_project`, `set_resource_project_backend_id`, `mark_resource_project_ok`, `mark_resource_project_erred`).
- **Upstream ports implemented**:
  - `accounts.policy.AccountsProviderAccountsPolicy` (answers `catalog.provider_accounts`).
  - `resource_projects.role_scope.ResourceProjectRoleScope` (answers `catalog.role_scopes`).
- **Composed viewset mixins**:
  - `accounts.views.ProviderOfferingAccountsMixin`, `accounts.views.ServiceProviderAccountsMixin`
  - `posix.views.ProviderOfferingPosixMixin`, `posix.views.ServiceProviderPosixMixin`, `posix.views.ProviderResourcePosixMixin`

## Subscribed events

- `waldur_core.permissions.signals.role_granted` / `role_revoked` -> `accounts.handlers.create_offering_users_when_project_role_granted`, `accounts.handlers.request_offering_user_deletion_when_project_access_lost`, `accounts.handlers.handle_user_role_revoked`: creates or schedules deletion of `OfferingUser` records as project access changes.
- `orders.events.ResourceProvisioned`, on commit (`accounts.handlers.create_offering_user_for_new_resource`), `Order` `post_save` (`accounts.handlers.create_offering_users_if_order_is_valid`, `posix.handlers.create_provider_project_group_on_order_approval`), and `Resource` `post_save` (`accounts.handlers.trigger_scim_sync_on_resource_ok`, `accounts.handlers.create_offering_users_when_resource_recovers`, `posix.handlers.create_provider_project_group_for_resource`).
- `catalog.events.OfferingPluginOptionsChanged`, in the transaction (`accounts.handlers.update_offering_user_username_after_offering_settings_change`: usernames follow a changed generation policy) and on commit (`accounts.handlers.create_offering_users_when_allowed`: accounts for an offering newly allowed to create them).
- `catalog.events.OfferingComplianceChecklistChanged`, in the transaction, -> `accounts.handlers.create_checklist_completions_for_existing_users`: queues the creation, removal or replacement of the offering users' checklist completions.
- `catalog.events.OfferingMoved` and `resources.events.ResourceMoved`, on commit, -> `posix.handlers.ensure_groups_on_offering_moved`, `posix.handlers.ensure_group_on_resource_moved`: reconcile `ServiceProviderProjectGroup` records once the move commits.
- `Project` / `Customer` `pre_delete` -> `accounts.handlers.close_service_accounts_on_project_deletion`, `accounts.handlers.close_course_accounts_after_project_removal`, `accounts.handlers.close_customer_service_accounts_on_customer_deletion`.
- `Resource` / `ResourceProject` `post_delete` -> `accounts.handlers.purge_offering_role_groups_on_scope_delete`; POSIX consumer `post_delete` -> `posix.handlers.release_posix_allocations_on_consumer_deletion`.

## Core invariants

- **One account per user per scope**: `(offering, user)` is unique on `OfferingUser` (with non-empty username uniqueness enforced when active), and `(service_provider, user)` / `(service_provider, username)` are unique on `ServiceProviderAccount` (`accounts.models`).
- **Shared provider account switches check username conflicts first**: switching an offering to shared provider accounts runs `accounts.policy.AccountsProviderAccountsPolicy` so conflicting per-offering usernames cannot silently collide.
- **POSIX IDs never collide within a pool**: `posix.ids.allocate` and `posix.ids.set_value` lock the `PosixIdPool` and enforce `(pool, namespace, value)` uniqueness within `[min_val, max_val]`; `posix.handlers.protect_pool_holding_project_group_gids` forbids deleting pools still backing project groups.
- **Live offering users cannot acknowledge deletion prematurely**: `accounts.views.refuse_deletion_ack_on_live_account` and `accounts.views.validate_offering_user_state_transition` enforce the `OfferingUser` state machine.
- **Resource termination cleans up sub-projects**: `resources.handlers.soft_delete_resource_projects_when_resource_is_terminated` soft-deletes `ResourceProject` rows when their parent `Resource` terminates.
