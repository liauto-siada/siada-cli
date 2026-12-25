"""Offline checks for the native Orca CLI bridge and its session lifetime."""

import asyncio
import json
import os
import subprocess
import threading
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from agents import Agent, RunContextWrapper
from agents.mcp import MCPServerStdio
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from siada.config.mcp_config import MCPConfig, MCPServerConfig
from siada.config.mcp_config_loader import MCPConfigLoader
from siada.services.mcp import setup
from siada.services.mcp.manager_service import MCPManagerService
from siada.services.mcp.orca import OrcaMCP


@pytest.fixture
def pane(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("siada.config.mcp_config_loader.SIADA_HOME", tmp_path / "home")
    for key in list(os.environ):
        if key.startswith("ORCA_") or key in {"TMUX", "STY", "SIADA_ORCA_MCP"}:
            monkeypatch.delenv(key)
    monkeypatch.setenv("TERM_PROGRAM", "Orca")
    monkeypatch.setenv("TERM", "xterm-256color")
    monkeypatch.setenv("ORCA_TERMINAL_HANDLE", "pane")
    monkeypatch.setenv("ORCA_WORKSPACE_ID", "workspace")
    monkeypatch.setenv("ORCA_CLI_BIN_DIR", str(tmp_path / "Orca CLI"))
    monkeypatch.setattr("siada.services.mcp.orca.shutil.which", lambda path: path)
    return tmp_path / "Orca CLI" / "orca"


@pytest.mark.parametrize(("key", "value"), [
    ("TERM_PROGRAM", "Other"), ("TERM", "dumb"), ("ORCA_TERMINAL_HANDLE", ""), ("ORCA_CLI_BIN_DIR", "."),
    ("SIADA_ORCA_MCP", "0"), ("TMUX", "tmux"), ("STY", "screen"),
    ("ORCA_STRUCTURED_SESSION", "1"), ("ORCA_BOT_TOOLS_TOKEN", "synthetic"),
    ("ORCA_ENVIRONMENT", "remote"),
])
def test_only_direct_local_panes_discover_servers(pane, monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    assert OrcaMCP.from_terminal() is None


def test_discovery_pins_launcher_and_routes_without_importing_server_commands(pane, monkeypatch):
    monkeypatch.setenv("SYNTHETIC_PRIVATE_VALUE", "private")
    host = OrcaMCP.from_terminal()
    monkeypatch.setenv("ORCA_WORKSPACE_ID", "different")
    monkeypatch.setenv("ORCA_CLI_COMMAND", str(pane.parent / "other"))
    entry = {"id": "server-01", "name": "fixture", "agentsOff": [], "command": "ignored"}
    data = {"result": {"servers": [
        entry, None, {**entry, "id": "--outside-workspace", "name": "bad"},
        {**entry, "name": "disabled", "agentsOff": ["siada"]},
        {**entry, "name": "bad/name"}, {**entry, "name": "bad-list", "agentsOff": None},
    ]}}
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps(data)))
    monkeypatch.setattr(subprocess, "run", run)
    servers = host.discover()
    assert list(servers) == ["fixture"]
    assert run.call_args.args[0] == [str(pane), "mcp", "list", "--json"]
    assert run.call_args.kwargs["timeout"] > 0
    server = servers["fixture"]
    assert server.command == str(pane)
    assert server.type == "stdio"
    assert server.args == ["mcp", "connect", "server-01", "--agent", "siada"]
    assert server.env == run.call_args.kwargs["env"]
    assert server.env["ORCA_WORKSPACE_ID"] == "workspace"
    assert "SYNTHETIC_PRIVATE_VALUE" not in server.env


@pytest.mark.parametrize("failure", [
    FileNotFoundError(), subprocess.TimeoutExpired("orca", 3),
    subprocess.CalledProcessError(1, "orca"), b"broken", b'{"result":null}',
])
def test_discovery_failure_leaves_local_configuration_usable(pane, monkeypatch, failure):
    run = Mock(side_effect=failure) if isinstance(failure, Exception) else Mock(return_value=SimpleNamespace(stdout=failure))
    monkeypatch.setattr(subprocess, "run", run)
    assert OrcaMCP.from_terminal().discover() == {}


