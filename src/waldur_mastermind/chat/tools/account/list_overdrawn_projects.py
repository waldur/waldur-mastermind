"""AI Assistant tool: list projects whose spend exceeds their credit.

Closes the recurring "which projects have run out of credit?" debugging
question. Inspects every ProjectCredit visible to the caller and returns
those whose credit does not cover this month's cost it is eligible to pay
(see credit_standing for why lifetime spend against the value is wrong).
"""

import logging
from decimal import Decimal

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.credit_standing import (
    STANDING_SCHEMA,
    CreditStandings,
)
from waldur_mastermind.chat.tools.base import (
    MAX_LIST_RESULTS,
    BaseTool,
    ToolDefinition,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import STRING, TRUNCATION, array, obj
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.models import ProjectCredit

logger = logging.getLogger(__name__)


OUTPUT_SCHEMA = obj(
    {
        "overdrawn_projects": array(
            obj(
                {
                    "project_name": STRING,
                    "project_uuid": STRING,
                    "customer_name": STRING,
                    "credit_value": STRING,
                    "balance_remaining": STRING,
                    "exceeded_by": STRING,
                    "overdrawn_reason": STANDING_SCHEMA["overdrawn_reason"],
                }
            )
        ),
        **TRUNCATION,
    }
)


class ListOverdrawnProjectsTool(BaseTool):
    """List projects whose credit leaves this month's eligible cost uncovered."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.LIST_OVERDRAWN_PROJECTS,
            category=ToolCategory.ACCOUNT,
            description=(
                "List projects that are overdrawn: this month their project "
                "credit leaves cost it is eligible to pay uncovered, because "
                "the allocation (or the organization credit behind it) has run "
                "out. Optionally restrict to a single organization via "
                "customer_name."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_name": {
                        "type": "string",
                        "description": (
                            "Restrict scan to one organization (icontains "
                            "match on Customer.name). Omit for all visible."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use for questions like 'which projects have exceeded their "
                "credit?' or 'list overdrawn projects in <org>'. "
                "overdrawn_reason tells an expired allocation (end date passed) "
                "from one that ran out, or from an organization credit that ran "
                "out; say which. The result "
                "is capped — if `_truncated` is True, ask the user to narrow "
                "by organization."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        customer_name = (arguments.get("customer_name") or "").strip()

        # ProjectCredit is readable by customer roles and by roles on the
        # project itself. Scope it directly through access.scope
        # rather than through Customer — Customer's Permissions promote a
        # single project role to whole-customer visibility, which would leak
        # sibling-project credits. Staff/support still see everything.
        # Without an organization credit nothing is drawn and no cost is
        # eligible, so such an allocation cannot be overdrawn.
        credits_qs = access.scope(ProjectCredit.objects.all()).filter(
            project__customer__customercredit__isnull=False
        )
        if customer_name:
            credits_qs = credits_qs.filter(
                project__customer__name__icontains=customer_name
            )
        credits = list(credits_qs.select_related("project", "project__customer"))

        # One compensation simulation per organization, shared by its projects.
        standings = CreditStandings()
        overdrawn: list[dict] = []
        for credit in credits:
            standing = standings.of(credit)
            if standing.is_overdrawn:
                overdrawn.append(
                    {
                        "project_name": credit.project.name,
                        "project_uuid": str(credit.project.uuid),
                        "customer_name": credit.project.customer.name,
                        "credit_value": str(credit.value),
                        "balance_remaining": str(standing.balance),
                        "exceeded_by": str(standing.uncovered_this_month),
                        "overdrawn_reason": standing.overdrawn_reason,
                    }
                )

        overdrawn.sort(key=lambda row: Decimal(row["exceeded_by"]), reverse=True)

        truncated = len(overdrawn) > MAX_LIST_RESULTS
        rows = overdrawn[:MAX_LIST_RESULTS]

        if not rows:
            scope_hint = f" in {customer_name}" if customer_name else ""
            summary = f"No overdrawn projects found{scope_hint}."
        else:
            names = ", ".join(r["project_name"] for r in rows)
            scope_hint = f" in {customer_name}" if customer_name else ""
            summary = f"{len(overdrawn)} overdrawn project(s){scope_hint}: {names}."

        return {
            "type": "success",
            "data": {
                "overdrawn_projects": rows,
                "_total_count": len(overdrawn),
                "_truncated": truncated,
            },
            "summary": summary,
        }


tool_registry.register(ListOverdrawnProjectsTool())
