"""Model-specific wire and terminal-response contracts for native Anthropic Messages."""

from __future__ import annotations

from contextlib import asynccontextmanager
from copy import deepcopy
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from agents import ModelSettings, RawResponsesStreamEvent, function_tool
from agents.exceptions import ModelBehaviorError
from anthropic.types import Message, TextBlock, Usage

from siada.entrypoint.runtime.turn_event import REASONING_DELTA, classify_stream_event
from siada.foundation.log_category import LogCategory
from siada.foundation.logging import logger
from siada.models.model_base_config import ModelBaseConfig
from siada.models.model_run_config import ModelRunConfig
from siada.models.model_setting_converter import ModelSettingsConverter
from siada.provider.anthropic_messages import AnthropicMessagesModel, _result
from siada.provider.default.default_provider import DefaultProvider
from siada.provider.retry import MissingFinalResponseError


@function_tool
def read(path: str) -> str:
    """Read a file."""
    return path


def _message(stop_reason="end_turn"):
    return Message(
        id="msg_test",
        model="claude-opus-5-5",
        role="assistant",
        type="message",
        content=[TextBlock(type="text", text="partial")],
        stop_reason=stop_reason,
        stop_details=(
            {"type": "refusal", "category": "general_harms", "explanation": "Request declined."}
            if stop_reason == "refusal" else None
        ),
        usage=Usage(
            input_tokens=2,
            output_tokens=9,
            cache_read_input_tokens=3,
            cache_creation_input_tokens=4,
            output_tokens_details={"thinking_tokens": 6},
        ),
    )


@pytest.mark.parametrize(
    ("model_name", "thinking", "effort"),
    [
        ("claude-sonnet-4-6", {"type": "disabled"}, None),
        ("claude-haiku-5-5", {"type": "disabled"}, None),
        ("anthropic/claude-opus-5-5", {"type": "adaptive"}, "low"),
        ("claude-fable-5-2", {"type": "adaptive"}, "low"),
        ("claude-mythos-5-1", {"type": "adaptive"}, "low"),
        ("claude-5.5-sonnet", {"type": "between_tools"}, None),
    ],
)
def test_disabled_thinking_uses_model_supported_wire_shape(model_name, thinking, effort):
    params = AnthropicMessagesModel(model_name, None, "key")._params(
        None,
        "hi",
        ModelSettings(extra_args={"thinking": {"type": "disabled"}}),
        [],
        None,
        [],
    )

    assert params["thinking"] == thinking
    assert (params.get("output_config") or {}).get("effort") == effort


def test_reasoning_none_is_normalized_for_always_on_models():
    params = AnthropicMessagesModel("claude-fable-5-2", None, "key")._params(
        None, "hi", ModelSettings(reasoning={"effort": "none"}), [], None, [],
    )

    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "low"}


def test_normal_config_disable_path_is_normalized_for_always_on_models():
    config = ModelRunConfig("claude-opus-5-5")
    config.enable_thinking = False
    settings = ModelSettingsConverter.convert_model_settings(config)

    # The generic converter expresses the requested intent; the native adapter
    # owns the final model-specific wire restriction.
    assert settings.extra_args["thinking"] == {"type": "disabled"}
    params = AnthropicMessagesModel(config.model_name, None, "key")._params(
        None, "hi", settings, [], None, [],
    )

    assert params["thinking"] == {"type": "adaptive"}
    assert params["output_config"] == {"effort": "low"}


@pytest.mark.parametrize("model_name", [
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-fable-5-1",
    "claude-fable-5-2",
])
@pytest.mark.parametrize("requested", ["required", "read"])
def test_unsupported_forced_tool_choice_degrades_to_auto(model_name, requested):
    params = AnthropicMessagesModel(model_name, None, "key")._params(
        None,
        "hi",
        ModelSettings(tool_choice=requested, parallel_tool_calls=False),
        [read],
        None,
        [],
    )

    assert params["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}
    assert "strict" not in params["tools"][0]
    assert "system" not in params


@pytest.mark.parametrize("model_name", ["claude-sonnet-4-6", "claude-fable-5"])
@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        ("required", {"type": "any"}),
        ("read", {"type": "tool", "name": "read"}),
    ],
)
def test_supported_forced_tool_choice_is_preserved(model_name, requested, expected):
    params = AnthropicMessagesModel(model_name, None, "key")._params(
        None, "hi", ModelSettings(tool_choice=requested), [read], None, [],
    )

    assert params["tool_choice"] == expected
    assert "system" not in params


