"""Offline recovery of inference failures before SDK tool execution."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agents import Agent, RunConfig, Runner, function_tool
from agents.exceptions import ModelBehaviorError
from openai import APIError, APIStatusError, AsyncOpenAI

from siada.provider import retry
from siada.provider.default.chat_completions import DefaultOpenAIChatCompletionsModel
from siada.services import garbled_output
from siada.services.model_wrapper import ModelWrapper
from siada.tools.agent.sub_agent_compaction_filter import InMemorySession


_KV_MESSAGE = (
    "Decode transfer failed for request rank=0 with exception "
    "KVTransferError(bootstrap_room=1): Failed to get kvcache from "
    "prefill instance, it might be dead"
)


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from siada.provider import models_dev

    monkeypatch.setattr(models_dev, "refresh_cache_bg", Mock())
    monkeypatch.setattr(garbled_output, "is_garbled_output", AsyncMock(return_value=False))
    sleep = AsyncMock()
    monkeypatch.setattr(retry.asyncio, "sleep", sleep)
    monkeypatch.setattr(retry.random, "uniform", lambda *_: 0)
    return sleep


@pytest.mark.parametrize("body", [
    None, _KV_MESSAGE, {"message": _KV_MESSAGE},
    {"error": {"message": _KV_MESSAGE, "type": "server_error"}},
])
def test_kv_transfer_sse_errors_are_retryable(body):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=body)
    assert retry.is_retryable_model_error(error, "lpai-glm-5.3")


@pytest.mark.parametrize("body", [
    {"message": _KV_MESSAGE, "code": "insufficient_quota", "type": "server_error"},
    {"message": _KV_MESSAGE, "code": "invalid_request_error"},
    {"message": _KV_MESSAGE, "type": "authentication_error"},
    {"message": "Invalid input: " + _KV_MESSAGE},
])
def test_kv_matching_does_not_override_request_errors(body):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=body)
    assert not retry.is_retryable_model_error(error, "lpai-glm-5.3")


@pytest.mark.parametrize("status", [400, 401, 404])
def test_kv_matching_preserves_nonretryable_http_status(status):
    error = APIStatusError(
        _KV_MESSAGE,
        response=httpx.Response(status, request=httpx.Request("POST", "https://model.test")),
        body={"message": _KV_MESSAGE},
    )
    assert not retry.is_retryable_model_error(error, "lpai-glm-5.3")


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name", [
    None, "other-model", "glm-5.3", "lpai-glm-5.3-flash",
])
@pytest.mark.parametrize("streamed", [False, True])
async def test_kv_special_retry_does_not_apply_to_other_models(model_name, streamed, offline):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=None)
    calls = Mock()

    async def call():
        calls()
        raise error

    async def stream():
        await call()
        yield

    assert not retry.is_retryable_model_error(error, model_name)
    with pytest.raises(APIError):
        if streamed:
            [event async for event in retry.retry_model_stream(stream, model_name=model_name)]
        else:
            await retry.retry_model_call(call, model_name=model_name)
    calls.assert_called_once()
    offline.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("model_name,delay", [
    ("lpai-glm-5.3", 5), ("other-model", 1), (None, 1),
])
async def test_http_500_retains_normal_backoff_outside_glm(model_name, delay, offline):
    error = APIStatusError(
        _KV_MESSAGE,
        response=httpx.Response(500, request=httpx.Request("POST", "https://model.test")),
        body={"message": _KV_MESSAGE},
    )
    call = AsyncMock(side_effect=[error, "ok"])
    assert await retry.retry_model_call(call, model_name=model_name) == "ok"
    offline.assert_awaited_once_with(delay)


@pytest.mark.asyncio
async def test_kv_retries_close_streams_before_longer_backoff(offline):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=None)
    closed = []
    calls = []

    async def stream():
        attempt = len(calls)
        calls.append(attempt)
        try:
            yield {"type": "response.created"}
            raise error
        finally:
            closed.append(attempt)

    async def backoff(delay):
        assert len(closed) == len(calls)

    offline.side_effect = backoff
    with pytest.raises(APIError) as caught:
        [event async for event in retry.retry_model_stream(stream, model_name="lpai-glm-5.3")]
    assert caught.value is error
    assert closed == [0, 1, 2]
    assert [call.args[0] for call in offline.await_args_list] == [5, 10]


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", [
    "response.output_text.delta", "response.function_call_arguments.delta",
])
async def test_kv_failures_do_not_replay_exposed_answers_or_tools(event_type, offline):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=None)
    calls = Mock()

    async def stream():
        calls()
        yield {"type": event_type, "delta": "synthetic"}
        raise error

    with pytest.raises(APIError):
        [event async for event in retry.retry_model_stream(stream, model_name="lpai-glm-5.3")]
    calls.assert_called_once()
    offline.assert_not_awaited()


@pytest.mark.parametrize("message", sorted(retry._EMPTY_LENGTH_MESSAGES))
def test_empty_length_retry_is_scoped_to_glm(message):
    error = ModelBehaviorError(message)
    assert retry.is_retryable_model_error(error, "lpai-glm-5.3")
    assert not retry.is_retryable_model_error(error, "other-model")
    assert not retry.is_retryable_model_error(ModelBehaviorError("unrelated"), "lpai-glm-5.3")


@pytest.mark.asyncio
@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("failure", ["kv", "empty_length", "empty_call_id"])
async def test_real_chat_runner_recovers_without_executing_invalid_calls(
    streamed, failure, offline,
):
    requests = []
    executed = []

    @function_tool
    def record_tool(note: str) -> str:
        """Record a synthetic tool invocation."""
        executed.append(note)
        return "recorded"

    def handler(request):
        requests.append(json.loads(request.content))
        attempt = len(requests) - 1
        if attempt == 0 and failure == "kv":
            body = {"error": {"message": _KV_MESSAGE, "type": "server_error"}}
            if streamed:
                return httpx.Response(
                    200, headers={"content-type": "text/event-stream"},
                    content=f"data: {json.dumps(body)}\n\n",
                )
            return httpx.Response(500, json=body)
        call_id = "" if attempt == 0 and failure == "empty_call_id" else "call-synthetic"
        message = {"role": "assistant", "content": None}
        finish = "tool_calls"
        if attempt == 0 and failure == "empty_length":
            finish = "length"
        elif attempt < 2:
            message["tool_calls"] = [{
                "id": call_id, "type": "function",
                "function": {"name": "record_tool", "arguments": '{"note":"fresh"}'},
            }]
        else:
            message["content"] = "recovered"
            finish = "stop"
        body = {
            "id": "chatcmpl-synthetic", "created": 1, "model": "lpai-glm-5.3",
            "object": "chat.completion",
            "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        }
        if not streamed:
            return httpx.Response(200, json=body)
        delta = dict(message)
        if "tool_calls" in delta:
            delta["tool_calls"] = [dict(delta["tool_calls"][0], index=0)]
        body["object"] = "chat.completion.chunk"
        body["choices"][0] = {"index": 0, "delta": delta, "finish_reason": finish}
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(body)}\n\ndata: [DONE]\n\n",
        )

    session = InMemorySession()
    async with AsyncOpenAI(
        api_key="synthetic", base_url="https://model.test/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    ) as client:
        model = DefaultOpenAIChatCompletionsModel(
            "lpai-glm-5.3", SimpleNamespace(get_client=lambda: client),
            should_replay_reasoning_content=lambda *_: False,
        )
        agent = Agent(name="InferenceRetryTest", model=ModelWrapper(model), tools=[record_tool])
        kwargs = dict(input="start", session=session, run_config=RunConfig(tracing_disabled=True))
        if streamed:
            result = Runner.run_streamed(agent, **kwargs)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, **kwargs)
    assert result.final_output == "recovered"
    assert executed == ["fresh"]
    assert len(requests) == 3
    # Runner also yields to its stream consumer with asyncio.sleep(0).
    delays = [call.args[0] for call in offline.await_args_list if call.args[0] > 0]
    assert delays == [5 if failure == "kv" else 1]
    for item in await session.get_items():
        if item.get("type") == "function_call":
            assert item["call_id"] == "call-synthetic"
    assert requests[0] == requests[1]


@pytest.mark.asyncio
async def test_cancellation_during_kv_backoff_does_not_start_another_request(offline):
    error = APIError(_KV_MESSAGE, request=httpx.Request("POST", "https://model.test"), body=None)
    call = AsyncMock(side_effect=error)
    offline.side_effect = asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await retry.retry_model_call(call, model_name="lpai-glm-5.3")
    call.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_id", [None, "", "   "])
async def test_invalid_tool_ids_exhaust_one_retry_budget(missing_id, offline):
    response = SimpleNamespace(output=[{
        "type": "function_call", "name": "synthetic_tool",
        "call_id": missing_id, "arguments": "{}",
    }])
    call = AsyncMock(return_value=response)
    wrapped = SimpleNamespace(
        get_response=call, raw_model_name="lpai-glm-5.3", model="wire-alias",
    )
    admission = AsyncMock()
    wrapper = ModelWrapper(ModelWrapper(wrapped), before_request=admission)
    with pytest.raises(retry.InvalidModelToolCallError):
        await wrapper.get_response(
            system_instructions=None, input=[], model_settings=None, tools=[],
            output_schema=None, handoffs=[], tracing=None,
            previous_response_id=None, conversation_id=None, prompt=None,
        )
    assert call.await_count == 3
    assert [call.args[0] for call in offline.await_args_list] == [1, 2]
    admission.assert_awaited_once()


@pytest.mark.asyncio
async def test_invalid_tool_id_after_another_tool_is_not_replayed(offline):
    calls = Mock()

    async def stream():
        calls()
        yield {"type": "response.output_item.added", "item": {
            "type": "function_call", "call_id": "valid-id", "name": "synthetic_tool",
        }}
        yield {"type": "response.output_item.added", "item": {
            "type": "function_call", "call_id": "", "name": "synthetic_tool",
        }}

    events = []
    with pytest.raises(retry.InvalidModelToolCallError):
        async for event in retry.retry_model_stream(stream, model_name="lpai-glm-5.3"):
            events.append(event)
    assert len(events) == 1
    calls.assert_called_once()
    offline.assert_not_awaited()