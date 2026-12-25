"""Exercise Chrome ACP browser tool registration through Responses projection."""

from contextlib import AsyncExitStack
from unittest.mock import AsyncMock, MagicMock

import pytest
from acp.schema import HttpMcpServer
from agents import Agent, ModelSettings, RunContextWrapper
from agents.mcp import MCPServerStreamableHttp
from agents.tool import get_function_tool_origin
from mcp.types import Tool as MCPTool

from siada.acp_server.acp_agent import _mcp_servers_to_siada_configs
from siada.acp_server.runtime import SiadaTurnRunner
from siada.config.mcp_config import CHROME_ACP_BROWSER_MCP_NAME
from siada.provider.responses.responses_model import ResponsesModel
from siada.provider.token_counting import TokenCountingInfo, project_request_schemas


@pytest.mark.asyncio
@pytest.mark.parametrize(("server_name", "url", "is_chrome"), [
    ("browser", "http://127.0.0.1:4312/mcp?token=synthetic", True),
    ("browser", "https://other.example.test/mcp", False),
    ("other", "http://127.0.0.1:4313/mcp", False),
])
async def test_responses_keeps_chrome_browser_tool_defaults(monkeypatch, server_name, url, is_chrome):
    configs = _mcp_servers_to_siada_configs([
        HttpMcpServer(type="http", name=server_name, url=url, headers=[]),
    ])
    config, = configs
    assert config.name == (CHROME_ACP_BROWSER_MCP_NAME if is_chrome else None)

    monkeypatch.setattr(MCPServerStreamableHttp, "connect", AsyncMock())
    monkeypatch.setattr(MCPServerStreamableHttp, "list_tools", AsyncMock(return_value=[
        MCPTool(
            name="browser_read",
            inputSchema={
                "type": "object",
                "properties": {"tabId": {"type": "number"}, "offset": {"type": "number"}},
                "required": ["tabId"],
            },
        ),
    ]))
    runner = SiadaTurnRunner()
    runner._session_mcp_configs["test-session"] = configs
    async with AsyncExitStack() as stack:
        servers = await runner._connect_session_mcp("test-session", stack)
        agent = Agent(name="test", mcp_servers=servers, mcp_config={"convert_schemas_to_strict": True})
        tools = await agent.get_all_tools(RunContextWrapper(context=None))

    tool, = tools
    origin = get_function_tool_origin(tool)
    assert origin is not None
    assert (origin.mcp_server_name == CHROME_ACP_BROWSER_MCP_NAME) is is_chrome
    assert tool.strict_json_schema

    model = ResponsesModel("gpt-5.4", MagicMock())
    wire_tools = model._build_request_params(
        system_instructions=None,
        input="Read a synthetic browser tab.",
        model_settings=ModelSettings(),
        tools=tools,
        output_schema=None,
        handoffs=[],
        previous_response_id=None,
        conversation_id=None,
        prompt=None,
    )["tools"]
    wire_tool, = wire_tools
    assert wire_tool["name"] == "browser_read"
    if is_chrome:
        assert set(wire_tool) == {"type", "name", "description", "parameters"}
    else:
        assert wire_tool["strict"] is False
    assert wire_tool["parameters"] == tool.params_json_schema
    assert project_request_schemas(
        TokenCountingInfo("gpt-5.4", "responses", "siada_responses"), tools, [], None,
    )["tools"] == wire_tools