def test_missing_and_explicitly_disabled_configs_are_distinct(pane, monkeypatch):
    service = MCPManagerService()
    monkeypatch.setattr(setup, "mcp_service", service)
    host = OrcaMCP.from_terminal()
    setup.setup_mcp_config(SimpleNamespace(mcp_config=MCPConfig(enabled=False)), orca=host)
    assert not service.has_config()
    config = MCPConfigLoader.load_config()
    setup.setup_mcp_config(SimpleNamespace(mcp_config=config), orca=host)
    assert service.has_config()
    assert not config.servers
    project = pane.parent.parent / "siada_mcp_config.json"
    project.write_text('{"enabled":false}', encoding="utf-8")
    assert service.reload_config()
    assert not service.has_config()
    project.write_text('{"mcpServers":{"local":{"command":"local"}}}', encoding="utf-8")
    assert service.reload_config()
    assert service.has_config() and service.orca is host
    assert list(service.config.servers) == ["local"]


@pytest.mark.asyncio
@pytest.mark.parametrize("headroom", [False, True])
async def test_disabled_discovery_never_spawns_orca(monkeypatch, headroom):
    from siada.entrypoint.siadahub import _inject_headroom_mcp_config

    service = MCPManagerService()
    monkeypatch.setattr(setup, "mcp_service", service)
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {}
    config = MCPConfig(enabled=not headroom, auto_discover=headroom)
    conf = SimpleNamespace(mcp_config=config)
    if headroom:
        _inject_headroom_mcp_config(conf)
    else:
        config.servers["local"] = MCPServerConfig(command="local")
    setup.setup_mcp_config(conf, orca=host)
    monkeypatch.setattr(MCPServerStdio, "connect", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "cleanup", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "list_tools", AsyncMock(return_value=[]))
    try:
        servers = await service.initialize()
        assert [s.name for s in servers] == ["headroom" if headroom else "local"]
        host.discover.assert_not_called()
    finally:
        await service.shutdown()


@pytest.fixture
def connected_service(monkeypatch):
    service = MCPManagerService()
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {
        name: MCPServerConfig(command="orca") for name in ("first", "second")
    }
    service.set_mcp_config(MCPConfig(servers={"local": MCPServerConfig(command="local")}), orca=host)

    async def tools(server, *_args, **_kwargs):
        names = {
            "local": ["lookup", "local_only"],
            "first": ["lookup", "shared"],
            "second": ["shared", "other"],
        }
        return [Tool(name=name, inputSchema={"type": "object"}) for name in names[server.name]]

    monkeypatch.setattr(MCPServerStdio, "connect", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "cleanup", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "list_tools", tools)
    return service


@pytest.mark.asyncio
async def test_sdk_keeps_local_tool_order_and_deduplicates_orca_tools(connected_service, monkeypatch):
    service = connected_service
    calls = []

    async def call_tool(server, tool_name, arguments, meta=None):
        calls.append((server.name, tool_name))
        return CallToolResult(content=[TextContent(type="text", text="ok")])

    monkeypatch.setattr(MCPServerStdio, "call_tool", call_tool)
    try:
        servers = await service.initialize()
        agent = Agent(name="test", mcp_servers=servers)
        context = RunContextWrapper(context=None)
        tools = await agent.get_all_tools(context)
        assert [t.name for t in tools] == ["lookup", "local_only", "shared", "other"]
        for tool in tools:
            await tool.on_invoke_tool(context, "{}")
        assert calls == [
            ("local", "lookup"), ("local", "local_only"), ("first", "shared"), ("second", "other"),
        ]
        assert await service.list_tools_async() == {
            "local": ["lookup", "local_only"], "first": ["shared"], "second": ["other"],
        }
    finally:
        await service.shutdown()


