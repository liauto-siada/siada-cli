import copy
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from agents.decorators import function_tool
from google import genai
from google.genai import types
from openai import AsyncOpenAI

from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.gemini import GeminiModel
from siada.provider.gemini.transport import GeminiTransport
from siada.provider.gemini.stream_handler import GeminiResponseAssembly
from siada.provider.responses.responses_model import ResponsesModel
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from siada.support.provider_metadata import without_provider_metadata
from siada.services.effective_context_session import EffectiveContextSession

from test_effective_context_session import run_bridge


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_effective_context_checkpoint_and_new_model_preserve_native_chain(baseline, stream):
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    raw_steps = [
        [{"text": "step one", "thoughtSignature": "dGV4dA=="}, {"functionCall": {"name": "lookup", "args": {"value": 1}}, "thoughtSignature": "Zmlyc3Q="}],
        [{"functionCall": {"name": "lookup", "args": {"value": 2}}, "thoughtSignature": "c2Vjb25k"}],
        [{"text": "final", "thoughtSignature": "ZmluYWw="}],
    ]

    class Transport(GeminiTransport):
        def __init__(self, steps):
            super().__init__()
            self.steps = list(steps)
            self.requests = []

        async def generate(self, model, contents, config):
            self.requests.append(copy.deepcopy(contents))
            return types.GenerateContentResponse.model_validate({"candidates": [{"content": {"role": "model", "parts": self.steps.pop(0)}, "finishReason": "STOP"}]})

        async def stream(self, model, contents, config):
            yield await self.generate(model, contents, config)

    executed = []

    @function_tool
    def lookup(value: int) -> str:
        executed.append(value)
        return str(value)

    transport = Transport(raw_steps)
    model = GeminiModel("gemini-3.5-flash", transport=transport)
    result = await run_bridge(baseline, session, model, stream=stream, tools=[lookup])
    assert result.final_output == "final"
    assert executed == [1, 2]
    assert transport.requests[2][1].parts[0].thought_signature == b"text"
    assert transport.requests[2][1].parts[1].thought_signature == b"first"
    assert transport.requests[2][3].parts[0].thought_signature == b"second"
    saved = store.get_checkpoint_snapshot_sync()
    await store.append_context_items([{"role": "user", "content": "abandoned"}], message_ids=["later"])
    store.restore_checkpoint_sync(saved["history_items"], saved["context_snapshot"], expected_version=store.get_context_snapshot_sync()["context_version"], before_commit=lambda: None)
    fresh_transport = Transport([[{"text": "next"}]])
    fresh_model = GeminiModel("gemini-3.5-flash", transport=fresh_transport)
    fresh_bridge = EffectiveContextSession(store)
    await run_bridge(baseline, session, fresh_model, stream=stream, input="next user", bridge=fresh_bridge)
    request = fresh_transport.requests[0]
    assert request[1].parts[0].thought_signature == b"text"
    assert request[3].parts[0].thought_signature == b"second"
    assert request[5].parts[0].thought_signature == b"final"
    assert not any(part.text == "abandoned" for content in request for part in content.parts)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("strategy_type", [SummarizeWithHeaderCompaction, TurnPruneSummaryCompaction])
