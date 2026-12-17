from enum import StrEnum
from typing import Literal


class RoleEnum(StrEnum):
    CUSTOMER_OWNER = "CUSTOMER.OWNER"
    CUSTOMER_SUPPORT = "CUSTOMER.SUPPORT"
    CUSTOMER_MANAGER = "CUSTOMER.MANAGER"
    CUSTOMER_READER = "CUSTOMER.READER"

    PROJECT_ADMIN = "PROJECT.ADMIN"
    PROJECT_MANAGER = "PROJECT.MANAGER"
    PROJECT_MEMBER = "PROJECT.MEMBER"
    # Retired duplicates of the three above, inactive in permissions.yaml and
    # no longer handed out; kept until existing deployments drop them.
    PROJECT_PRINCIPAL_INVESTIGATOR = "PROJECT.PRINCIPAL_INVESTIGATOR"
    PROJECT_CO_INVESTIGATOR = "PROJECT.CO_INVESTIGATOR"
    PROJECT_COLLABORATOR = "PROJECT.COLLABORATOR"

    OFFERING_MANAGER = "OFFERING.MANAGER"
    CALL_REVIEWER = "CALL.REVIEWER"
    CALL_MANAGER = "CALL.MANAGER"
    CALL_PANEL_MEMBER = "CALL.PANEL_MEMBER"
    # The two above for one round of a call whose team is per round.
    ROUND_REVIEWER = "ROUND.REVIEWER"
    ROUND_PANEL_MEMBER = "ROUND.PANEL_MEMBER"

    PROPOSAL_MEMBER = "PROPOSAL.MEMBER"
    PROPOSAL_MANAGER = "PROPOSAL.MANAGER"
    PROPOSAL_ADMIN = "PROPOSAL.ADMIN"

    INFOSYSTEM_MANAGER = "INFOSYSTEM.MANAGER"
    INFOSYSTEM_VIEWER = "INFOSYSTEM.VIEWER"
    # The account an external DR service runs as: it claims and reports the
    # infosystem's DR operations and does nothing else.
    INFOSYSTEM_DR_SERVICE = "INFOSYSTEM.DR_SERVICE"
    # Clears the approval and secret gates of the infosystem's recoveries.
    # Held only through this role, so every approver was named explicitly.
    INFOSYSTEM_DR_APPROVER = "INFOSYSTEM.DR_APPROVER"


# An offering's team member for call work only: the managers may hand the
# offering's part of a call step to its holders. Kept out of RoleEnum for the
# reason CUSTOMER.CALL_ORGANIZER is (the published role choices).
OFFERING_EVALUATOR = "OFFERING.EVALUATOR"


# Descriptions for every system role, keyed by role name. get_system_role()
# applies these when it creates a row, so a role first touched at runtime
# (rather than seeded by a migration) still has a human-readable label instead
# of falling back to the raw enum name in the UI. Kept in sync with
# permissions.yaml, which import_roles replays over these on every deployment;
# a test fails if the two drift in either direction.
ROLE_DESCRIPTIONS: dict[str, str] = {
    RoleEnum.CUSTOMER_OWNER: "Organization owner",
    RoleEnum.CUSTOMER_SUPPORT: "Organization support",
    RoleEnum.CUSTOMER_MANAGER: "Service provider manager",
    RoleEnum.CUSTOMER_READER: "Organization reader",
    RoleEnum.PROJECT_ADMIN: "Project administrator",
    RoleEnum.PROJECT_MANAGER: "Project manager",
    RoleEnum.PROJECT_MEMBER: "Project member",
    RoleEnum.PROJECT_PRINCIPAL_INVESTIGATOR: "Principal investigator",
    RoleEnum.PROJECT_CO_INVESTIGATOR: "Co-investigator",
    RoleEnum.PROJECT_COLLABORATOR: "Collaborator",
    RoleEnum.OFFERING_MANAGER: "Offering manager",
    RoleEnum.CALL_REVIEWER: "Call reviewer",
    RoleEnum.CALL_MANAGER: "Call manager",
    RoleEnum.CALL_PANEL_MEMBER: "Call panel member",
    RoleEnum.ROUND_REVIEWER: "Round reviewer",
    RoleEnum.ROUND_PANEL_MEMBER: "Round panel member",
    RoleEnum.PROPOSAL_MEMBER: "Proposal member",
    RoleEnum.PROPOSAL_MANAGER: "Proposal manager",
    RoleEnum.PROPOSAL_ADMIN: "Proposal administrator",
    RoleEnum.INFOSYSTEM_MANAGER: "Infosystem manager",
    RoleEnum.INFOSYSTEM_VIEWER: "Infosystem viewer",
    RoleEnum.INFOSYSTEM_DR_SERVICE: "DR service",
    RoleEnum.INFOSYSTEM_DR_APPROVER: "DR approver",
    # Declared in permissions.yaml but deliberately absent from RoleEnum:
    # adding a member there would extend the role choices published in the
    # OpenAPI schema, so it is keyed by name here instead.
    "CUSTOMER.CALL_ORGANIZER": "Organization call organizer",
    OFFERING_EVALUATOR: "Offering evaluator",
}


# Retired system roles -> the role that replaces them. A call document
# exported while they were in use still names them; importing it maps them
# to their replacements instead of dropping the mapping.
RETIRED_ROLE_REPLACEMENTS: dict[str, str] = {
    RoleEnum.PROJECT_PRINCIPAL_INVESTIGATOR: RoleEnum.PROJECT_MANAGER,
    RoleEnum.PROJECT_CO_INVESTIGATOR: RoleEnum.PROJECT_ADMIN,
    RoleEnum.PROJECT_COLLABORATOR: RoleEnum.PROJECT_MEMBER,
}


# System roles that act as another one: the template a role names is what
# get_users, has_user and the one-manager rule match it as, while its own
# permissions decide what its holders may do. Kept in sync with the template
# keys in permissions.yaml; a test fails if the two drift.
ROLE_TEMPLATES: dict[str, str] = {
    RoleEnum.PROJECT_PRINCIPAL_INVESTIGATOR: RoleEnum.PROJECT_MANAGER,
    RoleEnum.PROJECT_CO_INVESTIGATOR: RoleEnum.PROJECT_ADMIN,
    RoleEnum.PROJECT_COLLABORATOR: RoleEnum.PROJECT_MEMBER,
}