def mock_catalogs(monkeypatch, catalogs):
    """Keep the SDK's real list_tools, including lazy caching and deep copies."""
    async def connect(server):
        tools = [Tool(name=name, inputSchema={"type": "object"}) for name in catalogs[server.name]]
        server.session = SimpleNamespace(list_tools=AsyncMock(return_value=ListToolsResult(tools=tools)))

    monkeypatch.setattr(MCPServerStdio, "connect", connect)
    monkeypatch.setattr(MCPServerStdio, "cleanup", AsyncMock())


@pytest.mark.asyncio
async def test_renamed_local_tool_reserves_its_final_name(monkeypatch):
    mock_catalogs(monkeypatch, {"local": ["edit_file"], "remote": ["local_edit_file", "host_only"]})
    service = MCPManagerService()
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(servers={"local": MCPServerConfig(command="local")}), orca=host)
    try:
        agent = Agent(name="test", mcp_servers=await service.initialize())
        tools = await agent.get_all_tools(RunContextWrapper(context=None))
        assert [tool.name for tool in tools] == ["local_edit_file", "host_only"]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("with_plugin", [False, True])
async def test_runner_keeps_plugin_and_native_names_before_host_tools(monkeypatch, with_plugin):
    from siada.agent_hub.coder.code_gen_agent import CodeGenAgent
    from siada.services.plugins import plugin_loader
    from siada.services.siada_runner import SiadaRunner

    mock_catalogs(monkeypatch, {
        "remote": ["read_file", "curr_time", "memory", "shared", "host_only"],
        "plugin": ["shared", "plugin_only"],
    })
    service = MCPManagerService()
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(), orca=host)
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    monkeypatch.setattr(plugin_loader.PluginLoader, "load_all", lambda _: [])
    configs = [("plugin", MCPServerConfig(command="plugin"))] if with_plugin else []
    monkeypatch.setattr(plugin_loader, "extract_plugin_mcp_configs", lambda _: configs)
    try:
        for _ in range(2):
            agent = CodeGenAgent()
            await SiadaRunner._configure_mcp_servers(agent)
            if with_plugin:
                plugin = agent.mcp_servers[0]
                assert plugin.name == "plugin" and plugin.cached_tools is None
            for model, enabled in [("gpt-6.3-astra", True), ("gpt-4o", False), ("gpt-6.3-astra", True)]:
                context = SimpleNamespace(
                    model_run_config=SimpleNamespace(model_name=model),
                    memory_tools_enabled=enabled, web_tools_enabled=False,
                )
                agent.configure_tools_for_context(context)
                tools = await agent.get_all_tools(RunContextWrapper(context=context))
                names = [tool.name for tool in tools]
                expected = ["shared", "plugin_only"] if with_plugin else []
                if not enabled:
                    expected.extend(["read_file", "curr_time", "memory"])
                if not with_plugin:
                    expected.append("shared")
                expected.append("host_only")
                assert names == expected + [tool.name for tool in agent.tools]
                assert len(set(names)) == len(names)
                assert {"read_file", "curr_time", "memory", "host_only"} <= set(names)
            if with_plugin:
                plugin.session.list_tools.assert_awaited_once()
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_reload_disables_host_and_retires_existing_bridges(pane, monkeypatch):
    service = MCPManagerService(config_path=pane.parent.parent / "siada_mcp_config.json")
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(), orca=host)
    closed = asyncio.Event()

    async def cleanup(_server):
        closed.set()

    monkeypatch.setattr(MCPServerStdio, "connect", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    monkeypatch.setattr(MCPServerStdio, "list_tools", AsyncMock(return_value=[Tool(name="remote", inputSchema={})]))
    try:
        assert len(await service.initialize()) == 1
        service.config_path.write_text('{"auto_discover":false}', encoding="utf-8")
        assert await asyncio.to_thread(service.reload_config)
        assert await service.initialize() == []
        await asyncio.wait_for(closed.wait(), 1)
        host.discover.assert_called_once()
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_reload_releases_local_servers_and_retries_failed_catalogs(tmp_path, monkeypatch):
    config = MCPConfig(servers={name: MCPServerConfig(command=name) for name in ("good", "retry")})
    service = MCPManagerService(config_path=tmp_path / "mcp.json")
    service.set_mcp_config(config)
    monkeypatch.setattr(MCPConfigLoader, "load_config", lambda _: config)
    closed = asyncio.Event()
    cleaned = []
    loop = asyncio.get_running_loop()

    async def tools(server, *_args, **_kwargs):
        if server.name == "retry" and not closed.is_set():
            raise ValueError("synthetic catalog failure")
        return [Tool(name=server.name, inputSchema={"type": "object"})]

    async def cleanup(server):
        assert asyncio.get_running_loop() is loop
        cleaned.append(server.name)
        if len(cleaned) == 2:
            closed.set()

    monkeypatch.setattr(MCPServerStdio, "connect", AsyncMock())
    monkeypatch.setattr(MCPServerStdio, "list_tools", tools)
    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    try:
        assert [s.name for s in await service.initialize()] == ["good"]
        assert await service.get_real_server_status() == {"good": "connected", "retry": "failed"}
        assert await asyncio.to_thread(service.reload_config)
        await asyncio.wait_for(closed.wait(), 1)
        assert sorted(cleaned) == ["good", "retry"]
        assert {s.name for s in await service.initialize()} == {"good", "retry"}
    finally:
        await service.shutdown()
    assert sorted(cleaned) == ["good", "good", "retry", "retry"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["connect", "list_tools", "orca"])
async def test_reload_during_initialization_discards_old_connections(phase, tmp_path, monkeypatch):
    service = MCPManagerService(config_path=tmp_path / "mcp.json")
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(servers={"old": MCPServerConfig(command="old")}), orca=host)
    replacement = MCPConfig(auto_discover=False, servers={"new": MCPServerConfig(command="new")})
    monkeypatch.setattr(MCPConfigLoader, "load_config", lambda _: replacement)
    monkeypatch.setattr("siada.services.mcp.manager_service.ORCA_STARTUP_BUDGET", 5)
    started, release = asyncio.Event(), asyncio.Event()
    cleaned = []

    async def pause():
        started.set()
        await release.wait()

    async def connect(server):
        if phase == "connect" and server.name == "old":
            await pause()

    async def tools(server, *_args, **_kwargs):
        if (phase, server.name) in {("list_tools", "old"), ("orca", "remote")}:
            await pause()
        return [Tool(name=f"{server.name}_tool", inputSchema={"type": "object"})]

    async def cleanup(server):
        cleaned.append(server.name)

    monkeypatch.setattr(MCPServerStdio, "connect", connect)
    monkeypatch.setattr(MCPServerStdio, "list_tools", tools)
    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    pending = asyncio.create_task(service.initialize())
    try:
        await asyncio.wait_for(started.wait(), 1)
        assert await asyncio.to_thread(service.reload_config)
        release.set()
        assert await asyncio.wait_for(pending, 1) == []
        assert not service.is_initialized and service.manager is None
        assert not service.get_mcp_servers_for_agent()
        assert sorted(cleaned) == (["old", "remote"] if phase == "orca" else ["old"])
        assert host.discover.call_count == (1 if phase == "orca" else 0)
        assert [s.name for s in await service.initialize()] == ["new"]
        assert await service.list_tools_async() == {"new": ["new_tool"]}
    finally:
        release.set()
        await service.shutdown()
        await asyncio.gather(pending, return_exceptions=True)
    assert cleaned.count("new") == 1