def test_usage_preserves_native_thinking_tokens_and_cache_totals():
    result, usage = _result(_message(), "claude-opus-5-5", ModelSettings())

    assert usage.output_tokens_details.reasoning_tokens == 6
    assert usage.total_tokens == 18
    assert result.usage.output_tokens_details.reasoning_tokens == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("model_name", "cache_enabled"), [
    ("oceanbase-claude-fable-5-2", True),
    ("anthropic/oceanbase-claude-fable-5-2", True),
    ("claude-fable-5-2", True),
    ("claude-sonnet-4-6", True),
    ("anthropic/claude-opus-5-5", True),
    ("anthropic/other-model", False),
])
async def test_default_provider_serializes_rolling_prompt_cache(monkeypatch, stream, model_name, cache_enabled):
    requests = []

    async def send(client, request, **kwargs):
        requests.append(json.loads(request.content))
        message = _message().model_dump(mode="json")
        if not stream:
            return httpx.Response(200, json=message, request=request)
        frames = [
            {"type": "message_start", "message": {**message, "content": [], "stop_reason": None}},
            {"type": "content_block_start", "index": 0, "content_block": message["content"][0]},
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
             "usage": {"output_tokens": 9}},
            {"type": "message_stop"},
        ]
        wire = "".join(f"event: {frame['type']}\ndata: {json.dumps(frame)}\n\n" for frame in frames)
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, text=wire, request=request)

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    question = {"role": "user", "content": "first question"}
    thinking_blocks = [{"type": "thinking", "thinking": "check", "signature": "signed"}]
    tool_turn = [
        question,
        {"type": "reasoning", "summary": [], "provider_data": {"thinking_blocks": thinking_blocks}},
        {"type": "function_call", "call_id": "toolu_1", "name": "read", "arguments": '{"path":"sample"}'},
        {"type": "function_call_output", "call_id": "toolu_1", "output": "example output"},
    ]
    follow_up = [*tool_turn, {"role": "assistant", "content": "answer"},
                 {"role": "user", "content": "follow-up"}]
    original_history = deepcopy(follow_up)
    provider = DefaultProvider()
    try:
        with provider.request_scope(base_url="https://synthetic.invalid", api_key="synthetic-api-key"):
            model = provider.get_model(model_name)
            for history in ([question], tool_turn, follow_up):
                args = ("shared instructions", history, ModelSettings(), [read], None, [], None)
                if stream:
                    events = [event async for event in model.stream_response(*args)]
                    usage = events[-1].response.usage
                else:
                    usage = (await model.get_response(*args)).usage
                assert usage.input_tokens_details.cached_tokens == 3
                assert usage.input_tokens_details.cache_write_tokens == 4
                assert usage.total_tokens == 18
    finally:
        await provider.aclose()

    expected_system = {"type": "text", "text": "shared instructions"}
    expected_marker = {"type": "ephemeral"} if cache_enabled else None
    if cache_enabled:
        expected_system["cache_control"] = expected_marker
    first, tool_request, last = requests
    for request, tail_type in zip(requests, ("text", "tool_result", "text"), strict=True):
        assert request["model"] == model_name.removeprefix("anthropic/")
        assert request["max_tokens"] == 8_192
        assert "cache_control" not in request
        assert request["system"] == [expected_system]
        assert request["tools"] == first["tools"]
        assert "cache_control" not in request["tools"][0]
        last_block = request["messages"][-1]["content"][-1]
        assert last_block["type"] == tail_type
        assert ("cache_control" in last_block) == cache_enabled
        assert last_block.pop("cache_control", None) == expected_marker

    assert first["messages"] == [{"role": "user", "content": [{"type": "text", "text": "first question"}]}]
    assert follow_up == original_history
    assert tool_request["messages"][:1] == first["messages"]
    assert tool_request["messages"][1]["content"] == [
        *thinking_blocks,
        {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"path": "sample"}},
    ]
    assert tool_request["messages"][2]["content"] == [{
        "type": "tool_result", "tool_use_id": "toolu_1", "content": [{"type": "text", "text": "example output"}],
    }]
    assert last["messages"][:3] == tool_request["messages"]