SYSTEM_CUSTOMER_ROLES = (
    RoleEnum.CUSTOMER_MANAGER,
    RoleEnum.CUSTOMER_OWNER,
    RoleEnum.CUSTOMER_SUPPORT,
)

SYSTEM_PROJECT_ROLES = (
    RoleEnum.PROJECT_ADMIN,
    RoleEnum.PROJECT_MANAGER,
    RoleEnum.PROJECT_MEMBER,
)


TYPE_MAP = {
    "customer": ("structure", "customer"),
    "service_provider": ("marketplace", "serviceprovider"),
    "call_organizer": ("proposal", "callmanagingorganisation"),
    "project": ("structure", "project"),
    "offering": ("marketplace", "offering"),
    "resource": ("marketplace", "resource"),
    "resource_project": ("marketplace", "resourceproject"),
    "call": ("proposal", "call"),
    "round": ("proposal", "round"),
    "proposal": ("proposal", "proposal"),
    "infosystem": ("infosystem", "infosystemenvironment"),
    "global": ("permissions", "globalrolescope"),
}

# Scope types an entity can be bound to: a personal access token's
# allowed_scopes, an event consumer's bindings, an invitation's target. The site
# scope is left out. Roles are granted on it (/api/global-user-roles/), but it
# is not an entity to bind a token or a queue to. Nor is a call's round: a
# token, a queue or an invitation is bound to its call.
BINDABLE_TYPE_MAP = {
    key: pair for key, pair in TYPE_MAP.items() if key not in ("global", "round")
}

# Inverse of TYPE_MAP — (app_label, model) → type key. Used by PAT
# serialization and the list-filter backend to map a ContentType back to
# its TYPE_KEYS string without rebuilding the dict on every call.
TYPE_KEY_BY_CT = {pair: key for key, pair in TYPE_MAP.items()}

TYPE_KEYS = Literal[
    "customer",
    "service_provider",
    "call_organizer",
    "project",
    "offering",
    "resource",
    "resource_project",
    "call",
    "round",
    "proposal",
    "infosystem",
    "global",
]


