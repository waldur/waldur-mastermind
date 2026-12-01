"""AI Assistant tool: whole-organization credit overview.

Answers org-level credit questions ("does organization X have credit?",
"summarize org X's credit health") in a SINGLE call. Without it the
assistant fans out one ``explain_project_credit_balance`` per project to
build a customer summary — slow and noisy. Returns the customer credit
envelope plus a per-project rollup (credit, spend, live balance, overdrawn flag).

All querysets are scoped through ``AccessContext.scope`` so credit
visibility matches the REST boundary: the customer envelope is customer-role
scoped, project credits are also readable by roles on the project itself, and
staff/support see everything.
"""

import logging
from collections import defaultdict
from decimal import Decimal

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.credit_standing import (
    STANDING_INSTRUCTIONS,
    STANDING_SCHEMA,
    CreditStandings,
    standing_fields,
)
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_customers,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import (
    MAX_LIST_RESULTS,
    BaseTool,
    ToolDefinition,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    BOOLEAN,
    INTEGER,
    REF,
    STRING,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry
from waldur_mastermind.invoices.models import (
    CustomerCredit,
    InvoiceItem,
    ProjectCredit,
)

logger = logging.getLogger(__name__)


CUSTOMER_CREDIT = obj(
    {
        "value": STRING,
        "granted_balance": STRING,
        "paid_balance": STRING,
        "withdrawable_balance": STRING,
        "expected_consumption": STRING,
        "end_date": nullable(STRING),
        "allocated_to_projects": STRING,
    }
)

OUTPUT_SCHEMA = obj(
    {
        "customer": REF,
        "customer_credit": nullable(CUSTOMER_CREDIT),
        "projects": array(
            obj(
                {
                    "project_name": STRING,
                    "project_uuid": STRING,
                    "credit_value": STRING,
                    "spent_to_date": STRING,
                    **STANDING_SCHEMA,
                }
            )
        ),
        "overdrawn_count": INTEGER,
        "_total_project_count": INTEGER,
        "_truncated": BOOLEAN,
    }
)


class GetCustomerCreditOverviewTool(BaseTool):
    """One-call credit health overview for a whole organization."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.GET_CUSTOMER_CREDIT_OVERVIEW,
            category=ToolCategory.ACCOUNT,
            description=(
                "Whole-organization credit overview in one call: the customer "
                "credit envelope (total value and its split into granted, paid "
                "and withdrawable credit, expected consumption, amount "
                "allocated to projects) plus a per-project rollup with "
                "each project's credit, spend, balance and overdrawn flag. Use "
                "for 'does organization X have credit?', 'summarize org X's "
                "credit health', or any question spanning a whole "
                "organization's projects. customer_name must be an "
                "ORGANIZATION/customer name, NOT a single project — for one "
                "project use explain_project_credit_balance. Accepts "
                "customer_uuid OR customer_name."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "customer_uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": "Organization (customer) UUID.",
                    },
                    "customer_name": {
                        "type": "string",
                        "description": (
                            "Organization name (icontains) when no UUID is known."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Prefer this over repeated explain_project_credit_balance "
                "calls when the user asks about an ORGANIZATION's overall "
                "credit (envelope or across-projects health). For a single "
                "project use explain_project_credit_balance; for only the "
                "overdrawn projects use list_overdrawn_projects."
                f"{STANDING_INSTRUCTIONS}"
                " On the organization credit, only granted_balance expires on "
                "end_date and is taken by the minimal consumption; paid_balance "
                "and withdrawable_balance never expire."
            ),
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        customer_uuid = (arguments.get("customer_uuid") or "").strip()
        customer_name = (arguments.get("customer_name") or "").strip()

        if not customer_uuid and not customer_name:
            return {
                "type": "validation_error",
                "summary": "Pass customer_uuid or customer_name.",
            }
        if customer_uuid and not validate_uuid(customer_uuid):
            return {
                "type": "validation_error",
                "summary": f"Invalid UUID for customer_uuid: {customer_uuid}",
            }

        customers = accessible_customers(access)
        if customer_uuid:
            customer = customers.filter(uuid=customer_uuid).first()
        else:
            customer = customers.filter(name__icontains=customer_name).first()
        if customer is None:
            # The name may be a PROJECT, not an organization — names collide
            # across the two (e.g. "Bluewave Vela" is a project). Point the
            # caller at the project-scoped tool so it can recover.
            ref = customer_name or customer_uuid
            return {
                "type": "error",
                "summary": (
                    f"No organization matches '{ref}'. If this is a project "
                    "name rather than an organization, use "
                    "explain_project_credit_balance instead."
                ),
            }

        # Scope through access.scope: CustomerCredit is
        # customer-role scoped, so project membership alone cannot read the
        # organization's envelope, and the per-project rollup narrows to the
        # projects the caller actually has a role on.
        customer_credit = (
            access.scope(CustomerCredit.objects.all()).filter(customer=customer).first()
        )
        credits = list(
            access.scope(ProjectCredit.objects.all())
            .filter(project__customer=customer)
            .select_related("project", "project__customer")
        )

        # Bulk-sum spend per project (avoid a per-project query). ``total`` is
        # a Python property, so group in memory rather than aggregating in SQL.
        project_ids = [credit.project_id for credit in credits]
        spent_by_project: dict[int, Decimal] = defaultdict(lambda: Decimal("0"))
        items = access.scope(InvoiceItem.objects.all()).filter(
            project_id__in=project_ids
        )
        for item in items:
            spent_by_project[item.project_id] += item.total

        # Balances come from the compensation simulation, not from the spend:
        # the stored value already falls as credit is drawn, and the spend also
        # counts cost the credit never paid (credit_standing explains).
        standings = CreditStandings()
        projects: list[dict] = []
        overdrawn_count = 0
        for credit in credits:
            spent = spent_by_project[credit.project_id]
            standing = standings.of(credit)
            if standing.is_overdrawn:
                overdrawn_count += 1
            projects.append(
                {
                    "project_name": credit.project.name,
                    "project_uuid": str(credit.project.uuid),
                    "credit_value": str(credit.value),
                    "spent_to_date": str(spent),
                    **standing_fields(standing),
                }
            )

        # Overdrawn first, by how much is uncovered, then the lowest balance.
        projects.sort(
            key=lambda row: (
                not row["is_overdrawn"],
                -Decimal(row["uncovered_this_month"]),
                Decimal(row["balance_remaining"]),
            )
        )
        truncated = len(projects) > MAX_LIST_RESULTS
        rows = projects[:MAX_LIST_RESULTS]

        customer_credit_data: dict | None = None
        if customer_credit:
            customer_credit_data = {
                "value": str(customer_credit.value),
                # Only granted credit expires on end_date; paid credit and
                # the withdrawable balance survive it.
                "granted_balance": str(customer_credit.granted_balance),
                "paid_balance": str(customer_credit.paid_balance),
                "withdrawable_balance": str(customer_credit.withdrawable_balance),
                "expected_consumption": str(customer_credit.expected_consumption),
                "allocated_to_projects": str(customer_credit.allocated_to_projects),
                "end_date": customer_credit.end_date.isoformat()
                if customer_credit.end_date
                else None,
            }

        envelope = (
            f"customer credit {customer_credit.value}"
            if customer_credit
            else "no customer credit configured"
        )
        project_count = len(projects)
        if overdrawn_count:
            worst = rows[0]
            summary = (
                f"{customer.name}: {envelope}; {project_count} project(s) with "
                f"credit, {overdrawn_count} overdrawn (worst: "
                f"{worst['project_name']}, {worst['uncovered_this_month']} "
                f"uncovered this month, {worst['overdrawn_reason']})."
            )
        else:
            summary = (
                f"{customer.name}: {envelope}; {project_count} project(s) with "
                f"credit, none overdrawn."
            )

        return {
            "type": "success",
            "data": {
                "customer": {"uuid": str(customer.uuid), "name": customer.name},
                "customer_credit": customer_credit_data,
                "projects": rows,
                "overdrawn_count": overdrawn_count,
                "_total_project_count": project_count,
                "_truncated": truncated,
            },
            "summary": summary,
        }


tool_registry.register(GetCustomerCreditOverviewTool())
