"""Account-scoped navigation tools for the AI Assistant.

Importing this subpackage triggers registration of each tool on
``tool_registry`` via the submodule side-effects listed below.
``apps.py`` imports this package once during ``ready()`` — individual
tool modules do not need to be listed there.
"""

from waldur_mastermind.chat.tools.account import (  # noqa: F401
    chart_costs,
    diagnose_resource,
    display_user_resources,
    explain_access,
    explain_invoice_compensations,
    explain_order_failure,
    explain_project_credit_balance,
    explain_resource_paused_reason,
    forecast_allocation,
    get_customer_credit_overview,
    get_order,
    get_project,
    get_project_quota,
    get_project_resources,
    get_resource,
    get_resource_usage,
    get_user_overview,
    helpers,
    list_invoices,
    list_my_pending_actions,
    list_orders,
    list_organizations,
    list_overdrawn_projects,
    list_projects,
    list_user_footprint,
)