class PermissionEnum(StrEnum):
    REGISTER_SERVICE_PROVIDER = "SERVICE_PROVIDER.REGISTER"

    LIST_OFFERINGS = "OFFERING.LIST"
    CREATE_OFFERING = "OFFERING.CREATE"
    DELETE_OFFERING = "OFFERING.DELETE"
    UPDATE_OFFERING_THUMBNAIL = "OFFERING.UPDATE_THUMBNAIL"
    UPDATE_OFFERING = "OFFERING.UPDATE"
    UPDATE_OFFERING_ATTRIBUTES = "OFFERING.UPDATE_ATTRIBUTES"
    UPDATE_OFFERING_LOCATION = "OFFERING.UPDATE_LOCATION"
    UPDATE_OFFERING_DESCRIPTION = "OFFERING.UPDATE_DESCRIPTION"
    UPDATE_OFFERING_OPTIONS = "OFFERING.UPDATE_OPTIONS"
    UPDATE_OFFERING_INTEGRATION = "OFFERING.UPDATE_INTEGRATION"
    # Changing where a site agent connects or what it runs on its host: its role
    # backends, custom backends, event settings and the backend settings the
    # plugin catalogue marks sensitive. Held as well as UPDATE_INTEGRATION.
    UPDATE_OFFERING_AGENT_CONFIGURATION = "OFFERING.UPDATE_AGENT_CONFIGURATION"
    # Act as the offering's site agent: register its identity, services and
    # queues, and report what it ran. Narrower than OFFERING.UPDATE, so an
    # agent's token need not be able to edit the offering.
    MANAGE_OFFERING_AGENT = "OFFERING.MANAGE_AGENT"
    ADD_OFFERING_ENDPOINT = "OFFERING.ADD_ENDPOINT"
    UPDATE_OFFERING_ENDPOINT = "OFFERING.UPDATE_ENDPOINT"
    DELETE_OFFERING_ENDPOINT = "OFFERING.DELETE_ENDPOINT"
    UPDATE_OFFERING_COMPONENTS = "OFFERING.UPDATE_COMPONENTS"
    PAUSE_OFFERING = "OFFERING.PAUSE"
    UNPAUSE_OFFERING = "OFFERING.UNPAUSE"
    ARCHIVE_OFFERING = "OFFERING.ARCHIVE"
    DRY_RUN_OFFERING_SCRIPT = "OFFERING.DRY_RUN_SCRIPT"
    MANAGE_CAMPAIGN = "OFFERING.MANAGE_CAMPAIGN"
    MANAGE_OFFERING_USER_GROUP = "OFFERING.MANAGE_USER_GROUP"
    CREATE_OFFERING_PLAN = "OFFERING.CREATE_PLAN"
    UPDATE_OFFERING_PLAN = "OFFERING.UPDATE_PLAN"
    ARCHIVE_OFFERING_PLAN = "OFFERING.ARCHIVE_PLAN"
    CREATE_OFFERING_SCREENSHOT = "OFFERING.CREATE_SCREENSHOT"
    UPDATE_OFFERING_SCREENSHOT = "OFFERING.UPDATE_SCREENSHOT"
    DELETE_OFFERING_SCREENSHOT = "OFFERING.DELETE_SCREENSHOT"
    CREATE_OFFERING_USER = "OFFERING.CREATE_USER"
    UPDATE_OFFERING_USER = "OFFERING.UPDATE_USER"
    DELETE_OFFERING_USER = "OFFERING.DELETE_USER"
    MANAGE_OFFERING_USER_ROLE = "OFFERING.MANAGE_USER_ROLE"
    MANAGE_POSIX_ID_POOL = "POSIX_ID_POOL.MANAGE"

    CREATE_INFOSYSTEM = "INFOSYSTEM.CREATE"
    UPDATE_INFOSYSTEM = "INFOSYSTEM.UPDATE"
    DELETE_INFOSYSTEM = "INFOSYSTEM.DELETE"
    VIEW_INFOSYSTEM = "INFOSYSTEM.VIEW"
    # Start a backup or another DR operation, and abort one.
    REQUEST_DR_OPERATION = "INFOSYSTEM.REQUEST_DR_OPERATION"
    # What a DR service does: claim the operations meant for it, read their
    # commands and report on them.
    EXECUTE_DR_OPERATION = "INFOSYSTEM.EXECUTE_DR_OPERATION"
    # Approve a recovery at a gate, or confirm a secret its custodians hold.
    APPROVE_DR_GATE = "INFOSYSTEM.APPROVE_DR_GATE"
    CREATE_RESOURCE_ROBOT_ACCOUNT = "RESOURCE.CREATE_ROBOT_ACCOUNT"
    UPDATE_RESOURCE_ROBOT_ACCOUNT = "RESOURCE.UPDATE_ROBOT_ACCOUNT"
    DELETE_RESOURCE_ROBOT_ACCOUNT = "RESOURCE.DELETE_ROBOT_ACCOUNT"

    LIST_ORDERS = "ORDER.LIST"
    CREATE_ORDER = "ORDER.CREATE"
    APPROVE_PRIVATE_ORDER = "ORDER.APPROVE_PRIVATE"
    APPROVE_ORDER = "ORDER.APPROVE"
    REJECT_ORDER = "ORDER.REJECT"
    DESTROY_ORDER = "ORDER.DESTROY"
    CANCEL_ORDER = "ORDER.CANCEL"
    SET_CONSUMER_ORDER_INFO = "ORDER.SET_CONSUMER_INFO"

    LIST_RESOURCES = "RESOURCE.LIST"
    UPDATE_RESOURCE = "RESOURCE.UPDATE"
    TERMINATE_RESOURCE = "RESOURCE.TERMINATE"
    LIST_IMPORTABLE_RESOURCES = "RESOURCE.LIST_IMPORTABLE"
    SET_RESOURCE_END_DATE = "RESOURCE.SET_END_DATE"
    # Asking the provider for a change is a permission of its own: a role
    # without the direct one is not thereby offered the request.
    REQUEST_RESOURCE_END_DATE_CHANGE = "RESOURCE.REQUEST_END_DATE_CHANGE"
    REQUEST_RESOURCE_LIMITS_CHANGE = "RESOURCE.REQUEST_LIMITS_CHANGE"
    PULL_RESOURCE = "RESOURCE.PULL"
    SET_RESOURCE_USAGE = "RESOURCE.SET_USAGE"
    SWITCH_RESOURCE_PLAN = "RESOURCE.SET_PLAN"
    UPDATE_RESOURCE_LIMITS = "RESOURCE.SET_LIMITS"
    SET_RESOURCE_BACKEND_ID = "RESOURCE.SET_BACKEND_ID"
    # Granted to no role in permissions.yaml: a slug names the backend account
    # (SLURM account, namespace), so a wrong one points it at another
    # allocation. A deployment opts in per role via permissions-override.yaml.
    SET_RESOURCE_SLUG = "RESOURCE.SET_SLUG"
    SUBMIT_RESOURCE_REPORT = "RESOURCE.SUBMIT_REPORT"
    SET_RESOURCE_BACKEND_METADATA = "RESOURCE.SET_BACKEND_METADATA"
    MANAGE_RESOURCE_API_KEY = "RESOURCE.MANAGE_API_KEY"
    # The consumer side of a resource's API keys: request, edit, pause, resume,
    # rotate, retry and delete them. MANAGE_RESOURCE_API_KEY above is the
    # provider side, the site agent reporting what it did.
    MANAGE_RESOURCE_CONSUMER_API_KEY = "RESOURCE.MANAGE_CONSUMER_API_KEY"
    # Read the plaintext of a resource's unassigned API keys. An assigned key is
    # its assignee's alone, and needs no permission.
    REVEAL_RESOURCE_API_KEY = "RESOURCE.REVEAL_API_KEY"
    SET_RESOURCE_STATE = "RESOURCE.SET_STATE"
    UPDATE_RESOURCE_OPTIONS = "RESOURCE.UPDATE_OPTIONS"
    ACCEPT_BOOKING_REQUEST = "RESOURCE.ACCEPT_BOOKING_REQUEST"
    REJECT_BOOKING_REQUEST = "RESOURCE.REJECT_BOOKING_REQUEST"
    MANAGE_RESOURCE_USERS = "RESOURCE.MANAGE_USERS"
    CREATE_RESOURCE_PERMISSION = "RESOURCE.CREATE_PERMISSION"
    UPDATE_RESOURCE_PERMISSION = "RESOURCE.UPDATE_PERMISSION"
    DELETE_RESOURCE_PERMISSION = "RESOURCE.DELETE_PERMISSION"
    CREATE_RESOURCE_PROJECT_PERMISSION = "RESOURCE_PROJECT.CREATE_PERMISSION"
    UPDATE_RESOURCE_PROJECT_PERMISSION = "RESOURCE_PROJECT.UPDATE_PERMISSION"
    DELETE_RESOURCE_PROJECT_PERMISSION = "RESOURCE_PROJECT.DELETE_PERMISSION"
    RESOURCE_CONSUMPTION_LIMITATION = "RESOURCE.CONSUMPTION_LIMITATION"
    MANAGE_OFFERING_BACKEND_RESOURCES = "OFFERING.MANAGE_BACKEND_RESOURCES"

    GET_SERVICE_PROVIDER_API_SECRET_CODE = "SERVICE_PROVIDER.GET_API_SECRET_CODE"
    GENERATE_SERVICE_PROVIDER_API_SECRET_CODE = (
        "SERVICE_PROVIDER.GENERATE_API_SECRET_CODE"
    )
    LIST_SERVICE_PROVIDER_CUSTOMERS = "SERVICE_PROVIDER.LIST_CUSTOMERS"
    LIST_SERVICE_PROVIDER_CUSTOMER_PROJECTS = "SERVICE_PROVIDER.LIST_CUSTOMER_PROJECTS"
    LIST_SERVICE_PROVIDER_PROJECTS = "SERVICE_PROVIDER.LIST_PROJECTS"
    LIST_SERVICE_PROVIDER_PROJECT_PERMISSIONS = (
        "SERVICE_PROVIDER.LIST_PROJECT_PERMISSIONS"
    )
    LIST_SERVICE_PROVIDER_KEYS = "SERVICE_PROVIDER.LIST_KEYS"
    LIST_SERVICE_PROVIDER_USERS = "SERVICE_PROVIDER.LIST_USERS"
    LIST_SERVICE_PROVIDER_USER_CUSTOMERS = "SERVICE_PROVIDER.LIST_USER_CUSTOMERS"
    LIST_SERVICE_PROVIDER_SERVICE_ACCOUNTS = "SERVICE_PROVIDER.LIST_SERVICE_ACCOUNTS"
    LIST_SERVICE_PROVIDER_COURSE_ACCOUNTS = "SERVICE_PROVIDER.LIST_COURSE_ACCOUNTS"
    SET_SERVICE_PROVIDER_OFFERINGS_USERNAME = "SERVICE_PROVIDER.SET_OFFERINGS_USERNAME"
    GET_SERVICE_PROVIDER_STATISTICS = "SERVICE_PROVIDER.GET_STATISTICS"
    GET_SERVICE_PROVIDER_REVENUE = "SERVICE_PROVIDER.GET_REVENUE"
    GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_CUSTOMERS = (
        "SERVICE_PROVIDER.GET_ROBOT_ACCOUNT_CUSTOMERS"
    )
    GET_SERVICE_PROVIDER_ROBOT_ACCOUNT_PROJECTS = (
        "SERVICE_PROVIDER.GET_ROBOT_ACCOUNT_PROJECTS"
    )
    MANAGE_MAINTENANCE_ANNOUNCEMENT = "SERVICE_PROVIDER.MANAGE_MAINTENANCE_ANNOUNCEMENT"

    CREATE_MATRIX_ROOM = "MATRIX_ROOM.CREATE"

    # Held on the offering a push names, its organization or its service provider.
    PUSH_SOFTWARE_CATALOG = "SOFTWARE_CATALOG.PUSH"

    CREATE_PROJECT_PERMISSION = "PROJECT.CREATE_PERMISSION"
    CREATE_CUSTOMER_PERMISSION = "CUSTOMER.CREATE_PERMISSION"
    CREATE_OFFERING_PERMISSION = "OFFERING.CREATE_PERMISSION"
    CREATE_CALL_PERMISSION = "CALL.CREATE_PERMISSION"
    CREATE_INFOSYSTEM_PERMISSION = "INFOSYSTEM.CREATE_PERMISSION"
    MANAGE_PROPOSAL = "PROPOSAL.MANAGE"
    UPDATE_PROPOSAL = "PROPOSAL.UPDATE"
    MANAGE_PROPOSAL_REVIEW = "PROPOSAL.MANAGE_REVIEW"

    UPDATE_PROJECT_PERMISSION = "PROJECT.UPDATE_PERMISSION"
    UPDATE_CUSTOMER_PERMISSION = "CUSTOMER.UPDATE_PERMISSION"
    UPDATE_OFFERING_PERMISSION = "OFFERING.UPDATE_PERMISSION"
    UPDATE_CALL_PERMISSION = "CALL.UPDATE_PERMISSION"
    UPDATE_INFOSYSTEM_PERMISSION = "INFOSYSTEM.UPDATE_PERMISSION"
    UPDATE_PROPOSAL_PERMISSION = "PROPOSAL.UPDATE_PERMISSION"

    DELETE_PROJECT_PERMISSION = "PROJECT.DELETE_PERMISSION"
    DELETE_CUSTOMER_PERMISSION = "CUSTOMER.DELETE_PERMISSION"
    DELETE_OFFERING_PERMISSION = "OFFERING.DELETE_PERMISSION"
    DELETE_CALL_PERMISSION = "CALL.DELETE_PERMISSION"
    DELETE_INFOSYSTEM_PERMISSION = "INFOSYSTEM.DELETE_PERMISSION"
    DELETE_PROPOSAL_PERMISSION = "PROPOSAL.DELETE_PERMISSION"

    CREATE_LEXIS_LINK = "LEXIS_LINK.CREATE"
    DELETE_LEXIS_LINK = "LEXIS_LINK.DELETE"

    LIST_PROJECTS = "PROJECT.LIST"
    CREATE_PROJECT = "PROJECT.CREATE"
    DELETE_PROJECT = "PROJECT.DELETE"
    UPDATE_PROJECT = "PROJECT.UPDATE"
    SET_PROJECT_END_DATE = "PROJECT.SET_END_DATE"
    REQUEST_PROJECT_END_DATE_CHANGE = "PROJECT.REQUEST_END_DATE_CHANGE"
    UPDATE_PROJECT_METADATA = "PROJECT.UPDATE_METADATA"
    # Granted to no role, like SET_RESOURCE_SLUG.
    SET_PROJECT_SLUG = "PROJECT.SET_SLUG"

    REVIEW_PROJECT_MEMBERSHIP = "PROJECT.REVIEW_MEMBERSHIP"

    UPDATE_CUSTOMER = "CUSTOMER.UPDATE"
    CUSTOMER_CONTACT_UPDATE = "CUSTOMER.CONTACT_UPDATE"

    LIST_CUSTOMER_USERS = "CUSTOMER.LIST_USERS"

    LIST_INVOICES = "INVOICE.LIST"

    # Team visibility (list_users). A customer-scoped role needs
    # VIEW_CUSTOMER_TEAM and a project-scoped role needs VIEW_PROJECT_TEAM
    # before its holder may enumerate the organization's or project's members.
    VIEW_CUSTOMER_TEAM = "CUSTOMER.VIEW_TEAM"
    VIEW_PROJECT_TEAM = "PROJECT.VIEW_TEAM"

    # Accounting visibility (invoices, payments, payment profiles, credits).
    # HomePort gates its Accounting pages on it rather than on the owner role,
    # so a role that copies the owner minus ORDER.* still sees them. The API
    # does not enforce it yet: those reads are open to any organization role.
    VIEW_CUSTOMER_ACCOUNTING = "CUSTOMER.VIEW_ACCOUNTING"

    # Reporting visibility (the organization-scoped reports under Reporting).
    # HomePort gates the menu and routes on it, together with the
    # customer.show_organisation_reporting feature. The API does not enforce
    # it: the report endpoints return what the role's list permissions allow.
    VIEW_CUSTOMER_REPORTING = "CUSTOMER.VIEW_REPORTING"

    ACCEPT_REQUESTED_OFFERING = "OFFERING.ACCEPT_CALL_REQUEST"
    APPROVE_AND_REJECT_PROPOSALS = "CALL.APPROVE_AND_REJECT_PROPOSALS"
    CLOSE_ROUNDS = "CALL.CLOSE_ROUNDS"

    CREATE_ACCESS_SUBNET = "ACCESS_SUBNET.CREATE"
    UPDATE_ACCESS_SUBNET = "ACCESS_SUBNET.UPDATE"
    DELETE_ACCESS_SUBNET = "ACCESS_SUBNET.DELETE"

    CREATE_OFFERING_ACCESS_SUBNET = "OFFERING_ACCESS_SUBNET.CREATE"
    UPDATE_OFFERING_ACCESS_SUBNET = "OFFERING_ACCESS_SUBNET.UPDATE"
    DELETE_OFFERING_ACCESS_SUBNET = "OFFERING_ACCESS_SUBNET.DELETE"

    UPDATE_OFFERING_USER_RESTRICTION = "OFFERINGUSER.UPDATE_RESTRICTION"

    LIST_INVITATIONS = "INVITATION.LIST"
    LIST_CUSTOMER_PERMISSION_REVIEWS = "CUSTOMER.LIST_PERMISSION_REVIEWS"

    LIST_CALLS = "CALL.LIST"
    VIEW_CALL_RESULTS = "CALL.VIEW_RESULTS"
    CREATE_CALL = "CALL.CREATE"
    UPDATE_CALL = "CALL.UPDATE"
    # Read who holds which position on a call: role grants, panel chairs and
    # members, evaluator roles on its proposals and expert contracts.
    VIEW_CALL_PEOPLE = "CALL.VIEW_PEOPLE"

    LIST_ROUNDS = "ROUND.LIST"
    LIST_PROPOSALS = "PROPOSAL.LIST"
    # What a call's panel members and reviewers are for. Held on a call, or on
    # one of its rounds when the call's team is per round.
    EVALUATE_PROPOSALS = "PROPOSAL.EVALUATE"
    REVIEW_PROPOSALS = "PROPOSAL.REVIEW"

    MANAGE_SERVICE_ACCOUNT = "SERVICE_ACCOUNT.MANAGE"

    MANAGE_COURSE_ACCOUNT = "PROJECT.COURSE_ACCOUNT_MANAGE"

    SERVICE_PROVIDER_OPENSTACK_IMAGE_MANAGEMENT = (
        "SERVICE_PROVIDER.OPENSTACK_IMAGE_MANAGEMENT"
    )

    # OpenStack Instance permissions
    HAS_OPENSTACK_INSTANCE_CONSOLE_ACCESS = "OPENSTACK_INSTANCE.CONSOLE_ACCESS"
    CAN_MANAGE_OPENSTACK_INSTANCE_POWER = "OPENSTACK_INSTANCE.MANAGE_POWER"
    CAN_MANAGE_OPENSTACK_INSTANCE = "OPENSTACK_INSTANCE.MANAGE"

    # OpenStack Router permissions
    CAN_MANAGE_OPENSTACK_ROUTER_GATEWAY = "OPENSTACK_ROUTER.MANAGE_GATEWAY"

    # Staff/support access scopes for PATs
    STAFF_ACCESS = "STAFF.ACCESS"
    SUPPORT_ACCESS = "SUPPORT.ACCESS"


