"""Optional Orca connections on the CLI session loop, independent of local MCP."""

import asyncio
from typing import Any

from agents.mcp import MCPServer, MCPServerManager
from mcp.types import CallToolResult, GetPromptResult, ListPromptsResult, Tool

from siada.config.mcp_config import MCPConfig
from siada.foundation.logging import logger
from siada.services.mcp.manager_service import MCPServerFactory
from siada.services.mcp.orca import OrcaMCP


class OrcaTools(MCPServer):
    """A fixed tool selection borrowing a transport owned by OrcaConnections."""

    def __init__(
        self, server: MCPServer, tools: list[Tool], *, plugins: tuple[MCPServer, ...] = (),
    ) -> None:
        super().__init__()
        self.server = server
        self.tools = {tool.name: tool for tool in tools}
        self.plugins = plugins

    @property
    def name(self) -> str:
        return self.server.name

    @property
    def cached_tools(self) -> list[Tool]:
        return list(self.tools.values())

    async def list_tools(self, run_context=None, agent=None) -> list[Tool]:
        # Native tools are rebuilt for the current model and verifier fork.
        # The SDK lists plugins first, so their first real lookup fills the cache.
        reserved = {getattr(tool, "name", None) for tool in getattr(agent, "tools", ())}
        for plugin in self.plugins:
            tools = plugin.cached_tools
            if tools is None:
                logger.info("Skipping Orca MCP until plugin tool names are available")
                return []
            reserved.update(tool.name for tool in tools)
        return [tool for name, tool in self.tools.items() if name not in reserved]

    async def call_tool(
        self, tool_name: str, arguments: dict[str, Any] | None, meta: dict[str, Any] | None = None,
    ) -> CallToolResult:
        if tool_name not in self.tools:
            raise ValueError("Tool is not available from this Orca server")
        return await self.server.call_tool(tool_name, arguments, meta=meta)

    async def list_prompts(self) -> ListPromptsResult:
        return await self.server.list_prompts()

    async def get_prompt(self, name: str, arguments: dict[str, Any] | None = None) -> GetPromptResult:
        return await self.server.get_prompt(name, arguments)

    async def connect(self) -> None:
        """The owner already connected the transport."""

    async def cleanup(self) -> None:
        """The owner closes the shared transport once at session shutdown."""


def merge_orca_tools(
    global_servers: list[MCPServer], plugins: list[MCPServer],
) -> list[MCPServer]:
    """Bind plugins to this agent's view without changing the shared catalog."""
    if not plugins:
        return global_servers
    result = [server for server in global_servers if not isinstance(server, OrcaTools)] + plugins
    for server in global_servers:
        if isinstance(server, OrcaTools):
            result.append(OrcaTools(server.server, server.cached_tools, plugins=tuple(plugins)))
    return result


class OrcaConnections:
    def __init__(self, host: OrcaMCP, config: MCPConfig, reserved: set[str]) -> None:
        self.manager: MCPServerManager | None = None
        self.servers: list[OrcaTools] = []
        self.task = asyncio.create_task(self._connect(host, set(config.servers), reserved))

    async def _connect(self, host: OrcaMCP, local: set[str], reserved: set[str]) -> None:
        try:
            configs = await asyncio.to_thread(host.discover)
            servers = []
            for name, config in configs.items():
                if name not in local:
                    server = MCPServerFactory.create_server(name, config)
                    if server is not None:
                        servers.append(server)
            if not servers:
                return
            self.manager = MCPServerManager(servers=servers, connect_in_parallel=True, strict=False)
            await self.manager.connect_all()
            active = [server for server in servers if server in self.manager.active_servers]
            catalogs = await asyncio.gather(*(self._tools(server) for server in active))
            # Resolve conflicts in discovery order, independent of connection timing.
            selected = []
            for server, tools in zip(active, catalogs):
                available = [tool for tool in tools if tool.name not in reserved]
                if available:
                    selected.append(OrcaTools(server, available))
                    reserved.update(tool.name for tool in available)
                if len(available) != len(tools):
                    logger.info(f"Skipped conflicting Orca tools from {server.name}")
            self.servers = selected
        except Exception as exc:
            logger.warning(f"Orca MCP unavailable ({type(exc).__name__})")

    @staticmethod
    async def _tools(server: MCPServer) -> list[Tool]:
        try:
            return await asyncio.wait_for(server.list_tools(None, None), timeout=10)
        except Exception as exc:
            logger.warning(f"Orca MCP tool list unavailable for {server.name} ({type(exc).__name__})")
            return []

    async def close(self) -> None:
        if not self.task.done():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        if self.manager is not None:
            try:
                await self.manager.cleanup_all()
            except Exception:
                logger.exception("Failed to close Orca MCP connections")