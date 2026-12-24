"""Exercise recovery through real SDK runners and offline HTTP serialization."""

import copy
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from agents import Agent, RunConfig, Runner, function_tool
from agents.models.openai_chatcompletions import OpenAIChatCompletionsModel
from agents.models.openai_responses import OpenAIResponsesModel
from openai import AsyncOpenAI
from openai.types.responses.easy_input_message_param import EasyInputMessageParam
from pydantic import TypeAdapter

from siada.agent_hub.context_filter import compaction_threshold as threshold
from siada.agent_hub.context_filter.compaction_strategy import CompactionBudgetError, CompactionStrategy
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.provider.default.chat_completions import DefaultOpenAIChatCompletionsModel
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.reasoning_replay import should_replay_reasoning_content
from siada.provider.responses.responses_model import ResponsesModel
from siada.provider.token_counting import token_counting_info_from_model
from siada.services import compaction_recovery as recovery
from siada.services.background_task_state import record_launch, stage_resume
from siada.services.session_runtime_state import apply_state, empty_state, save_context
from siada.services.siada_runner import SiadaRunner
from siada.support.slash_commands import SlashCommands
from siada.tools.agent import sub_agent_compaction_filter as subagent
from siada.tools.todo.models import TodoItem
from tests.session.baseline.test_compaction_runtime_recovery import configure_compaction, state_sources
from tests.session.baseline.test_default_context_cutover import run_default


def offline_reply(request, body, turn, *, responses, tool_name="continue_work", tool_arguments='{"value":"once"}'):
    """Simulate a tool turn, its final reply, and a subsequent user turn."""
    call = turn == 1
    if responses:
        output = [{
            "id": "fc_synthetic", "type": "function_call", "call_id": "call-current",
            "name": tool_name, "arguments": tool_arguments, "status": "completed",
        }] if call else [{
            "id": f"msg_synthetic_{turn}", "type": "message", "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": "done", "annotations": []}],
        }]
        result = {
            "id": f"resp_synthetic_{turn}", "created_at": 1, "object": "response",
            "model": body["model"], "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": body["tools"], "output": output,
            "usage": {
                "input_tokens": 10, "output_tokens": 5, "total_tokens": 15,
                "input_tokens_details": {"cached_tokens": 0},
                "output_tokens_details": {"reasoning_tokens": 0},
            },
        }
        if body.get("stream"):
            event = {"type": "response.completed", "sequence_number": 0, "response": result}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n", request=request)
        return httpx.Response(200, json=result, request=request)

    message = {"role": "assistant", "content": None if call else "done"}
    if call:
        message["tool_calls"] = [{
            "id": "call-current", "type": "function",
            "function": {"name": tool_name, "arguments": tool_arguments},
        }]
    choice = {"index": 0, "finish_reason": "tool_calls" if call else "stop"}
    result = {"id": f"chatcmpl-synthetic-{turn}", "created": 1, "model": body["model"]}
    if body.get("stream"):
        if call:
            message["tool_calls"][0]["index"] = 0
        result.update(object="chat.completion.chunk", choices=[dict(choice, delta=message)])
        return httpx.Response(200, headers={"content-type": "text/event-stream"},
                              content=f"data: {json.dumps(result)}\n\ndata: [DONE]\n\n", request=request)
    result.update(object="chat.completion", choices=[dict(choice, message=message)])
    return httpx.Response(200, json=result, request=request)


def request_items(body, *, responses):
    return body["input"] if responses else body["messages"]


def assert_tool_pair(items, call_id, *, responses):
    if responses:
        calls = [item for item in items if item.get("type") == "function_call" and item["call_id"] == call_id]
        outputs = [item for item in items if item.get("type") == "function_call_output" and item["call_id"] == call_id]
    else:
        calls = [item for item in items if any(call["id"] == call_id for call in item.get("tool_calls", []))]
        outputs = [item for item in items if item.get("role") == "tool" and item["tool_call_id"] == call_id]
    assert len(calls) == len(outputs) == 1
    assert items.index(outputs[0]) == items.index(calls[0]) + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("oversized_schema", [False, True])
