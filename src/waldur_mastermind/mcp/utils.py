from waldur_mastermind.mcp.settings_groups import McpSettings

MCP_PATH = "/mcp"


def is_mcp_enabled() -> bool:
    return McpSettings.load().enabled