def test_prompt_cache_without_system_marks_tools_and_messages_when_present():
    model = AnthropicMessagesModel("oceanbase-claude-fable-5-2", None, "key", cache_prompt_prefix=True)
    params = model._params(None, "hi", ModelSettings(), [read], None, [])

    assert params["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert params["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}
    without_prefix = model._params(None, "hi", ModelSettings(), [], None, [])
    assert "cache_control" not in without_prefix
    assert without_prefix["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


def test_prompt_cache_skips_signed_thinking_and_marks_previous_cacheable_block():
    model = AnthropicMessagesModel("oceanbase-claude-fable-5-2", None, "key", cache_prompt_prefix=True)
    image_url = "https://synthetic.invalid/example.png"
    thinking_blocks = [
        {"type": "thinking", "thinking": "check", "signature": "signed"},
        {"type": "redacted_thinking", "data": "opaque"},
    ]
    history = [
        {"role": "user", "content": [{"type": "input_image", "image_url": image_url, "detail": "auto"}]},
        {"type": "reasoning", "summary": [], "provider_data": {"thinking_blocks": thinking_blocks}},
    ]

    params = model._params(None, history, ModelSettings(), [], None, [])

    assert params["messages"][0]["content"] == [{
        "type": "image", "source": {"type": "url", "url": image_url}, "cache_control": {"type": "ephemeral"},
    }]
    assert params["messages"][1]["content"] == thinking_blocks
    assert all("cache_control" not in block for block in thinking_blocks)


@pytest.mark.parametrize("settings", [
    ModelSettings(extra_args={"cache_control": {"type": "ephemeral", "ttl": "1h"}}),
    ModelSettings(extra_body={"cache_control": None}),
    ModelSettings(extra_body={"system": "custom system"}),
    ModelSettings(extra_body={"messages": [{"role": "user", "content": "custom prompt"}]}),
])
def test_default_prompt_cache_does_not_add_a_marker_to_overridden_requests(settings):
    model = AnthropicMessagesModel("oceanbase-claude-fable-5-2", None, "key", cache_prompt_prefix=True)
    params = model._params("instructions", "hi", settings, [read], None, [])

    assert "cache_control" not in params["system"][-1]
    assert "cache_control" not in params["tools"][-1]
    assert "cache_control" not in params["messages"][0]["content"][0]


class _FakeStream:
    def __init__(self, message, *, include_message_delta=True, include_message_stop=True):
        start = message.model_copy(update={"content": [], "stop_reason": None, "stop_details": None})
        self._message = message
        self._events = [
            SimpleNamespace(type="message_start", message=start),
            SimpleNamespace(
                type="content_block_start", index=0, content_block=TextBlock(type="text", text=""),
            ),
            SimpleNamespace(
                type="content_block_delta", index=0,
                delta=SimpleNamespace(type="text_delta", text="partial"),
            ),
            SimpleNamespace(type="content_block_stop", index=0),
        ]
        if include_message_delta:
            self._events.append(SimpleNamespace(
                type="message_delta",
                delta=SimpleNamespace(stop_reason=message.stop_reason, stop_sequence=None),
                usage={"output_tokens": message.usage.output_tokens},
            ))
        if include_message_stop:
            self._events.append(SimpleNamespace(type="message_stop"))

    async def __aiter__(self):
        for event in self._events:
            yield event

    async def get_final_message(self):
        return self._message


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("stop_reason", "incomplete_reason"),
    [
        ("max_tokens", "max_output_tokens"),
        ("refusal", "content_filter"),
        ("pause_turn", None),
        ("model_context_window_exceeded", None),
    ],
)
async def test_terminal_stop_reasons_are_not_completed(
    monkeypatch, stream, stop_reason, incomplete_reason,
):
    monkeypatch.delenv("SIADA_ANTHROPIC_USAGE_DIAGNOSTICS", raising=False)
    warning = Mock()
    monkeypatch.setattr(logger, "warning", warning)
    model = AnthropicMessagesModel("claude-opus-5-5", None, "key")
    message = _message(stop_reason)

    @asynccontextmanager
    async def send(params, *, stream):
        yield _FakeStream(message) if stream else message

    monkeypatch.setattr(model, "_send", send)
    args = (None, "hi", ModelSettings(max_tokens=8192), [], None, [], None)

    if stream:
        events = [event async for event in model.stream_response(*args)]
        terminal = events[-1]
        assert terminal.type == "response.incomplete"
        assert terminal.response.status == "incomplete"
        assert terminal.response.incomplete_details.reason == incomplete_reason
        assert terminal.response.output[0].content[0].text == "partial"
    else:
        with pytest.raises(ModelBehaviorError) as caught:
            await model.get_response(*args)
        assert f"stop_reason={stop_reason!r}" in str(caught.value)
        if stop_reason == "refusal":
            assert "general_harms" in str(caught.value)
            assert "Request declined." in str(caught.value)

    warning.assert_called_once()
    format_string, *values = warning.call_args.args
    assert format_string % tuple(values) == (
        f"[ANTHROPIC-STOP] model={model.model} response_id={message.id} stream={stream} "
        f"stop_reason={stop_reason} output_tokens=9 max_tokens=8192"
    )
    assert warning.call_args.kwargs == {"extra": {"log_category": LogCategory.FILE_ONLY}}