@pytest.mark.parametrize("jsonl", [False, True], ids=["json", "jsonl"])
async def test_effective_context_compacts_standard_items_and_replays_retained_signatures(
    baseline, monkeypatch, stream, strategy_type, jsonl,
):
    from siada.agent_hub.context_filter.api_message_transfer_filter import ApiMessageTransferFilter

    session = baseline.session()
    session.siada_config.llm_config.model_name = "gemini-3.5-flash"
    store = session.openai_session
    origin = {"provider": "google", "model": "gemini-3.5-flash", "backend": "gemini_api"}
    history = []
    for turn in range(9):
        assembly = GeminiResponseAssembly(origin)
        assembly.add(types.GenerateContentResponse.model_validate({
            "candidates": [{"content": {"role": "model", "parts": [
                {"text": f"answer {turn}", "thoughtSignature": "dGV4dA=="},
                {"functionCall": {"name": "lookup", "args": {"value": turn}}, "thoughtSignature": "dG9vbA=="},
                {"text": "", "thoughtSignature": "dGFpbA=="},
            ]}, "finishReason": "STOP"}],
        }))
        items = [item.model_dump(mode="json", exclude_unset=True) for item in assembly.finalize()]
        history.extend([
            {"role": "user", "content": f"old task {turn}"}, *items,
            {"type": "function_call_output", "call_id": items[1]["call_id"], "output": f"old result {turn}"},
        ])
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    if jsonl:
        store.migrate_to_jsonl_sync()
    strategy = strategy_type(recent_tokens=1)
    monkeypatch.setattr(strategy, "call_llm_to_compact", AsyncMock(return_value="<context>Continue the task.</context>"))
    compactions = []

    async def compact_once(_filter, **kwargs):
        if compactions:
            return kwargs["real_api_messages"]
        if _filter._compaction_event is not None:
            await _filter._compaction_event.start_async(type(strategy).__name__)
        result = await strategy.compact(kwargs["model_config"], kwargs["real_api_messages"])
        assert result.compacted
        compactions.append(copy.deepcopy(result.messages))
        return result.messages

    monkeypatch.setattr(ApiMessageTransferFilter, "_try_compact_real_api_messages", compact_once)

    class Transport(GeminiTransport):
        def __init__(self):
            super().__init__()
            self.requests = []

        async def generate(self, model, contents, config):
            self.requests.append(copy.deepcopy(contents))
            return types.GenerateContentResponse.model_validate({
                "candidates": [{"content": {"role": "model", "parts": [
                    {"text": "done", "thoughtSignature": "ZmluYWw="},
                ]}, "finishReason": "STOP"}],
            })

        async def stream(self, model, contents, config):
            yield await self.generate(model, contents, config)

    transport = Transport()
    model = GeminiModel("gemini-3.5-flash", transport=transport)
    result = await run_bridge(baseline, session, model, stream=stream)
    assert result.final_output == "done"
    assert len(compactions) == 1
    assert baseline.conversation_items(store.get_context_snapshot_sync()["items"][:-1]) == compactions[0]
    assert (await store.get_history_items())[:len(history)] == history
    retained_ids = {item.get("id") for item in compactions[0]}
    retained_calls = [item for item in history if item.get("type") == "function_call" and item["id"] in retained_ids]
    native_calls = [part for content in transport.requests[0] for part in content.parts if part.function_call]
    assert [part.function_call.args for part in native_calls] == [json.loads(item["arguments"]) for item in retained_calls]
    assert all(part.thought_signature == b"tool" for part in native_calls)
    native_text = [part for content in transport.requests[0] for part in content.parts if part.thought_signature and part.function_call is None]
    assert native_text and {part.thought_signature for part in native_text} == {b"text", b"tail"}
    assert len(without_provider_metadata(compactions[0])) < len(history)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_effective_context_model_switch_imports_history_and_preserves_checkpoint(baseline, stream):
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    executed = []

    @function_tool
    def lookup(value: int) -> str:
        executed.append(value)
        return str(value)

    previous_model = baseline.model(session, [
        [baseline.call("foreign-call", "lookup", {"value": 1})],
        [baseline.text("old final", "foreign-final")],
    ])
    await run_bridge(baseline, session, previous_model, input="old user", stream=stream, tools=[lookup])
    imported = copy.deepcopy(store.get_context_snapshot_sync()["items"])
    assert executed == [1]
    assert all("provider_data" not in item for item in imported)

    class Transport(GeminiTransport):
        def __init__(self, steps):
            super().__init__()
            self.steps = list(steps)
            self.requests = []

        async def generate(self, model, contents, config):
            self.requests.append(copy.deepcopy(contents))
            return types.GenerateContentResponse.model_validate({
                "candidates": [{"content": {"role": "model", "parts": self.steps.pop(0)}, "finishReason": "STOP"}],
            })

        async def stream(self, model, contents, config):
            yield await self.generate(model, contents, config)

    transport = Transport([
        [{"functionCall": {"name": "lookup", "args": {"value": 2}}, "thoughtSignature": "bmV3"}],
        [{"text": "final", "thoughtSignature": "ZmluYWw="}],
    ])
    model = GeminiModel("gemini-3.5-flash", transport=transport)
    result = await run_bridge(baseline, session, model, input="new user", stream=stream, tools=[lookup])
    assert result.final_output == "final"
    assert executed == [1, 2]
    imported_part = transport.requests[0][1].parts[0].model_dump(mode="json", by_alias=True, exclude_none=True)
    assert imported_part == {
        "functionCall": {"name": "lookup", "args": {"value": 1}},
        "thoughtSignature": "skip_thought_signature_validator",
    }
    assert transport.requests[0][2].parts[0].function_response.response == {"output": "1"}
    assert transport.requests[1][5].parts[0].thought_signature == b"new"
    saved = store.get_checkpoint_snapshot_sync()
    assert saved["context_snapshot"]["items"][:len(imported)] == imported
    assert saved["history_items"][:len(imported)] == imported
    await store.append_context_items(
        [{"role": "user", "content": "abandoned"}], message_ids=["abandoned"],
    )
    store.restore_checkpoint_sync(
        saved["history_items"], saved["context_snapshot"],
        expected_version=store.get_context_snapshot_sync()["context_version"], before_commit=lambda: None,
    )
    fresh_transport = Transport([[{"text": "next"}]])
    fresh_model = GeminiModel("gemini-3.5-flash", transport=fresh_transport)
    await run_bridge(
        baseline, session, fresh_model, input="after restore", stream=stream, bridge=EffectiveContextSession(store),
    )
    request = fresh_transport.requests[0]
    assert request[1].parts[0].model_dump(mode="json", by_alias=True, exclude_none=True) == imported_part
    assert request[5].parts[0].thought_signature == b"new"
    assert request[7].parts[0].thought_signature == b"final"
    assert not any(part.text == "abandoned" for content in request for part in content.parts)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True], ids=["run", "streamed"])