CREATE_PERMISSIONS = {
    "customer": PermissionEnum.CREATE_CUSTOMER_PERMISSION,
    "project": PermissionEnum.CREATE_PROJECT_PERMISSION,
    "offering": PermissionEnum.CREATE_OFFERING_PERMISSION,
    "call": PermissionEnum.CREATE_CALL_PERMISSION,
    # A round's team is the call's to run.
    "round": PermissionEnum.CREATE_CALL_PERMISSION,
    "proposal": PermissionEnum.MANAGE_PROPOSAL,
    # Keyed by model_name (see get_create_permission); CallManagingOrganisation's
    # model_name is "callmanagingorganisation", not the scope-type alias
    # "call_organizer", so the alias key never resolved and granting the
    # organizer role 403'd for everyone but staff.
    "callmanagingorganisation": PermissionEnum.CREATE_CALL_PERMISSION,
    "service_provider": PermissionEnum.CREATE_CUSTOMER_PERMISSION,
    "resource": PermissionEnum.CREATE_RESOURCE_PERMISSION,
    "resourceproject": PermissionEnum.CREATE_RESOURCE_PROJECT_PERMISSION,
    "infosystem": PermissionEnum.CREATE_INFOSYSTEM_PERMISSION,
    # Looked up by model name too (utils.get_create_permission).
    "infosystemenvironment": PermissionEnum.CREATE_INFOSYSTEM_PERMISSION,
}