@pytest.mark.asyncio
async def test_terminal_message_delta_is_accepted_without_message_stop(monkeypatch):
    model = AnthropicMessagesModel("oceanbase-claude-fable-5-2", None, "key")
    native_stream = _FakeStream(_message(), include_message_stop=False)

    @asynccontextmanager
    async def send(params, *, stream):
        yield native_stream

    monkeypatch.setattr(model, "_send", send)

    events = [event async for event in model.stream_response(None, "hi", ModelSettings(), [], None, [], None)]

    assert events[-1].type == "response.completed"
    assert events[-1].response.output[0].content[0].text == "partial"


@pytest.mark.asyncio
async def test_stream_without_terminal_delta_or_message_stop_is_rejected(monkeypatch):
    model = AnthropicMessagesModel("oceanbase-claude-fable-5-2", None, "key")

    @asynccontextmanager
    async def send(params, *, stream):
        yield _FakeStream(message=_message(), include_message_delta=False, include_message_stop=False)

    monkeypatch.setattr(model, "_send", send)

    with pytest.raises(MissingFinalResponseError) as caught:
        [event async for event in model.stream_response(None, "hi", ModelSettings(), [], None, [], None)]

    assert caught.value.last_event == "content_block_stop"


@pytest.mark.asyncio
@pytest.mark.parametrize("data_only", [False, True])
@pytest.mark.parametrize("diagnostics", [False, True])
@pytest.mark.parametrize("summary_fragments", [("", ""), ("Private initial thought", " and continuation")])
async def test_native_sse_usage_and_opt_in_diagnostics(monkeypatch, data_only, diagnostics, summary_fragments):
    if diagnostics:
        monkeypatch.setenv("SIADA_ANTHROPIC_USAGE_DIAGNOSTICS", "1")
    else:
        monkeypatch.delenv("SIADA_ANTHROPIC_USAGE_DIAGNOSTICS", raising=False)
    log = Mock()
    monkeypatch.setattr(logger, "info", log)
    message = _message()
    start, continuation = summary_fragments
    frames = [
        {"type": "message_start", "message": message.model_copy(update={
            "content": [], "stop_reason": None, "stop_details": None,
        }).model_dump(mode="json")},
        {"type": "content_block_start", "index": 0,
         "content_block": {"type": "thinking", "thinking": start, "signature": ""}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "thinking_delta", "thinking": continuation}},
        {"type": "content_block_delta", "index": 0,
         "delta": {"type": "signature_delta", "signature": "private-thinking-signature"}},
        {"type": "content_block_stop", "index": 0},
        {"type": "content_block_start", "index": 1,
         "content_block": {"type": "redacted_thinking", "data": "private-redacted-data"}},
        {"type": "content_block_stop", "index": 1},
        {"type": "content_block_start", "index": 2, "content_block": {"type": "text", "text": ""}},
        {"type": "content_block_delta", "index": 2, "delta": {"type": "text_delta", "text": "partial"}},
        {"type": "content_block_stop", "index": 2},
        {"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"input_tokens": 200, "output_tokens": 17}},
        {"type": "message_stop"},
    ]
    body = "".join(
        ("" if data_only else f"event: {frame['type']}\n") + f"data: {json.dumps(frame)}\n\n"
        for frame in frames
    )
    requests = []

    async def send(client, request, **kwargs):
        requests.append(request)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream;charset=UTF-8"},
            content=body.encode(),
            request=request,
        )

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    model = AnthropicMessagesModel(
        "oceanbase-claude-fable-5-2", "https://synthetic.invalid", "synthetic-api-key",
    )
    config = ModelRunConfig(model.model, model_config=ModelBaseConfig(model.model, context_window=500_000))
    config.enable_thinking = True
    config.set_reasoning_effort("high")
    settings = ModelSettingsConverter.convert_model_settings(config)
    settings.extra_body = {"system": "final-system-你好"}

    events = [
        event async for event in model.stream_response(
            "initial-system", "private-user-prompt", settings, [read], None, [], None,
        )
    ]

    terminal = events[-1]
    assert terminal.type == "response.completed"
    thinking, redacted, answer = terminal.response.output
    assert answer.content[0].text == "partial"
    assert thinking.summary[0].text == start + continuation
    assert thinking.provider_data["thinking_blocks"] == [
        {"type": "thinking", "thinking": start + continuation, "signature": "private-thinking-signature"},
    ]
    assert redacted.provider_data["thinking_blocks"] == [{"type": "redacted_thinking", "data": "private-redacted-data"}]
    turn_events = (classify_stream_event(RawResponsesStreamEvent(data=event)) for event in events)
    assert [event.delta for event in turn_events if event and event.kind == REASONING_DELTA] == [
        fragment for fragment in summary_fragments if fragment
    ]
    assert terminal.response.usage.input_tokens == 200
    assert terminal.response.usage.total_tokens == 224
    request, = requests
    request_body = json.loads(request.content)
    assert request_body["thinking"] == {"type": "adaptive", "display": "summarized"}
    assert request_body["output_config"] == {"effort": "high"}
    if not diagnostics:
        log.assert_not_called()
        return

    assert [record.args[1] for record in log.call_args_list] == ["request", "wire", "wire", "final"]
    assert all(record.kwargs["extra"] == {"log_category": LogCategory.FILE_ONLY} for record in log.call_args_list)
    serialized_records = [record.args[2] for record in log.call_args_list]
    assert all(secret not in "".join(serialized_records) for secret in (
        "synthetic-api-key", "initial-system", "final-system", "private-user-prompt", "Read a file", "partial",
        "Private initial thought", " and continuation", "private-thinking-signature", "private-redacted-data",
    ))
    request_record, start_record, delta_record, final_record = map(json.loads, serialized_records)
    assert final_record["stop_reason"] == "end_turn"
    assert len({record["diagnostic_id"] for record in (request_record, start_record, delta_record, final_record)}) == 1
    assert request_body["system"] == "final-system-你好"
    assert request_record["body_bytes"] == len(request.content)
    assert request_record["thinking_type"] == "adaptive"
    assert request_record["thinking_display"] == "summarized"
    assert request_record["effort"] == "high"
    for key in ("system", "messages", "tools"):
        assert request_record[f"{key}_bytes"] == len(
            json.dumps(request_body[key], ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        )
    assert request_record["messages_count"] == request_record["tools_count"] == 1
    assert start_record["event"] == "message_start"
    assert delta_record["event"] == "message_delta"
    assert start_record["data_only"] == delta_record["data_only"] == data_only
    assert start_record["usage"] == {
        "input_tokens": 2, "cache_read_input_tokens": 3, "cache_creation_input_tokens": 4,
        "output_tokens": 9, "thinking_tokens": 6,
    }
    assert delta_record["usage"] == {
        "input_tokens": 200, "cache_read_input_tokens": None, "cache_creation_input_tokens": None,
        "output_tokens": 17, "thinking_tokens": None,
    }
    assert final_record["response_id"] == "msg_test"
    assert final_record["sdk_usage"] == {**start_record["usage"], "input_tokens": 200, "output_tokens": 17}
    assert final_record["wire_thinking"] == {
        "thinking_blocks": 1, "redacted_thinking_blocks": 1, "summary_chars": len(start + continuation),
    }
    assert final_record["sdk_summary_chars"] == len(start + continuation)
    assert final_record["normalized_total_tokens"] == 224
