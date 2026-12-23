from enum import StrEnum


class ToolName(StrEnum):
    """Canonical chat tool identifiers.

    Used as the type for ``ToolDefinition.name`` and for tool set lists in
    ``tool_sets.py`` so that typos are caught at import/construction time
    rather than silently dropping a tool from a user's toolkit.

    Pydantic v2 coerces matching string values to the corresponding member
    at ``ToolDefinition`` construction, so tool files may pass either the
    enum member (preferred) or the raw string.
    """

    CREATE_VM = "create_vm"
    PLAN_VM = "plan_vm"
    DISPLAY_USER_RESOURCES = "display_user_resources"
    LIST_PROJECTS = "list_projects"
    LIST_ORGANIZATIONS = "list_organizations"
    GET_PROJECT_RESOURCES = "get_project_resources"
    GET_PROJECT_QUOTA = "get_project_quota"
    GET_RESOURCE_USAGE = "get_resource_usage"
    GET_USER_OVERVIEW = "get_user_overview"
    LIST_USER_FOOTPRINT = "list_user_footprint"
    EXPLAIN_PROJECT_CREDIT_BALANCE = "explain_project_credit_balance"
    LIST_OVERDRAWN_PROJECTS = "list_overdrawn_projects"
    EXPLAIN_RESOURCE_PAUSED_REASON = "explain_resource_paused_reason"
    EXPLAIN_INVOICE_COMPENSATIONS = "explain_invoice_compensations"
    EXPLAIN_ACCESS = "explain_access"
    GET_CUSTOMER_CREDIT_OVERVIEW = "get_customer_credit_overview"
    FORECAST_ALLOCATION = "forecast_allocation"
    GET_RESOURCE = "get_resource"
    GET_PROJECT = "get_project"
    LIST_ORDERS = "list_orders"
    GET_ORDER = "get_order"
    EXPLAIN_ORDER_FAILURE = "explain_order_failure"
    DIAGNOSE_RESOURCE = "diagnose_resource"
    LIST_MY_PENDING_ACTIONS = "list_my_pending_actions"
    LIST_INVOICES = "list_invoices"
    CHART_COSTS = "chart_costs"
    FIND_MATCHING_CALLS = "find_matching_calls"
    LIST_CALLS = "list_calls"
    LIST_PROPOSALS = "list_proposals"
    GUIDE_PROPOSAL = "guide_proposal"
    REVIEW_WORKLOAD = "review_workload"
    CALL_INSIGHTS = "call_insights"
    PROPOSAL_OVERVIEW = "proposal_overview"
    REVIEW_ASSISTANT = "review_assistant"
    SEARCH_OFFERINGS = "search_offerings"
    GET_OFFERING = "get_offering"
    LIST_CATEGORIES = "list_categories"
    COMPARE_OFFERINGS = "compare_offerings"
    PREPARE_ORDER = "prepare_order"
    PREPARE_PLAN_CHANGE = "prepare_plan_change"
    PREPARE_TERMINATION = "prepare_termination"
    LIST_HPC_ALLOCATIONS = "list_hpc_allocations"
    GET_HPC_CLUSTER_STATUS = "get_hpc_cluster_status"
    FIND_HPC_SOFTWARE = "find_hpc_software"
    PLAN_HPC_JOB = "plan_hpc_job"
    SUBMIT_HPC_JOB = "submit_hpc_job"
    LIST_HPC_JOBS = "list_hpc_jobs"
    GET_HPC_JOB = "get_hpc_job"
    CANCEL_HPC_JOB = "cancel_hpc_job"
    GET_HPC_ALLOCATION_USAGE = "get_hpc_allocation_usage"
    GET_HPC_JOB_STATS = "get_hpc_job_stats"
    GET_HPC_CLUSTER_LOAD = "get_hpc_cluster_load"
    PLOT_HPC_OUTPUT = "plot_hpc_output"
    SEARCH_DOCS = "search_docs"
    # Meta-tool: lazy-loads tool schemas by name to reduce system-prompt bloat.
    SEARCH_TOOLS = "search_tools"
    # Meta-tool: ask the user 1–4 structured multiple-choice questions when
    # required detail is missing and cannot be answered by another tool.
    ASK_USER = "ask_user"

    @classmethod
    def parse(cls, name: "str | ToolName") -> "ToolName | None":
        """The member for ``name``, or ``None`` if it is not a tool name.

        The LLM API returns tool calls as plain strings.
        """
        if isinstance(name, cls):
            return name
        try:
            return cls(name)
        except ValueError:
            return None


class ToolCategory(StrEnum):
    """Functional grouping used by ``search_tools`` for batched fetches.

    The LLM sees these literal values as the JSON-Schema ``enum`` on
    ``search_tools.categories`` and in the system-prompt catalog as
    ``## <value>`` section headers. Meta-tools (e.g. ``search_tools``
    itself) opt out by leaving ``ToolDefinition.category`` at ``None``.
    """

    MARKETPLACE = "marketplace"
    VM = "vm"
    HPC = "hpc"
    ACCOUNT = "account"
    PROPOSALS_RESEARCHER = "proposals_researcher"
    PROPOSALS_REVIEWER = "proposals_reviewer"
    DOCS = "docs"