UPDATE_PERMISSIONS = {
    "customer": PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
    "project": PermissionEnum.UPDATE_PROJECT_PERMISSION,
    "offering": PermissionEnum.UPDATE_OFFERING_PERMISSION,
    "call": PermissionEnum.UPDATE_CALL_PERMISSION,
    "round": PermissionEnum.UPDATE_CALL_PERMISSION,
    "proposal": PermissionEnum.UPDATE_PROPOSAL_PERMISSION,
    "callmanagingorganisation": PermissionEnum.UPDATE_CALL_PERMISSION,
    "service_provider": PermissionEnum.UPDATE_CUSTOMER_PERMISSION,
    "resource": PermissionEnum.UPDATE_RESOURCE_PERMISSION,
    "resourceproject": PermissionEnum.UPDATE_RESOURCE_PROJECT_PERMISSION,
    "infosystem": PermissionEnum.UPDATE_INFOSYSTEM_PERMISSION,
    # Looked up by model name too (utils.get_update_permission).
    "infosystemenvironment": PermissionEnum.UPDATE_INFOSYSTEM_PERMISSION,
}


DELETE_PERMISSIONS = {
    "customer": PermissionEnum.DELETE_CUSTOMER_PERMISSION,
    "project": PermissionEnum.DELETE_PROJECT_PERMISSION,
    "offering": PermissionEnum.DELETE_OFFERING_PERMISSION,
    "call": PermissionEnum.DELETE_CALL_PERMISSION,
    "round": PermissionEnum.DELETE_CALL_PERMISSION,
    "proposal": PermissionEnum.DELETE_PROPOSAL_PERMISSION,
    "callmanagingorganisation": PermissionEnum.DELETE_CALL_PERMISSION,
    "service_provider": PermissionEnum.DELETE_CUSTOMER_PERMISSION,
    "resource": PermissionEnum.DELETE_RESOURCE_PERMISSION,
    "resourceproject": PermissionEnum.DELETE_RESOURCE_PROJECT_PERMISSION,
    "infosystem": PermissionEnum.DELETE_INFOSYSTEM_PERMISSION,
    # Looked up by model name too (utils.get_delete_permission).
    "infosystemenvironment": PermissionEnum.DELETE_INFOSYSTEM_PERMISSION,
}

