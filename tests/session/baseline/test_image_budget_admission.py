"""Run actual file tools and an MCP document reader through SDK admission."""

import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from agents import Agent, RunConfig, Runner
from agents.mcp import MCPServerStdio
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from agents.models.openai_responses import OpenAIResponsesModel
from mcp.types import CallToolResult, ImageContent, TextContent, Tool
from openai import AsyncOpenAI

from siada.agent_hub.context_filter.compaction_strategy import CompactionBudgetError
from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.services import compaction_recovery
from siada.provider.token_counting import token_counting_info_from_model
from siada.tools.agent import sub_agent_compaction_filter as subagent
from siada.tools.coder.file_operator import edit
from siada.tools.coder.native_file_tools import read_file
from tests.fixtures.compaction_images import png_data_url, synthetic_images
from tests.session.baseline.test_compaction_sdk_compatibility import offline_reply


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["read_file", "edit_file", "read_document"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("reject", [False, True])
@pytest.mark.parametrize("responses", [False, True], ids=["chat", "responses"])
async def test_admission_counts_images_from_real_tool_results(
    baseline, synthetic_images, monkeypatch, caplog, source, stream, reject, responses,
):
    path = synthetic_images["large"]
    context = SimpleNamespace(root_dir=str(path.parent), model_run_config=SimpleNamespace(supports_images=True))
    if source == "read_file":
        tools, servers = [read_file], []
        arguments = {"path": str(path)}
    elif source == "edit_file":
        tools, servers = [edit], []
        arguments = {"path": str(path), "command": "view"}
    else:
        tools = []
        server = MCPServerStdio(params={"command": "never-run"}, name="synthetic-docs")
        servers = [server]
        monkeypatch.setattr(server, "list_tools", AsyncMock(return_value=[
            Tool(name="read_document", description="Read a synthetic document.", inputSchema={"type": "object", "properties": {}}),
        ]))
        monkeypatch.setattr(server, "call_tool", AsyncMock(return_value=CallToolResult(content=[
            TextContent(type="text", text="Synthetic document contents."),
            ImageContent(type="image", mimeType="image/png", data=png_data_url(path).split(",", 1)[1]),
        ])))
        arguments = {}

    logger = logging.getLogger(__name__)
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(subagent, "logger", logger)
    monkeypatch.setattr(compaction_recovery, "logger", logger)
    captured = []

    def respond(request):
        body = json.loads(request.content)
        captured.append(body)
        return offline_reply(request, body, len(captured), responses=responses, tool_name=source, tool_arguments=json.dumps(arguments))

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://synthetic.invalid/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        model = OpenAIResponsesModel("gpt-5.4", client) if responses else OpenAIChatCompletionsModel("gpt-4o", client)
        agent = Agent(name="image-budget", instructions="# Inspect", model=model, tools=tools, mcp_servers=servers)
        info = token_counting_info_from_model(model)
        store = subagent.InMemorySession()
        config = SimpleNamespace(model_name=model.model, context_window=100_000)
        budget_filter = subagent.make_sub_agent_compaction_filter(config, store)
        observed = []

        async def filter_at_image_boundary(data):
            items = await store.get_items()
            if any(item.get("type") == "function_call_output" for item in items):
                details = {}
                count = calculate_tokens(model.model, items, tools=agent.tools, counting_info=info, diagnostics=details)
                count += calculate_tokens(model.model, agent.instructions, counting_info=info)
                assert details["image_tokens"] == 85
                limit = count - int(reject)
                config.context_window = (limit * 10 + 8) // 9
                observed.append((items, count, limit))
            return await budget_filter(data)

        run_config = RunConfig(
            tracing_disabled=True, session_input_callback=subagent.make_sub_agent_session_input_callback(store),
            call_model_input_filter=filter_at_image_boundary,
        )

        async def run():
            if not stream:
                return await Runner.run(agent, "Read the latest evidence.", context=context, session=store, run_config=run_config)
            result = Runner.run_streamed(agent, "Read the latest evidence.", context=context, session=store, run_config=run_config)
            async for _ in result.stream_events():
                pass
            return result

        if reject:
            with pytest.raises(CompactionBudgetError):
                await run()
            assert len(captured) == 1
            assert await store.get_items() == observed[0][0]
            _, budget, limit = observed[0]
            assert f"stage=request_budget_blocked request_tokens={budget} request_limit={limit} protocol={info.protocol}" in caplog.text
        else:
            assert (await run()).final_output == "done"
            assert len(captured) == 2
        assert len(observed) == 1
        output = next(item["output"] for item in observed[0][0] if item.get("type") == "function_call_output")
        picture = next(part for part in output if part["type"] == "input_image")
        image_type = "png" if servers else "jpeg"
        assert picture["image_url"].startswith(f"data:image/{image_type};base64,")
        if not reject:
            if responses:
                sent = next(item["output"] for item in captured[1]["input"] if item.get("type") == "function_call_output")
                assert picture in sent
            else:
                sent = next(item["content"] for item in captured[1]["messages"] if item["role"] == "tool")
                assert {"type": "image_url", "image_url": {"url": picture["image_url"], "detail": "auto"}} in sent
        if servers:
            server.call_tool.assert_awaited_once()
            assert any(part.get("text") == "Synthetic document contents." for part in output)

    log = next(record.getMessage() for record in caplog.records if "[CTX-BUILD][subagent]" in record.getMessage())
    assert "user_images=0 tool_images=1" in log
    assert f"budget_tokens={observed[0][1]} request_limit={observed[0][2]}" in log
    assert "image_tokens=85" in log
    assert str(path) not in log and picture["image_url"] not in log and "Synthetic document contents" not in log