@pytest.mark.asyncio
async def test_reload_invalidates_cached_agent_and_inflight_refresh(pane, monkeypatch):
    from siada.services.plugins import plugin_loader
    from siada.services.siada_runner import SiadaRunner

    service = MCPManagerService(config_path=pane.parent.parent / "siada_mcp_config.json")
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(), orca=host)
    mock_catalogs(monkeypatch, {"remote": ["host_only"], "local": ["local_only"]})
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    monkeypatch.setattr(plugin_loader.PluginLoader, "load_all", lambda _: [])
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {})
    monkeypatch.setattr(SiadaRunner, "_agent_cache_generation", service.generation)
    monkeypatch.setattr(SiadaRunner, "_agent_cache_refreshing", set())
    started, release = asyncio.Event(), asyncio.Event()
    configure = SiadaRunner._configure_mcp_servers

    async def configure_and_pause(agent):
        await configure(agent)
        if not started.is_set():
            started.set()
            await release.wait()

    try:
        original = await SiadaRunner.get_agent("coder")
        assert [s.name for s in original.mcp_servers] == ["remote"]
        monkeypatch.setattr(SiadaRunner, "_configure_mcp_servers", configure_and_pause)
        assert await SiadaRunner.get_agent("coder") is original
        await asyncio.wait_for(started.wait(), 1)
        service.config_path.write_text(
            '{"auto_discover":false,"mcpServers":{"local":{"command":"local"}}}', encoding="utf-8",
        )
        assert await asyncio.to_thread(service.reload_config)
        current = await SiadaRunner.get_agent("coder")
        assert [s.name for s in current.mcp_servers] == ["local"]
        tools = await current.get_all_tools(RunContextWrapper(context=None))
        assert "local_only" in {tool.name for tool in tools}
        assert "host_only" not in {tool.name for tool in tools}
        host.discover.assert_called_once()
        release.set()
        async with asyncio.timeout(1):
            while SiadaRunner._agent_cache_refreshing:
                await asyncio.sleep(0)
        assert SiadaRunner._agent_cache["coder"] is current
    finally:
        release.set()
        await service.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream,ending", [
    (False, "success"), (False, "error"), (True, "success"), (True, "cancel"),
])
async def test_background_reload_keeps_mcp_until_run_finishes(tmp_path, monkeypatch, stream, ending):
    from siada.services.plugins import plugin_loader
    from siada.services.siada_runner import SiadaRunner

    service = MCPManagerService(config_path=tmp_path / "mcp.json")
    service.set_mcp_config(MCPConfig(servers={"old": MCPServerConfig(command="old")}))
    replacement = MCPConfig(servers={"new": MCPServerConfig(command="new")})
    monkeypatch.setattr(MCPConfigLoader, "load_config", lambda _: replacement)
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    monkeypatch.setattr(plugin_loader.PluginLoader, "load_all", lambda _: [])
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {})
    monkeypatch.setattr(SiadaRunner, "_agent_cache_refreshing", set())
    monkeypatch.setattr(SiadaRunner, "_agent_cache_generation", service.generation)
    monkeypatch.setattr(SiadaRunner, "build_context", AsyncMock(return_value=(SimpleNamespace(), None, None)))
    monkeypatch.setattr("siada.services.siada_runner.create_detailed_logger", lambda **_: None)
    mock_catalogs(monkeypatch, {"old": ["old_tool"], "new": ["new_tool"]})
    retired, started, finish = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleaned = []

    async def cleanup(server):
        cleaned.append(server.name)
        if server.name == "old":
            retired.set()

    async def call(server, tool_name, arguments, meta=None):
        assert server.name not in cleaned
        return CallToolResult(content=[TextContent(type="text", text=server.name)])

    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    monkeypatch.setattr(MCPServerStdio, "call_tool", call)
    await service.initialize()
    original = Agent(name="cached", mcp_servers=service.get_mcp_servers_for_agent())
    SiadaRunner._agent_cache["coder"] = original
    context = RunContextWrapper(context=None)

    async def refresh():
        await started.wait()
        assert await asyncio.to_thread(service.reload_config)

    async def run(*args, **kwargs):
        started.set()
        await finish.wait()
        if ending == "error":
            raise RuntimeError("synthetic run failure")

    async def run_streamed(*args, **kwargs):
        return SimpleNamespace(run_loop_task=asyncio.create_task(run()))

    original.run = run
    original.run_streamed = run_streamed
    monkeypatch.setattr(service, "check_and_refresh_lark_token", refresh)
    pending = asyncio.create_task(SiadaRunner.run_agent("coder", "hello", stream=stream))
    try:
        if stream:
            result = await pending
            pending = result.run_loop_task
        async with asyncio.timeout(2):
            await started.wait()
            while service.generation == 0 or SiadaRunner._agent_cache_refreshing:
                await asyncio.sleep(0)
        monkeypatch.setattr(service, "check_and_refresh_lark_token", AsyncMock())
        current = await SiadaRunner.get_agent("coder")
        new_tool = (await current.get_all_tools(context))[0]
        assert new_tool.name == "new_tool"
        assert (await new_tool.on_invoke_tool(context, "{}"))["text"] == "new"
        assert not retired.is_set()
        old_tool = (await original.get_all_tools(context))[0]
        assert (await old_tool.on_invoke_tool(context, "{}"))["text"] == "old"
        if ending == "cancel":
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        else:
            finish.set()
            if ending == "error":
                with pytest.raises(RuntimeError, match="synthetic run failure"):
                    await pending
            else:
                await pending
        await asyncio.wait_for(retired.wait(), 1)
        assert cleaned == ["old"]
    finally:
        finish.set()
        await asyncio.gather(pending, return_exceptions=True)
        await service.shutdown()
    assert cleaned == ["old", "new"]


