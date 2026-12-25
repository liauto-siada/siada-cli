"""Session-scoped connection to the desktop app's bundled MCP server."""

import logging
from contextlib import AsyncExitStack
from pathlib import Path

from siada.config.mcp_config import MCPServerConfig

SERVER_NAME = "siada-desktop"
logger = logging.getLogger(__name__)
DESKTOP_TOOLS = [
    "desktop_status", "desktop_list_apps", "desktop_list_windows",
    "desktop_list_surfaces", "desktop_snapshot", "desktop_find",
    "desktop_get", "desktop_is", "desktop_screenshot", "desktop_click",
    "desktop_right_click", "desktop_focus", "desktop_type", "desktop_set_value",
    "desktop_clear", "desktop_select", "desktop_toggle", "desktop_check",
    "desktop_uncheck", "desktop_expand", "desktop_collapse", "desktop_scroll",
    "desktop_scroll_to", "desktop_press", "desktop_focus_window",
    "desktop_wait",
]


async def connect_desktop_server(config: MCPServerConfig, stack: AsyncExitStack):
    """Keep stdio setup and teardown in the task consuming the ACP turn."""
    from agents.mcp import MCPServerStdio, create_static_tool_filter

    command = Path(config.command or "")
    if not command.is_absolute() or command.name != "agent-desktop" or config.args != ["mcp"]:
        return None

    server = MCPServerStdio(
        name=SERVER_NAME,
        params={"command": str(command), "args": ["mcp"], "env": config.env or {}},
        cache_tools_list=True,
        client_session_timeout_seconds=30,
        tool_filter=create_static_tool_filter(allowed_tool_names=DESKTOP_TOOLS),
    )
    try:
        return await stack.enter_async_context(server)
    except Exception:
        logger.exception("[acp] Failed to connect the desktop MCP server")
        return None