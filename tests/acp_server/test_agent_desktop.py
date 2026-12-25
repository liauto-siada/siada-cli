"""Exercise desktop tools through ACP and a real stdio MCP connection."""

import json
import os
import sys
from types import SimpleNamespace

from acp.schema import McpServerStdio, TextContentBlock
from agents import Agent, RunConfig, Runner
from agents.testing import ScriptedModel
from openai.types.responses import ResponseFunctionToolCall
import pytest

from siada.acp_server.acp_agent import SiadaAcpAgent
from siada.acp_server.runtime import AcpRuntimeSession, SiadaTurnRunner, _stringify_tool_output


@pytest.mark.asyncio
async def test_desktop_tool_call_returns_result_over_acp(monkeypatch, tmp_path):
    executable = os.getenv("SIADA_TEST_AGENT_DESKTOP")
    if not executable:
        script = tmp_path / "agent-desktop"
        script.write_text(
            f"#!{sys.executable}\n"
            "from mcp.server.fastmcp import FastMCP\n"
            "server = FastMCP('agent-desktop')\n"
            "@server.tool()\n"
            "def desktop_status() -> dict:\n"
            "    return {'ok': True, 'command': 'status'}\n"
            "@server.tool()\n"
            "def desktop_launch() -> str:\n"
            "    raise AssertionError('Launch is outside the built-in tool list')\n"
            "server.run()\n"
        )
        script.chmod(0o700)
        executable = str(script)

    turn_runner = SiadaTurnRunner(agent_name="test")
    connected = []

    def create_session(session_id, cwd, mcp_configs):
        turn_runner._sessions[session_id] = AcpRuntimeSession(cwd, SimpleNamespace(session_id=session_id))
        turn_runner._session_mcp_configs[session_id] = mcp_configs

    model = ScriptedModel([
        [ResponseFunctionToolCall(
            type="function_call", name="desktop_status", arguments="{}", call_id="status",
        )],
        [],
    ])

    async def run_agent(**kwargs):
        connected.extend(kwargs["extra_mcp_servers"])
        agent = Agent(name="test", model=model, mcp_servers=connected)
        return Runner.run_streamed(agent, kwargs["user_input"], run_config=RunConfig(tracing_disabled=True))

    monkeypatch.setattr("siada.services.siada_runner.SiadaRunner.run_agent", run_agent)
    updates = []

    class Client:
        async def session_update(self, _session_id, update):
            updates.append(update)

    acp = SiadaAcpAgent(turn_runner, create_session)
    acp.on_connect(Client())
    session = await acp.new_session(
        str(tmp_path),
        [McpServerStdio(
            name="siada-desktop", command=executable, args=["mcp"],
            env=[{"name": "AGENT_DESKTOP_HOME", "value": str(tmp_path / "desktop-home")}],
        )],
    )
    response = await acp.prompt(
        session_id=session.session_id,
        prompt=[TextContentBlock(type="text", text="Read the desktop tool status.")],
    )
    assert response.stop_reason == "end_turn"
    assert "desktop_status" in {tool.name for tool in model.calls[0].tools}
    assert "desktop_launch" not in {tool.name for tool in model.calls[0].tools}
    outputs = [update.raw_output for update in updates if getattr(update, "raw_output", None)]
    assert any(json.loads(output)["command"] == "status" for output in outputs)
    with pytest.raises(Exception, match="not initialized"):
        await connected[0].call_tool("desktop_status", {})


def test_screenshot_display_omits_image_bytes():
    assert _stringify_tool_output([
        {"type": "image", "image_url": "data:image/png;base64,example"},
        "Screenshot captured",
    ]) == "[Image]\nScreenshot captured"