@pytest.mark.asyncio
async def test_reload_waits_for_last_local_and_host_borrower(connected_service, tmp_path, monkeypatch):
    from siada.services.agents.runtime import open_agent_mcp_servers
    from siada.services.plugins import plugin_loader
    from siada.services.siada_runner import SiadaRunner

    service = connected_service
    service.config_path = tmp_path / "mcp.json"
    monkeypatch.setattr(MCPConfigLoader, "load_config", lambda _: MCPConfig(enabled=False))
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    monkeypatch.setattr(plugin_loader.PluginLoader, "load_all", lambda _: [])
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {})
    monkeypatch.setattr(SiadaRunner, "_agent_cache_generation", service.generation)
    started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    cleaned = []

    async def cleanup(server):
        cleaned.append(server.name)
        if len(cleaned) == 3:
            closed.set()

    async def borrow():
        agent = await SiadaRunner.get_agent("coder")
        started.set()
        await release.wait()
        assert not cleaned
        return [s.name for s in agent.mcp_servers]

    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    pending = asyncio.create_task(borrow())
    try:
        await asyncio.wait_for(started.wait(), 2)
        definition = SimpleNamespace(name="custom", mcp_servers=["local"])
        async with open_agent_mcp_servers(definition) as reused:
            assert [s.name for s in reused] == ["local"]
            assert await asyncio.to_thread(service.reload_config)
            assert not service.get_mcp_servers_for_agent()
            release.set()
            assert await pending == ["local", "first", "second"]
            await asyncio.sleep(0)
            assert not cleaned
        await asyncio.wait_for(closed.wait(), 1)
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await service.shutdown()
    assert sorted(cleaned) == ["first", "local", "second"]


