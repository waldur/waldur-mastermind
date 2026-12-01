from waldur_mastermind.chat import deployment_profile
from waldur_mastermind.chat import hooks as chat_hooks
from waldur_mastermind.chat.docs import corpus as docs_corpus
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.enums import ToolName
from waldur_mastermind.chat.tools.registry import tool_registry

# Tools grouped by category — mirrors the subfolder layout under tools/.
# Per-role sets below compose these lists instead of repeating tool names.

_VM_TOOLS: list[ToolName] = [
    ToolName.CREATE_VM,
    ToolName.PLAN_VM,
    ToolName.DISPLAY_USER_RESOURCES,
]

_HPC_TOOLS: list[ToolName] = [
    ToolName.LIST_HPC_ALLOCATIONS,
    ToolName.GET_HPC_CLUSTER_STATUS,
    ToolName.FIND_HPC_SOFTWARE,
    ToolName.PLAN_HPC_JOB,
    ToolName.SUBMIT_HPC_JOB,
    ToolName.LIST_HPC_JOBS,
    ToolName.GET_HPC_JOB,
    ToolName.CANCEL_HPC_JOB,
    ToolName.GET_HPC_ALLOCATION_USAGE,
    ToolName.GET_HPC_JOB_STATS,
    ToolName.GET_HPC_CLUSTER_LOAD,
    ToolName.PLOT_HPC_OUTPUT,
]

_ACCOUNT_TOOLS: list[ToolName] = [
    ToolName.LIST_ORGANIZATIONS,
    ToolName.LIST_PROJECTS,
    ToolName.GET_PROJECT_RESOURCES,
    ToolName.GET_PROJECT_QUOTA,
    ToolName.GET_RESOURCE_USAGE,
    ToolName.EXPLAIN_PROJECT_CREDIT_BALANCE,
    ToolName.LIST_OVERDRAWN_PROJECTS,
    ToolName.EXPLAIN_RESOURCE_PAUSED_REASON,
    ToolName.EXPLAIN_INVOICE_COMPENSATIONS,
    ToolName.EXPLAIN_ACCESS,
    ToolName.GET_CUSTOMER_CREDIT_OVERVIEW,
    ToolName.FORECAST_ALLOCATION,
    ToolName.GET_RESOURCE,
    ToolName.GET_PROJECT,
    ToolName.LIST_ORDERS,
    ToolName.GET_ORDER,
    ToolName.EXPLAIN_ORDER_FAILURE,
    ToolName.DIAGNOSE_RESOURCE,
    ToolName.LIST_MY_PENDING_ACTIONS,
    ToolName.LIST_INVOICES,
    ToolName.CHART_COSTS,
    ToolName.LIST_USER_FOOTPRINT,
]

_MARKETPLACE_TOOLS: list[ToolName] = [
    ToolName.SEARCH_OFFERINGS,
    ToolName.GET_OFFERING,
    ToolName.LIST_CATEGORIES,
    ToolName.COMPARE_OFFERINGS,
]

# Dry runs of orders. They need a signed-in caller, so unlike the other
# marketplace tools they are not in the anonymous set.
_ORDER_PREVIEW_TOOLS: list[ToolName] = [
    ToolName.PREPARE_ORDER,
    ToolName.PREPARE_PLAN_CHANGE,
    ToolName.PREPARE_TERMINATION,
]

_PROPOSALS_RESEARCHER_TOOLS: list[ToolName] = [
    ToolName.FIND_MATCHING_CALLS,
    ToolName.LIST_CALLS,
    ToolName.LIST_PROPOSALS,
    ToolName.GUIDE_PROPOSAL,
    ToolName.PROPOSAL_OVERVIEW,
]

# Reviewer tools split into two sub-groups: shared (any role assigned as a
# reviewer) and staff-only (call-management analytics).
_PROPOSALS_REVIEWER_TOOLS: list[ToolName] = [
    ToolName.REVIEW_WORKLOAD,
    ToolName.REVIEW_ASSISTANT,
]

_PROPOSALS_REVIEWER_STAFF_ONLY_TOOLS: list[ToolName] = [
    ToolName.CALL_INSIGHTS,
]

_DOCS_TOOLS: list[ToolName] = [ToolName.SEARCH_DOCS]

# Tools that show prices, left out where the portal conceals them.
_PRICE_TOOLS: list[ToolName] = [ToolName.CHART_COSTS]
_PRICES_SHOWN = "!feature:marketplace.conceal_prices"

# Meta-tools — always available regardless of role. ``search_tools`` only
# returns specs for tools the user is already permitted to use; ``ask_user``
# is purely client-facing (collects user input) and grants no privileged
# data access.
_META_TOOLS: list[ToolName] = [ToolName.SEARCH_TOOLS, ToolName.ASK_USER]