# The same trap for ServiceProvider: its model_name is "serviceprovider", so
# the "service_provider" key alone left its team to staff (#986). The alias
# stays for readers keyed by scope type (the frontend PermissionMap, which
# print_permission_enums.py folds back into one key, and
# GLOBAL_DENIED_PERMISSIONS below); the model-name key is derived from it so
# that the two cannot drift apart.
for _permission_map in (CREATE_PERMISSIONS, UPDATE_PERMISSIONS, DELETE_PERMISSIONS):
    _permission_map["serviceprovider"] = _permission_map["service_provider"]
del _permission_map

# Permissions a site-wide (global) role may not use: managing an
# organization's or a service provider's team. Held on every object, they let
# the holder make themselves owner of any organization, which no
# narrower-than-staff role may do. Team management below the organization
# (project, offering, resource, call, proposal) stays grantable, so a support
# desk can invite people into any project. The other powers #762 keeps from
# this scope (toggling is_staff, impersonation, site settings, deleting an
# organization) are staff checks, not permissions, so no role can carry them.
GLOBAL_DENIED_PERMISSIONS = frozenset(
    permission_map[scope]
    for permission_map in (CREATE_PERMISSIONS, UPDATE_PERMISSIONS, DELETE_PERMISSIONS)
    for scope in ("customer", "service_provider")
)


# Permission a role must carry for its holder to see the team, keyed by the
# (app_label, model) of the scope the role is held on. See
# _user_can_view_scope_team in permissions/views.py.
TEAM_VIEW_PERMISSIONS: dict[tuple[str, str], PermissionEnum] = {
    TYPE_MAP["customer"]: PermissionEnum.VIEW_CUSTOMER_TEAM,
    TYPE_MAP["project"]: PermissionEnum.VIEW_PROJECT_TEAM,
}


# Permissions that say what a system role is for, so that code can tell its
# holders apart by permission rather than by role name. permissions.yaml grants
# them; tests create system roles bare and mirror this map (conftest.py).
ROLE_DEFINING_PERMISSIONS: dict[str, tuple[PermissionEnum, ...]] = {
    RoleEnum.CALL_PANEL_MEMBER: (PermissionEnum.EVALUATE_PROPOSALS,),
    RoleEnum.CALL_REVIEWER: (PermissionEnum.REVIEW_PROPOSALS,),
    RoleEnum.ROUND_PANEL_MEMBER: (PermissionEnum.EVALUATE_PROPOSALS,),
    RoleEnum.ROUND_REVIEWER: (PermissionEnum.REVIEW_PROPOSALS,),
}


# Canonical scope of every system role this release defines, mirroring the
# content types passed to Role.objects.get_system_role in fixtures.py. Note
# CUSTOMER.MANAGER lives on ServiceProvider, not Customer.
SYSTEM_ROLE_SCOPES: dict[str, tuple[str, str]] = {
    RoleEnum.CUSTOMER_OWNER: TYPE_MAP["customer"],
    RoleEnum.CUSTOMER_SUPPORT: TYPE_MAP["customer"],
    RoleEnum.CUSTOMER_READER: TYPE_MAP["customer"],
    RoleEnum.CUSTOMER_MANAGER: TYPE_MAP["service_provider"],
    RoleEnum.PROJECT_ADMIN: TYPE_MAP["project"],
    RoleEnum.PROJECT_MANAGER: TYPE_MAP["project"],
    RoleEnum.PROJECT_MEMBER: TYPE_MAP["project"],
    RoleEnum.PROJECT_PRINCIPAL_INVESTIGATOR: TYPE_MAP["project"],
    RoleEnum.PROJECT_CO_INVESTIGATOR: TYPE_MAP["project"],
    RoleEnum.PROJECT_COLLABORATOR: TYPE_MAP["project"],
    RoleEnum.OFFERING_MANAGER: TYPE_MAP["offering"],
    RoleEnum.CALL_REVIEWER: TYPE_MAP["call"],
    RoleEnum.CALL_MANAGER: TYPE_MAP["call"],
    RoleEnum.CALL_PANEL_MEMBER: TYPE_MAP["call"],
    RoleEnum.ROUND_REVIEWER: TYPE_MAP["round"],
    RoleEnum.ROUND_PANEL_MEMBER: TYPE_MAP["round"],
    RoleEnum.PROPOSAL_MEMBER: TYPE_MAP["proposal"],
    RoleEnum.PROPOSAL_MANAGER: TYPE_MAP["proposal"],
    RoleEnum.PROPOSAL_ADMIN: TYPE_MAP["proposal"],
    RoleEnum.INFOSYSTEM_MANAGER: TYPE_MAP["infosystem"],
    RoleEnum.INFOSYSTEM_VIEWER: TYPE_MAP["infosystem"],
    RoleEnum.INFOSYSTEM_DR_SERVICE: TYPE_MAP["infosystem"],
    RoleEnum.INFOSYSTEM_DR_APPROVER: TYPE_MAP["infosystem"],
    # Shipped in permissions.yaml with a migration of its own, but never given
    # a RoleEnum member. Keyed by the name it is imported under, which is all
    # this table is looked up by.
    "CUSTOMER.CALL_ORGANIZER": TYPE_MAP["call_organizer"],
}


