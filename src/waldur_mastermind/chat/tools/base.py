from abc import ABC, abstractmethod

from pydantic import BaseModel, Field, model_validator

from waldur_core.permissions.enums import PermissionEnum
from waldur_mastermind.chat.tools.access import AccessContext
from waldur_mastermind.chat.tools.enums import ToolCategory, ToolName

# Hard cap on rows returned by listing tools. The LLM produces a markdown
# table per result; ~15 rows fits one viewport without overwhelming the
# response. Capped tools must also surface `_truncated` + `_total_count` in
# their result `data` dict so the LLM can tell the user to narrow filters
# when the cap is hit.
MAX_LIST_RESULTS = 15

# What a tool that requires confirmation answers a call without one.
NEEDS_CONFIRMATION = (
    "This action runs only when you confirm its preview. "
    "Ask the assistant to prepare the preview, then confirm it."
)


class ToolDefinition(BaseModel):
    """MCP-compatible tool definition with prompt instructions."""

    name: ToolName
    description: str
    inputSchema: dict
    meta: dict | None = Field(default=None)

    # Functional grouping used by search_tools. Meta-tools (search_tools
    # itself) leave this None; all other tools MUST declare a category —
    # enforced at registration time by ToolRegistry.register().
    category: ToolCategory | None = None

    # Per-tool prompt fragments, auto-assembled into the system prompt by ToolRegistry.
    # usage_instructions: when/when-not to use this tool (decision heuristics for AI Assistant).
    # workflow_instructions: multi-step sequences involving this tool (e.g. VM creation phases).
    usage_instructions: str = ""
    workflow_instructions: str = ""

    # Remote MCP server (/mcp). Exposed tools must be read-only and declare
    # output_schema, the JSON Schema of their `data` once JSON-encoded.
    mcp_exposed: bool = False
    # What MCP clients get in place of description and usage_instructions when
    # those carry text only the portal assistant can use: how homeport renders
    # a reply (markdown tables, inline links, buttons, homeport_url) or tools
    # MCP doesn't serve. None sends the portal text. Build both versions from
    # shared parts, so that they don't drift apart. A result's ``mcp_summary``
    # does the same for its ``summary``.
    mcp_description: str | None = None
    mcp_usage_instructions: str | None = None
    read_only: bool = False
    # The tool acts for the user (it places an order, say) and runs only on a
    # confirmation token from the user's own request (chat/confirmations.py).
    # It is never offered to the model, and ToolExecutor refuses it without
    # a token, which the model's tool calls cannot carry.
    requires_confirmation: bool = False
    output_schema: dict | None = None
    # PAT permissions the tool's REST counterpart requires; empty means any PAT.
    required_pat_permissions: list[PermissionEnum] = Field(default_factory=list)

    @model_validator(mode="after")
    def _confirmed_tools_stay_off_mcp(self):
        # MCP serves read-only tools, and its callers have no way to confirm.
        if self.requires_confirmation and self.mcp_exposed:
            raise ValueError("A tool that requires confirmation can't be on MCP.")
        return self

    def pat_allows(self, pat_scopes) -> bool:
        """Whether a PAT holding ``pat_scopes`` may call this tool.

        STAFF.ACCESS satisfies SUPPORT.ACCESS, as in check_pat_support_scope.
        """
        scopes = set(pat_scopes)
        if PermissionEnum.STAFF_ACCESS.value in scopes:
            scopes.add(PermissionEnum.SUPPORT_ACCESS.value)
        return all(p.value in scopes for p in self.required_pat_permissions)


class BaseTool(ABC):
    """Abstract base class for all chat tools.

    Each tool is self-contained: it owns its definition (schema + prompt fragments)
    and its execution logic. Tools register themselves on the module-level
    tool_registry singleton at import time.

    Example:
        class MyTool(BaseTool):
            @property
            def definition(self) -> ToolDefinition:
                return ToolDefinition(
                    name="my_tool",
                    description="Does something useful.",
                    inputSchema={"type": "object", "properties": {}, "required": []},
                    usage_instructions="Use my_tool when the user asks to...",
                )

            def execute(self, access, arguments: dict) -> dict:
                return {"type": "success", "summary": "Done", ...}

        tool_registry.register(MyTool())
    """

    @property
    @abstractmethod
    def definition(self) -> ToolDefinition:
        """Return the tool's definition including schema and prompt fragments."""

    @abstractmethod
    def execute(self, access: AccessContext, arguments: dict) -> dict:
        """Execute the tool and return a result dict.

        Args:
            access: Who the tool acts for (``access.user``), with what REST
                would read from their request.
            arguments: Tool arguments from the AI Assistant (validated against inputSchema).

        Returns:
            dict with keys: type ("success" or "error"), summary (str for AI Assistant context),
            and optionally: data (dict), ui_component (str), ui_data (dict),
            mcp_summary (str: what MCP clients get in place of a summary
            that carries portal-only text, see ToolDefinition.mcp_description).
        """

    def refusal(self, message: str) -> dict:
        """The result for a call refused before the tool ran, for the user.

        Tools with their own error card override this to render it.
        """
        return {"type": "validation_error", "error": message, "summary": message}

    @property
    def name(self) -> ToolName:
        return self.definition.name