STAFF_TOOLS: list[ToolName] = [
    *_VM_TOOLS,
    *_HPC_TOOLS,
    *_ACCOUNT_TOOLS,
    ToolName.GET_USER_OVERVIEW,
    *_MARKETPLACE_TOOLS,
    *_ORDER_PREVIEW_TOOLS,
    *_PROPOSALS_RESEARCHER_TOOLS,
    *_PROPOSALS_REVIEWER_TOOLS,
    *_PROPOSALS_REVIEWER_STAFF_ONLY_TOOLS,
    *_DOCS_TOOLS,
    *_META_TOOLS,
]

SUPPORT_TOOLS: list[ToolName] = [
    *_VM_TOOLS,
    *_HPC_TOOLS,
    *_ACCOUNT_TOOLS,
    ToolName.GET_USER_OVERVIEW,
    *_MARKETPLACE_TOOLS,
    *_ORDER_PREVIEW_TOOLS,
    *_PROPOSALS_RESEARCHER_TOOLS,
    *_PROPOSALS_REVIEWER_TOOLS,
    *_DOCS_TOOLS,
    *_META_TOOLS,
]

END_USER_TOOLS: list[ToolName] = [
    *_VM_TOOLS,
    *_HPC_TOOLS,
    *_ACCOUNT_TOOLS,
    *_MARKETPLACE_TOOLS,
    *_ORDER_PREVIEW_TOOLS,
    *_PROPOSALS_RESEARCHER_TOOLS,
    *_PROPOSALS_REVIEWER_TOOLS,
    *_DOCS_TOOLS,
    *_META_TOOLS,
]

# Anonymous users (the public marketplace-discovery endpoint) get a fixed,
# read-only surface: marketplace browsing tools plus ``ask_user`` for
# clarifying questions. NO ``search_tools`` — anonymous flow uses a fixed
# tool set surfaced up-front rather than the lazy meta-tool loading the
# authenticated path uses, so the system prompt doesn't even need to
# mention ``search_tools`` exists.
ANONYMOUS_TOOLS: list[ToolName] = [
    *_MARKETPLACE_TOOLS,
    ToolName.ASK_USER,
]


# Tools that act as the user on an HPC cluster with their identity provider
# token. No permission scopes them down, so a delegated caller (a personal
# access token, an identity provider token or impersonation, see
# ``is_delegated``) does not get them.
_OWN_SIGN_IN_TOOLS = frozenset(_HPC_TOOLS)


def get_tool_set_for_user(user, delegated=False) -> list[ToolName]:
    """Return the tool list permitted for ``user``'s role.

    ``None`` and AnonymousUser both map to ``ANONYMOUS_TOOLS`` — the
    marketplace-discovery surface. Authenticated callers split by role:
    staff / support / end-user. The HPC tools are left out where staff
    have allowed no FirecREST or cluster monitor endpoint, since no
    allocation can then be reached, and ``search_docs`` where the image
    has no documentation corpus loaded.

    Always returns a non-empty list — never ``None`` — so callers can
    treat the result as "the authoritative permitted set" without
    None-guards.
    """
    if user is None or getattr(user, "is_anonymous", False):
        return ANONYMOUS_TOOLS
    if user.is_staff:
        tools = STAFF_TOOLS
    elif user.is_support:
        tools = SUPPORT_TOOLS
    else:
        tools = END_USER_TOOLS
    # The HPC tools act as the user's own sign-in, and need an endpoint.
    if delegated or not chat_hooks.is_hpc_configured():
        tools = [tool for tool in tools if tool not in _OWN_SIGN_IN_TOOLS]
    # No documentation corpus is loaded, or staff turned the bundled
    # documentation off (DOCS_SEARCH_ENABLED).
    if not docs_corpus.search_enabled():
        tools = [tool for tool in tools if tool not in _DOCS_TOOLS]
    # The portal conceals prices (marketplace.conceal_prices).
    if not _prices_shown():
        tools = [tool for tool in tools if tool not in _PRICE_TOOLS]
    return tools


def get_tool_set_for_access(access: AccessContext, delegated=False) -> list[ToolName]:
    """The caller's tool set, without the tools its access token lacks the
    permissions for.

    What the executor runs, what the model is offered, the prompt's catalog and
    the suggestions all come from here, so they cannot disagree.
    """
    tools = get_tool_set_for_user(access.user, delegated)
    if access.pat is None:
        return tools
    definitions = tool_registry.definitions
    return [
        tool
        for tool in tools
        if tool not in definitions or access.allows(definitions[tool])
    ]


def prices_shown() -> bool:
    """Whether the portal shows prices, for tools that leave them out of a
    result rather than out of the tool set."""
    return _prices_shown()


def _prices_shown() -> bool:
    """Whether the portal shows prices; read from the cached deployment
    profile, which queries the database when its cache is cold."""
    states = deployment_profile.get_term_states([_PRICES_SHOWN])
    return states[_PRICES_SHOWN] == deployment_profile.TermState.ON


def is_tool_permitted(user, tool_name: str | ToolName, delegated=False) -> bool:
    """Return True if ``tool_name`` is in the tool set for ``user``'s role.

    Unknown names are never permitted.
    """
    return ToolName.parse(tool_name) in get_tool_set_for_user(user, delegated)
