"""Runtime settings of the MCP server. Imported while Django settings load: no models here."""

from dataclasses import dataclass

from waldur_core.configuration.groups import SettingsGroup, setting


@dataclass(frozen=True)
class McpSettings(
    SettingsGroup,
    slug="mcp",
    fieldset="MCP server",
    prefix="MCP_",
):
    enabled: bool = setting(
        default=False,
        public=True,
        help_text="Serve the remote MCP endpoint (/mcp) from the `waldur mcp_server` "
        "process, so AI agent clients can act as the signed-in user.",
    )
    resource_urls: str = setting(
        default="",
        public=True,
        help_text="Public URL(s) of the MCP endpoint, space-separated "
        "(e.g. https://api.example.com/mcp). OAuth tokens are issued only for "
        "these resources, and for the first one when a client names none; while "
        "empty, no OAuth token is issued.",
    )