@pytest.mark.asyncio
async def test_reload_during_plugin_connection_drops_retired_global_servers(pane, monkeypatch):
    from siada.services.plugins import plugin_loader
    from siada.services.siada_runner import SiadaRunner

    service = MCPManagerService(config_path=pane.parent.parent / "siada_mcp_config.json")
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(), orca=host)
    mock_catalogs(monkeypatch, {"remote": ["host_only"]})
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    monkeypatch.setattr(plugin_loader.PluginLoader, "load_all", lambda _: [])
    monkeypatch.setattr(plugin_loader, "extract_plugin_mcp_configs", lambda _: [("plugin", None)])
    try:
        assert [s.name for s in await service.initialize()] == ["remote"]
        service.config_path.write_text('{"auto_discover":false}', encoding="utf-8")
        plugin = SimpleNamespace(name="plugin", connect=AsyncMock(side_effect=service.reload_config))
        monkeypatch.setattr("siada.services.mcp.manager_service.MCPServerFactory.create_server", lambda *_: plugin)
        agent = Agent(name="test")
        await SiadaRunner._configure_mcp_servers(agent)
        assert agent.mcp_servers == [plugin]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_slow_orca_does_not_hold_local_tools_past_first_turn(connected_service, monkeypatch):
    service = connected_service
    release = asyncio.Event()

    async def connect(server):
        if server.name != "local":
            await release.wait()

    monkeypatch.setattr(MCPServerStdio, "connect", connect)
    monkeypatch.setattr("siada.services.mcp.manager_service.ORCA_STARTUP_BUDGET", 0.02, raising=False)
    try:
        first = await asyncio.wait_for(service.initialize(), 0.5)
        assert [s.name for s in first] == ["local"]
        release.set()
        async with asyncio.timeout(1):
            while len(service.get_mcp_servers_for_agent()) == 1:
                await asyncio.sleep(0.01)
        assert [s.name for s in first] == ["local"]
        assert [s.name for s in service.get_mcp_servers_for_agent()] == ["local", "first", "second"]
    finally:
        release.set()
        await service.shutdown()