# Scope prefix a role name is expected to carry for each scope type. Only used
# to spot a name claiming a scope it does not have (PROJECT. on a customer
# role); a name with a prefix outside this table makes no scope claim.
SCOPE_NAME_PREFIXES: dict[str, str] = {
    "customer": "CUSTOMER",
    "service_provider": "SERVICE_PROVIDER",
    "project": "PROJECT",
    "offering": "OFFERING",
    "resource": "RESOURCE",
    "resource_project": "RESOURCE_PROJECT",
    "call_organizer": "CALL_ORGANIZER",
    "call": "CALL",
    "round": "ROUND",
    "proposal": "PROPOSAL",
    "infosystem": "INFOSYSTEM",
    "global": "GLOBAL",
}


# Scope types each scope type is nested under, ordered outward. A role granted
# on an ancestor governs the scopes below it, which is why a permission is
# meaningful on its target scope *and* on every ancestor of that target.
SCOPE_ANCESTORS: dict[str, tuple[str, ...]] = {
    "customer": (),
    "service_provider": ("customer",),
    "project": ("customer",),
    "offering": ("service_provider", "customer"),
    "resource": ("offering", "project", "service_provider", "customer"),
    "resource_project": (
        "resource",
        "offering",
        "project",
        "service_provider",
        "customer",
    ),
    "call_organizer": ("customer",),
    "call": ("call_organizer", "customer"),
    "round": ("call", "call_organizer", "customer"),
    "proposal": ("round", "call", "call_organizer", "customer"),
    "infosystem": ("project", "customer"),
}


# The scope type each permission category acts on, keyed by the part of the
# permission name before the dot. A role carrying a permission whose target is
# neither its own scope nor a scope below it can never exercise it. STAFF and
# SUPPORT are personal access token scopes and are inert on any role, hence the
# empty tuple.
PERMISSION_TARGET_SCOPES: dict[str, tuple[str, ...]] = {
    "ACCESS_SUBNET": ("customer",),
    "CALL": ("call",),
    "CUSTOMER": ("customer",),
    # Creating one acts on the organization; the rest on the infosystem.
    "INFOSYSTEM": ("infosystem", "customer"),
    "INVITATION": ("customer",),
    "LEXIS_LINK": ("customer",),
    "OFFERING": ("offering",),
    "OFFERINGUSER": ("offering",),
    "OFFERING_ACCESS_SUBNET": ("offering",),
    "OPENSTACK_INSTANCE": ("project",),
    "OPENSTACK_ROUTER": ("project",),
    "ORDER": ("project", "offering"),
    "POSIX_ID_POOL": ("customer", "service_provider"),
    "PROJECT": ("project",),
    "PROPOSAL": ("proposal",),
    "RESOURCE": ("resource",),
    "RESOURCE_PROJECT": ("resource_project",),
    "ROUND": ("call",),
    "SERVICE_ACCOUNT": ("project",),
    "SERVICE_PROVIDER": ("service_provider",),
    # A push names its offering, which links and owns the catalog.
    "SOFTWARE_CATALOG": ("offering",),
    "STAFF": (),
    "SUPPORT": (),
}


def get_permission_scope_types(permission: str) -> tuple[str, ...] | None:
    """Scope types on which ``permission`` can actually be exercised.

    Returns ``None`` when the permission category is unknown, so callers can
    stay silent rather than guess.

    ``global`` is added for every permission that has a target scope, so a
    site-wide role may carry it. ``has_permission`` then applies that grant
    to every object. STAFF and SUPPORT have no target, so they stay inert
    on a role.
    """
    category = permission.split(".")[0]
    targets = PERMISSION_TARGET_SCOPES.get(category)
    if targets is None:
        return None
    scopes: list[str] = []
    for target in targets:
        for scope in (target, *SCOPE_ANCESTORS.get(target, ())):
            if scope not in scopes:
                scopes.append(scope)
    if scopes:
        scopes.append("global")
    return tuple(scopes)


# Labels written by hand where the generated one is ambiguous. The role editor
# lists RESOURCE.MANAGE_CONSUMER_API_KEY next to RESOURCE.MANAGE_API_KEY, the
# provider side, and the generated "Manage consumer api key for resource" does
# not tell an admin which side it is.
PERMISSION_LABELS = {
    PermissionEnum.EVALUATE_PROPOSALS.value: (
        "Sit on the call's panel: read its submitted proposals and evaluate them"
    ),
    PermissionEnum.REVIEW_PROPOSALS.value: (
        "Join the call's reviewer pool and review the proposals assigned"
    ),
    PermissionEnum.UPDATE_OFFERING_AGENT_CONFIGURATION.value: (
        "Change where a site agent connects, what it runs and what access it grants"
    ),
    PermissionEnum.MANAGE_RESOURCE_CONSUMER_API_KEY.value: (
        "Manage API keys of resources used by the project or organization"
    ),
    PermissionEnum.REVEAL_RESOURCE_API_KEY.value: (
        "Reveal the shared API keys of resources used by the project or organization"
    ),
    PermissionEnum.MANAGE_OFFERING_AGENT.value: (
        "Run the offering's site agent: register it, read its configuration "
        "and report what it ran"
    ),
}


# A permission split out of broader ones later. When permissions-override.yaml
# drops a broader one and the role holds none of them any more, the narrower one
# goes too, so a drop list written before the split keeps its effect after an
# upgrade adds it.
NARROWER_PERMISSIONS = {
    PermissionEnum.CREATE_OFFERING.value: (PermissionEnum.MANAGE_OFFERING_AGENT.value,),
    PermissionEnum.UPDATE_OFFERING.value: (PermissionEnum.MANAGE_OFFERING_AGENT.value,),
}


def generate_permission_description():
    # Group permissions by category (based on prefix before the dot)
    categories = {}

    for perm in PermissionEnum:
        # Split the permission value to get category (e.g., "OFFERING" from "OFFERING.CREATE")
        parts = perm.value.split(".")
        if len(parts) != 2:
            continue  # Skip invalid format

        category, action = parts

        # Determine which category this permission belongs to
        display_category = categorize_permission(category, action)

        if display_category not in categories:
            categories[display_category] = []

        # Create a human-readable label
        label = PERMISSION_LABELS.get(perm.value) or create_readable_label(
            category, action
        )

        categories[display_category].append(
            {
                "label": label,
                "value": perm.value,
            }
        )

    # Create the PERMISSION_DESCRIPTION structure
    result = []
    for category, options in categories.items():
        # Check for duplicate labels and fix them
        label_counts = {}
        for option in options:
            label = option["label"]
            label_counts[label] = label_counts.get(label, 0) + 1

        # For any duplicate labels, modify them to include more context
        for i, option in enumerate(options):
            if label_counts[option["label"]] > 1:
                # Get the original category and action from the value
                orig_category, orig_action = option["value"].split(".")
                # Include the category name explicitly in the label
                options[i]["label"] = capitalize_first_word(
                    f"{option['label']} {orig_category.lower()}"
                )

        result.append(
            {"label": category, "options": sorted(options, key=lambda x: x["label"])}
        )

    return sorted(result, key=lambda x: x["label"])