@pytest.mark.parametrize("with_tool", [False, True], ids=["text", "tool"])
async def test_persisted_gemini_history_is_portable_on_responses_and_remains_native_on_return(
    baseline, monkeypatch, stream, with_tool,
):
    monkeypatch.delenv("SIADA_RESPONSES_STRIP_ITEM_IDS", raising=False)
    session = baseline.session()
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    gemini_name = "gemini-4-argon"
    sol_name = "gpt-6.2-sol"
    gemini_requests = []
    responses_requests = []

    @function_tool
    def lookup(value: int) -> str:
        return str(value)

    thought = {"text": "Gemini thought", "thought": True}
    answer = {"text": "Gemini answer", "thoughtSignature": "dGV4dA=="}
    call = {"functionCall": {"name": "lookup", "args": {"value": 7}}, "thoughtSignature": "dG9vbA=="}
    gemini_replies = [[thought, call], [answer]] if with_tool else [[thought, answer]]
    gemini_replies.append([{"text": "Gemini again"}])

    def respond_gemini(request: httpx.Request) -> httpx.Response:
        gemini_requests.append(json.loads(request.content))
        method = "streamGenerateContent" if stream else "generateContent"
        assert request.url.path == f"/v1beta/models/{gemini_name}:{method}"
        response = {"candidates": [{"content": {"role": "model", "parts": gemini_replies.pop(0)}, "finishReason": "STOP"}]}
        if stream:
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=f"data: {json.dumps(response)}\n\n")
        return httpx.Response(200, json=response)

    def respond_sol(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/responses"
        responses_requests.append(json.loads(request.content))
        response = {
            "id": "resp_sol", "object": "response", "created_at": 1, "model": sol_name,
            "status": "completed", "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
            "output": [{"id": "msg_sol", "type": "message", "role": "assistant", "status": "completed",
                        "content": [{"type": "output_text", "text": "Sol answer", "annotations": []}]}],
        }
        if stream:
            event = {"type": "response.completed", "sequence_number": 0, "response": response}
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=f"data: {json.dumps(event)}\n\n")
        return httpx.Response(200, json=response)

    google_client = genai.Client(vertexai=False, api_key="synthetic-key", http_options=types.HttpOptions(
        base_url="https://gemini.example", httpx_async_client=httpx.AsyncClient(
            transport=httpx.MockTransport(respond_gemini), trust_env=False,
        ),
    ))
    try:
        gemini = GeminiModel(gemini_name, client=google_client)
        session.siada_config.llm_config.model_name = gemini_name
        result = await run_bridge(baseline, session, gemini, input="Gemini prompt", stream=stream, tools=[lookup])
        assert result.final_output == "Gemini answer"
        saved = store.get_checkpoint_snapshot_sync()
        history = saved["context_snapshot"]["items"]
        assert history[1]["type"] == "reasoning" and "gemini" in history[1]["provider_data"]

        async with AsyncOpenAI(
            api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond_sol), trust_env=False),
        ) as openai_client:
            transport = DefaultResponsesTransport()
            monkeypatch.setattr(transport, "_get_client", lambda: openai_client)
            sol = ResponsesModel(sol_name, transport)
            session.siada_config.llm_config.model_name = sol_name
            result = await run_bridge(baseline, session, sol, input="Sol prompt", stream=stream)
        assert result.final_output == "Sol answer"

        (wire,) = responses_requests
        assert wire["model"] == sol_name and wire.get("stream", False) is stream
        assert "instructions" not in wire
        expected = [{"role": "developer", "content": "# Context"}, history[0]]
        if with_tool:
            saved_call, saved_result = history[2:4]
            expected.extend([
                {"type": "function_call", "call_id": saved_call["call_id"], "name": "lookup", "arguments": '{"value": 7}'},
                {"type": "function_call_output", "call_id": saved_call["call_id"], "output": "7"},
            ])
            assert saved_result == expected[-1]
        expected.extend([
            {"type": "message", "role": "assistant", "content": "Gemini answer"},
            {"role": "user", "content": "Sol prompt"},
        ])
        assert wire["input"] == expected
        assert store.get_context_snapshot_sync()["items"][:len(history)] == history
        assert (await store.get_history_items())[:len(saved["history_items"])] == saved["history_items"]

        session.siada_config.llm_config.model_name = gemini_name
        result = await run_bridge(baseline, session, gemini, input="Gemini again prompt", stream=stream)
        assert result.final_output == "Gemini again"
        replayed = [part for content in gemini_requests[-1]["contents"] for part in content["parts"]]
        assert answer in replayed
        if with_tool:
            assert call in replayed
        assert not gemini_replies
    finally:
        await google_client.aio.aclose()
        google_client.close()