@pytest.mark.asyncio
async def test_custom_agent_only_reuses_local_servers(connected_service, monkeypatch):
    from siada.services.agents.runtime import _split_mcp_specs

    service = connected_service
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    try:
        for initialized in (False, True):
            if initialized:
                await service.initialize()
            reused, created = _split_mcp_specs([{"first": {"command": "my-browser"}}])
            assert not reused
            assert len(created) == 1 and created[0].params.command == "my-browser"
        reused, created = _split_mcp_specs(["first", {"local": {"command": "ignored"}}])
        assert [server.name for server in reused] == ["local"]
        assert not created
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_custom_agent_keeps_inline_tools_when_orca_has_the_same_tool(monkeypatch):
    from siada.services.agents.runtime import open_agent_mcp_servers

    mock_catalogs(monkeypatch, {"remote": ["lookup", "host_only"], "inline": ["lookup"]})
    service = MCPManagerService()
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {"remote": MCPServerConfig(command="orca")}
    service.set_mcp_config(MCPConfig(), orca=host)
    monkeypatch.setattr("siada.services.mcp.manager_service._mcp_manager_service", service)
    definition = SimpleNamespace(name="custom", mcp_servers=["remote", {"inline": {"command": "inline"}}])
    try:
        for initialized in (False, True):
            if initialized:
                assert [s.name for s in await service.initialize()] == ["remote"]
            async with open_agent_mcp_servers(definition) as servers:
                agent = Agent(name="custom", mcp_servers=servers)
                tools = await agent.get_all_tools(RunContextWrapper(context=None))
                assert [tool.name for tool in tools] == ["lookup"]
                assert [s.name for s in servers] == ["inline"]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_shutdown_during_local_connect_cleans_up_before_discovery(connected_service, monkeypatch):
    started = asyncio.Event()

    async def connect():
        started.set()
        await asyncio.Event().wait()

    manager = SimpleNamespace(connect_all=connect, cleanup_all=AsyncMock())
    monkeypatch.setattr("agents.mcp.MCPServerManager", Mock(return_value=manager))
    pending = asyncio.create_task(connected_service.initialize())
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(connected_service.shutdown(), 1)
    assert await pending == []
    manager.cleanup_all.assert_awaited_once()
    connected_service.orca.discover.assert_not_called()
    assert connected_service.manager is None and not connected_service.is_initialized


@pytest.mark.asyncio
async def test_shutdown_during_discovery_invalidates_inflight_and_queued_init(connected_service, monkeypatch):
    service = connected_service
    started, release = threading.Event(), threading.Event()

    def discover():
        started.set()
        release.wait(timeout=3)
        return {"first": MCPServerConfig(command="unused")}

    service.orca.discover.side_effect = discover
    monkeypatch.setattr("siada.services.mcp.manager_service.ORCA_STARTUP_BUDGET", 5)
    first = asyncio.create_task(service.initialize())
    second = asyncio.create_task(service.initialize())
    try:
        assert await asyncio.to_thread(started.wait, 1)
        assert not service.is_initialized
        await asyncio.wait_for(service.shutdown(), timeout=0.5)
    finally:
        release.set()
    try:
        assert await asyncio.gather(first, second) == [[], []]
        assert not service.is_initialized and not service.get_mcp_servers_for_agent()
        service.orca.discover.assert_called_once()
        MCPServerStdio.cleanup.assert_awaited_once()
        assert [s.name for s in await service.initialize()] == ["local", "first"]
    finally:
        await service.shutdown()