async def test_subagent_responses_file_url_counts_tool_schema_before_http(baseline, stream, oversized_schema):
    captured = []

    def respond(request):
        assert request.url.path == "/v1/responses"
        body = json.loads(request.content)
        captured.append(body)
        return offline_reply(request, body, 2, responses=True)

    @function_tool(description_override=" x" * 1_100 if oversized_schema else "Look up a value.")
    def lookup(value: str) -> str:
        return value

    file_part = {"type": "input_file", "file_url": "https://sdk.example/document.pdf"}
    items = [{"role": "user", "content": [{"type": "input_text", "text": "Read the document."}, file_part]}]
    store = subagent.InMemorySession()
    config = SimpleNamespace(model_name="gpt-5.4", context_window=1_000)

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://sdk.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        model = OpenAIResponsesModel(config.model_name, client)
        info = token_counting_info_from_model(model)
        diagnostics = {}
        assert calculate_tokens(info.model_name, items, counting_info=info, diagnostics=diagnostics) < 900
        assert diagnostics["tokenizer_source"] == "char_fallback:json/4"
        tool_tokens = CompactionStrategy.calculate_fixed_overhead(None, tools=[lookup], counting_info=info)
        assert (tool_tokens > 900) is oversized_schema
        agent = Agent(name="child", instructions="# Test", model=model, tools=[lookup])
        run_config = RunConfig(
            tracing_disabled=True,
            session_input_callback=subagent.make_sub_agent_session_input_callback(store),
            call_model_input_filter=subagent.make_sub_agent_compaction_filter(config, store),
        )

        async def run():
            if not stream:
                return await Runner.run(agent, items, session=store, run_config=run_config)
            result = Runner.run_streamed(agent, items, session=store, run_config=run_config)
            async for _ in result.stream_events():
                pass
            return result

        if oversized_schema:
            with pytest.raises(CompactionBudgetError, match=r"Original request exceeds.* > 900"):
                await run()
            assert not captured
            assert await store.get_items() == items
        else:
            assert (await run()).final_output == "done"
            assert len(captured) == 1
            assert captured[0]["input"][0]["content"][-1] == file_part
            assert captured[0]["tools"][0]["parameters"] == lookup.params_json_schema


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["sdk_responses", "default_responses", "sdk_chat", "default_chat"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("path", ["automatic", "manual", "prepared_tool_history", "subagent"])
async def test_recovery_runs_through_real_sdk_and_http(baseline, monkeypatch, provider, stream, path):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    context = baseline.context(session)
    context.todos = [TodoItem(content="Verify SDK compatibility", active_form="Verifying SDK compatibility", status="in_progress")]
    context.is_subagent = path == "subagent"
    record_launch(context, "prior-sdk-task", "Observe earlier background work")
    if path != "subagent":
        save_context(context)
        state, _ = stage_resume(store, empty_state(session.session_id))
        apply_state(context, state)
    responses = provider.endswith("responses")
    captured = []

    def respond(request):
        assert request.url.host == "sdk.example"
        assert request.url.path == ("/v1/responses" if responses else "/v1/chat/completions")
        body = json.loads(request.content)
        captured.append(body)
        # Serialization must strip program provenance without deleting messages.
        assert "provider_data" not in json.dumps(body)
        assert "siada_compaction" not in json.dumps(body)
        return offline_reply(request, body, len(captured), responses=responses)

    calls = []

    @function_tool
    def continue_work(value: str) -> str:
        """Record a synthetic action after recovery admission."""
        calls.append(value)
        session.siada_config.auto_compact = False
        if path == "subagent":
            monkeypatch.setattr(threshold, "COMPACTION_HEADROOM_TOKENS", 0)
        return "completed once"

    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    if path == "subagent":
        store = subagent.InMemorySession()
        await store.add_items(history)
    elif path == "manual":
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: Agent(name="cached", instructions="# Test")})
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert not io.print_error.called
        session.siada_config.auto_compact = False
    elif path == "prepared_tool_history":
        retained = [
            {"type": "function_call", "call_id": "call-retained", "name": "continue_work", "arguments": '{"value":"earlier"}'},
            {"type": "function_call_output", "call_id": "call-retained", "output": "already completed"},
            {"role": "user", "content": "Continue without repeating earlier work."},
        ]
        items = SummarizeWithHeaderCompaction().create_compressed_message_history("<context>Continue verification.</context>", retained)
        prepared_items = recovery.append_runtime_snapshot(items, context, instructions="# Test")
        original = copy.deepcopy(prepared_items)
        await store.replace_context_items(prepared_items, expected_version=0)
        session.siada_config.auto_compact = False

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://sdk.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        if provider == "sdk_responses":
            model = OpenAIResponsesModel("gpt-4o", client)
        elif provider == "default_responses":
            transport = DefaultResponsesTransport()
            monkeypatch.setattr(transport, "_get_client", lambda: client)
            model = ResponsesModel("gpt-4o", transport)
        elif provider == "sdk_chat":
            model = OpenAIChatCompletionsModel("gpt-4o", client)
        else:
            model = DefaultOpenAIChatCompletionsModel("gpt-4o", SimpleNamespace(get_client=lambda: client), should_replay_reasoning_content)

        async def run(input):
            if path != "subagent":
                return await run_default(baseline, session, model, stream=stream, context=context,
                                         input=input, tools=[continue_work], hooks=SiadaRunHooks(processors=[]))
            agent = Agent(name="child", instructions="# Test", model=model, tools=[continue_work])
            config = RunConfig(
                tracing_disabled=True,
                session_input_callback=subagent.make_sub_agent_session_input_callback(store),
                call_model_input_filter=subagent.make_sub_agent_compaction_filter(session.siada_config.llm_config, store),
            )
            kwargs = dict(input=input, context=context, session=store, run_config=config, max_turns=4)
            if stream:
                result = Runner.run_streamed(agent, **kwargs)
                async for _ in result.stream_events():
                    pass
                return result
            return await Runner.run(agent, **kwargs)

        result = await run([])
        assert result.final_output == "done"
        assert calls == ["once"]
        assert len(captured) == 2
        committed = await store.get_items()
        sources = state_sources(committed)
        assert sources["todo"]["content"] == [item.model_dump() for item in context.todos]
        assert sources["todo"]["scope"] == ("subagent" if path == "subagent" else "session")
        before = copy.deepcopy(committed)
        result = await run("Continue verification.")
        assert result.final_output == "done"
        assert calls == ["once"]
        assert before == committed

    assert len(captured) == 3
    for index, body in enumerate(captured):
        assert body.get("stream", False) is stream
        items = request_items(body, responses=responses)
        text = json.dumps(items)
        assert text.count("# Task Checkpoint Continuation") == 1
        assert text.count("# Current Runtime State After Compaction") == 1
        assert "Verify SDK compatibility" in text
        assert "task_id=prior-sdk-task" in text
        if path != "subagent":
            assert text.count("[Session resume notice]") == 1
            assert "not_restored_by_resume" in text
        if responses:
            assert body["instructions"] == "# Test"
            checkpoint = next(item for item in items if "# Task Checkpoint Continuation" in json.dumps(item))
            snapshot = next(item for item in items if "# Current Runtime State After Compaction" in json.dumps(item))
            TypeAdapter(EasyInputMessageParam).validate_python(checkpoint)
            TypeAdapter(EasyInputMessageParam).validate_python(snapshot)
            assert checkpoint["role"] == snapshot["role"] == "user"
            assert checkpoint["content"][0]["type"] == "input_text"
            assert isinstance(snapshot["content"], str)
        else:
            assert items[0] == {"role": "system", "content": "# Test"}
            assert all(item["role"] == "user" for item in items if "# Task Checkpoint Continuation" in json.dumps(item) or "# Current Runtime State After Compaction" in json.dumps(item))
        if index:
            assert_tool_pair(items, "call-current", responses=responses)
        if path == "prepared_tool_history":
            assert_tool_pair(items, "call-retained", responses=responses)
    assert state_sources(await store.get_items()) == sources
    if path != "subagent":
        assert (await store.get_history_items())[:len(history)] == history
    if path == "prepared_tool_history":
        assert prepared_items == original
        assert state_sources(original) == sources
        completion.assert_not_awaited()
    else:
        completion.assert_awaited_once()