def categorize_permission(category, action):
    """Map a permission category to a display category"""
    category_mapping = {
        "OFFERING": "Offering",
        "ORDER": "Order",
        "RESOURCE": "Team members"
        if "PERMISSION" in action
        else "Provider actions"
        if action
        in [
            "SET_USAGE",
            "SET_BACKEND_ID",
            "SUBMIT_REPORT",
            "SET_END_DATE",
            "SET_STATE",
            "SET_BACKEND_METADATA",
            "SET_SLUG",
            "CREATE_ROBOT_ACCOUNT",
            "UPDATE_ROBOT_ACCOUNT",
            "DELETE_ROBOT_ACCOUNT",
            "MANAGE_USERS",
        ]
        else "Customer actions for resources",
        "SERVICE_PROVIDER": "Provider actions",
        "INVITATION": "Team members",
        "CUSTOMER": "Team members" if "PERMISSION" in action else "Customer",
        "PROJECT": "Team members" if "PERMISSION" in action else "Project",
        "CALL": "Call management",
        "ROUND": "Call management",
        "PROPOSAL": "Call management",
        "SERVICE_ACCOUNT": "Provider actions",
        "LEXIS_LINK": "Other",
        "ACCESS_SUBNET": "Other",
        "OFFERING_ACCESS_SUBNET": "Offering",
        "OFFERINGUSER": "Offering",
        "OPENSTACK_INSTANCE": "Openstack",
        "OPENSTACK_ROUTER": "Openstack",
        "RESOURCE_PROJECT": "Team members",
        "SOFTWARE_CATALOG": "Software catalog",
        "INFOSYSTEM": "Team members" if "PERMISSION" in action else "Infosystem",
    }

    return category_mapping.get(category, category.capitalize())


def create_readable_label(category, action):
    """Create a readable label for a permission with only first word capitalized"""
    # Replace underscores with spaces
    words = action.replace("_", " ").lower().split()

    # If action is just a single word (like "CREATE"), include the category name
    if len(words) == 1:
        readable_category = category.lower().replace("_", " ")
        return capitalize_first_word(f"{words[0]} {readable_category}")

    # Special case transformations
    if category == "SERVICE_PROVIDER":
        # Transform "SERVICE_PROVIDER.GET_REVENUE" to "View provider revenue"
        if action.startswith("GET_"):
            return capitalize_first_word(f"View {action[4:].lower().replace('_', ' ')}")
        elif action.startswith("LIST_"):
            return capitalize_first_word(f"List {action[5:].lower().replace('_', ' ')}")
        elif action.startswith("SET_"):
            return capitalize_first_word(
                f"Manage {action[4:].lower().replace('_', ' ')}"
            )
        elif action.startswith("GENERATE_"):
            return capitalize_first_word(
                f"Generate {action[9:].lower().replace('_', ' ')}"
            )
        else:
            # Default format for other service provider actions
            return capitalize_first_word(
                f"{action.lower().replace('_', ' ')} for service provider"
            )

    # Handle the common cases
    if action.startswith("CREATE_"):
        prefix = "Create"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("UPDATE_"):
        prefix = "Update"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("DELETE_"):
        prefix = "Delete"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("LIST_"):
        prefix = "List"
        object_name = action[5:].lower().replace("_", " ")
    elif action.startswith("MANAGE_"):
        prefix = "Manage"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("GET_"):
        prefix = "View"
        object_name = action[4:].lower().replace("_", " ")
    elif action.startswith("SET_"):
        prefix = "Set"
        object_name = action[4:].lower().replace("_", " ")
    elif action.startswith("ACCEPT_"):
        prefix = "Accept"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("REJECT_"):
        prefix = "Reject"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("APPROVE_"):
        prefix = "Approve"
        object_name = action[8:].lower().replace("_", " ")
    elif action.startswith("CANCEL_"):
        prefix = "Cancel"
        object_name = action[7:].lower().replace("_", " ")
    elif action.startswith("CLOSE_"):
        prefix = "Close"
        object_name = action[6:].lower().replace("_", " ")
    elif action.startswith("TERMINATE_"):
        prefix = "Terminate"
        object_name = action[10:].lower().replace("_", " ")
    elif action == "CREATE" or action == "UPDATE" or action == "DELETE":
        # For single-word verbs, include the category
        return capitalize_first_word(f"{action.lower()} {category.lower()}")
    else:
        # For cases that don't follow the common patterns
        if len(words) == 1:  # If it's just a single action word
            return capitalize_first_word(f"{words[0]} {category.lower()}")
        return capitalize_first_word(" ".join(words))

    # If the object name is empty after removing the prefix, include the category name
    if not object_name.strip():
        object_name = category.lower().replace("_", " ")

    # Determine if we need to include the category name
    if category.lower() not in object_name.lower() and category not in [
        "CUSTOMER",
        "PROJECT",
        "OFFERING",
        "CALL",
        "PROPOSAL",
    ]:
        category_name = category.lower().replace("_", " ")
        if "robot" in object_name and "account" in object_name:
            return capitalize_first_word(f"{prefix} robot account")
        else:
            return capitalize_first_word(f"{prefix} {object_name} for {category_name}")

    # Special handlers for common terms
    if "robot account" in object_name:
        return capitalize_first_word(f"{prefix} robot account")

    return capitalize_first_word(f"{prefix} {object_name}")


def capitalize_first_word(text):
    """Capitalize only the first word in a string"""
    if not text:
        return text
    first_letter = text[0].upper()
    rest_of_text = text[1:]
    return first_letter + rest_of_text


# Example usage
PERMISSION_DESCRIPTION = generate_permission_description()