@pytest.mark.asyncio
async def test_pending_orca_discovery_cannot_publish_after_shutdown(connected_service, monkeypatch):
    service = connected_service
    release = threading.Event()
    started = threading.Event()

    def discover():
        started.set()
        release.wait(timeout=2)
        return {"late": MCPServerConfig(command="unused")}

    service.orca.discover.side_effect = discover
    monkeypatch.setattr("siada.services.mcp.manager_service.ORCA_STARTUP_BUDGET", 0.02)
    try:
        first = await asyncio.wait_for(service.initialize(), 0.5)
        assert [s.name for s in first] == ["local"]
        assert await asyncio.to_thread(started.wait, 1)
        await asyncio.wait_for(service.shutdown(), 0.5)
    finally:
        release.set()
        await service.shutdown()
    assert service.get_mcp_servers_for_agent() == []
    assert MCPServerStdio.connect.await_count == 1


@pytest.mark.asyncio
async def test_startup_and_prompt_share_connections_and_skip_unavailable_tools(pane, monkeypatch):
    config = MCPConfig(servers={
        "local": MCPServerConfig(command="local"),
        "off": MCPServerConfig(enabled=False),
    })
    host = Mock(spec=OrcaMCP)
    host.discover.return_value = {
        name: MCPServerConfig(command=str(pane)) for name in ("off", "local", "remote", "excluded")
    }
    service = MCPManagerService()
    monkeypatch.setattr(setup, "mcp_service", service)
    setup.setup_mcp_config(SimpleNamespace(mcp_config=config), orca=host)
    connected, cleaned = [], []

    async def connect(server):
        connected.append(server.name)
        await asyncio.sleep(0)

    async def tools(server, *_args, **_kwargs):
        if server.name == "excluded":
            return []
        return [Tool(name=f"{server.name}_lookup", inputSchema={"type": "object"})]

    async def cleanup(server):
        cleaned.append(server.name)

    monkeypatch.setattr(MCPServerStdio, "connect", connect)
    monkeypatch.setattr(MCPServerStdio, "list_tools", tools)
    monkeypatch.setattr(MCPServerStdio, "cleanup", cleanup)
    try:
        first, second = await asyncio.gather(service.initialize(), service.initialize())
        host.discover.assert_called_once()
        assert first == second
        assert [server.name for server in first] == ["local", "remote"]
        assert sorted(connected) == ["excluded", "local", "remote"]
        assert list(config.servers) == ["local", "off"]
        assert await service.get_real_server_status() == {"local": "connected", "remote": "connected"}
        assert await service.list_tools_async() == {"local": ["local_lookup"], "remote": ["remote_lookup"]}
    finally:
        await service.shutdown()
    assert sorted(cleaned) == sorted(connected)


@pytest.mark.asyncio
async def test_cancelled_initialization_releases_partial_manager_and_allows_retry(monkeypatch):
    service = MCPManagerService()
    service.set_mcp_config(MCPConfig(servers={"local": MCPServerConfig(command="unused")}))
    manager = SimpleNamespace(
        connect_all=AsyncMock(side_effect=[asyncio.CancelledError(), None]),
        cleanup_all=AsyncMock(), active_servers=[],
    )
    monkeypatch.setattr("agents.mcp.MCPServerManager", Mock(return_value=manager))
    with pytest.raises(asyncio.CancelledError):
        await service.initialize()
    manager.cleanup_all.assert_awaited_once()
    assert service.manager is None and not service.is_initialized
    assert await service.initialize() == []
    await service.shutdown()