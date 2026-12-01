"""AI Assistant tool: list organizations the user has access to."""

import logging

from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.account.helpers import (
    accessible_customers,
    name_search_filter,
    user_role_on_customer,
    validate_uuid,
)
from waldur_mastermind.chat.tools.base import (
    MAX_LIST_RESULTS,
    BaseTool,
    ToolDefinition,
)
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName
from waldur_mastermind.chat.tools.output_schemas import (
    INTEGER,
    STRING,
    TRUNCATION,
    array,
    nullable,
    obj,
)
from waldur_mastermind.chat.tools.registry import tool_registry

logger = logging.getLogger(__name__)


OUTPUT_SCHEMA = obj(
    {
        "organizations": array(
            obj(
                {
                    "uuid": STRING,
                    "name": STRING,
                    "abbreviation": STRING,
                    "role": nullable(STRING),
                }
            )
        ),
        "total": INTEGER,
        **TRUNCATION,
    }
)


class ListOrganizationsTool(BaseTool):
    """List the authenticated user's organizations (customers)."""

    @property
    def definition(self) -> ToolDefinition:
        return ToolDefinition(
            name=ToolName.LIST_ORGANIZATIONS,
            category=ToolCategory.ACCOUNT,
            description=(
                "List organizations the user has access to. Free-text "
                "`search` narrows by name/abbreviation; `uuid` selects "
                "one organization exactly."
            ),
            inputSchema={
                "type": "object",
                "properties": {
                    "search": {
                        "type": "string",
                        "description": (
                            "Optional partial name or abbreviation to "
                            "filter by (icontains). Text only — do NOT "
                            "put a UUID here."
                        ),
                    },
                    "uuid": {
                        "type": "string",
                        "format": "uuid",
                        "description": (
                            "Optional Customer UUID for exact match. "
                            "Use when you have a UUID fresh from this "
                            "turn's tool output."
                        ),
                    },
                },
                "required": [],
            },
            mcp_exposed=True,
            read_only=True,
            output_schema=OUTPUT_SCHEMA,
            usage_instructions=(
                "Use when the user wants to see THEIR OWN organizations / "
                "customers / institutions — not marketplace providers. "
                "Typical starting point for a drill-down: "
                "list_organizations → list_projects → get_project_resources.\n"
                "\n"
                "Use `search` for partial-name/abbreviation filtering. "
                "Use `uuid` when you have a valid Customer UUID from this "
                "turn. Do not put UUIDs in `search`."
            ),
            workflow_instructions="""\
=== ACCOUNT NAVIGATION CHAIN ===
Drill order for self-service questions:
list_organizations → list_projects → get_project_resources /
get_project_quota / get_resource_usage. Jump in at the level the
question targets — don't force the full chain when the user names a
project or resource directly.

Bridge out:
- get_project_quota shows exhausted or near-limit headroom → load the
  `marketplace` category and call search_offerings so the user can
  shop for additional capacity.

Sibling tools that are NOT part of the drill:
- display_user_resources is a UI trigger for the literal "show my
  resources" intent — renders an interactive table, not a chain step.
- get_user_overview is support-only: a one-shot snapshot of another
  user's state, never for self-service.\
""",
        )

    def execute(self, access: AccessContext, arguments: dict) -> dict:
        user = access.user
        search = (arguments.get("search") or "").strip()
        uuid = (arguments.get("uuid") or "").strip()

        if uuid and not validate_uuid(uuid):
            return {
                "type": "validation_error",
                "summary": f"Invalid UUID: {uuid}",
            }

        qs = accessible_customers(access).distinct()
        if uuid:
            qs = qs.filter(uuid=uuid)
        if search:
            qs = qs.filter(
                name_search_filter(search, extra_fields=["abbreviation"])
            ).distinct()
        qs = qs.order_by("name")
        total = qs.count()
        rows = list(qs[:MAX_LIST_RESULTS])
        truncated = total > MAX_LIST_RESULTS

        organizations = [
            {
                "uuid": str(c.uuid),
                "name": c.name,
                "abbreviation": c.abbreviation or "",
                "role": (r.value if (r := user_role_on_customer(user, c)) else None),
            }
            for c in rows
        ]

        summary = f"Found {total} organization{'s' if total != 1 else ''}"
        if truncated:
            summary += (
                f" (showing first {MAX_LIST_RESULTS} — narrow filters to see more)"
            )
        summary += "."

        return {
            "type": "success",
            "data": {
                "organizations": organizations,
                "total": total,
                "_total_count": total,
                "_truncated": truncated,
            },
            "summary": summary,
        }


tool_registry.register(ListOrganizationsTool())
