"""Wire contracts for native Claude Messages and retained gateway routes."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from agents import Agent, FunctionTool, RunConfig, Runner

from siada.agent_hub.context_filter.utils import calculate_tokens
from siada.models.model_base_config import ModelBaseConfig
from siada.models.model_run_config import ModelRunConfig
from siada.provider.anthropic_messages import AnthropicMessagesModel
from siada.provider.one_shot import extract_response_text, one_shot_completion
from tests.fixtures.compaction_images import png_data_url, synthetic_images
from tests.session.baseline.conftest import baseline
from tests.session.baseline.test_default_context_cutover import run_default

OUTPUT_CONFIG = {"effort": "high"}


def _capture_request_bodies(*, include_wire_metadata=False, text="hi"):
    """Capture SDK requests at the HTTP boundary."""
    captured: list[dict | None] = []

    async def fake_send(self, request, **kwargs):
        try:
            body = json.loads(request.content) if request.content else None
        except Exception:
            body = None
        if include_wire_metadata:
            captured.append({
                "method": request.method, "url": str(request.url), "body": body,
                "headers": {
                    key: value for key, value in request.headers.items()
                    if key in {"authorization", "x-api-key", "anthropic-version", "anthropic-beta", "content-type", "uuid"}
                    or "cache" in key or key.startswith("x-siada-")
                },
            })
        else:
            captured.append(body)
        if include_wire_metadata and request.url.path.endswith("/responses"):
            message = {
                "id": "msg_test", "type": "message", "role": "assistant", "status": "completed",
                "content": [{"type": "output_text", "text": "hi", "annotations": []}],
            }
            reply = {
                "id": "resp_test", "object": "response", "created_at": 1, "model": body["model"],
                "status": "completed", "output": [message],
                "usage": {"input_tokens": 3, "output_tokens": 1, "total_tokens": 4},
            }
            if body.get("stream"):
                frames = [
                    {"type": "response.created", "response": {**reply, "status": "in_progress", "output": []}},
                    {"type": "response.output_item.added", "output_index": 0, "item": {**message, "content": []}},
                    {"type": "response.output_text.delta", "item_id": "msg_test", "output_index": 0,
                     "content_index": 0, "delta": "hi"},
                    {"type": "response.completed", "response": reply},
                ]
                sse = "".join(
                    f"event: {frame['type']}\ndata: {json.dumps({**frame, 'sequence_number': index})}\n\n"
                    for index, frame in enumerate(frames)
                )
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse, request=request)
            return httpx.Response(200, json=reply, request=request)
        reply = {
            "id": "msg_test", "object": "message", "created_at": 1,
            "model": "test", "role": "assistant", "type": "message",
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if body and body.get("stream"):
            events = [
                {"type": "message_start", "message": {**reply, "content": [], "stop_reason": None}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": text}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            sse = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse, request=request)
        return httpx.Response(200, json=reply, request=request)

    return patch.object(httpx.AsyncClient, "send", fake_send), captured


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("entry", ["one-shot", "session"])
async def test_native_claude_round_trips_signed_thinking_and_tool_use(baseline, monkeypatch, stream, entry):
    from agents import ModelSettings, function_tool
    from siada.services.file_session import FileSession
    from tests.provider.test_one_shot_endpoints import SyntheticSSEStream

    blocks = [
        {"type": "thinking", "thinking": "check", "signature": "signed"},
        {"type": "redacted_thinking", "data": "opaque"},
        {"type": "thinking", "thinking": "", "signature": "signature-only"},
        {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"path": "a"}},
        {"type": "text", "text": "Checking the second file."},
        {"type": "thinking", "thinking": "check again", "signature": "second-signature"},
        {"type": "tool_use", "id": "toolu_2", "name": "read", "input": {"path": "b"}},
    ]
    requests = []

    async def send(client, request, **kwargs):
        assert request.url.path == "/proxy/v1/messages"
        assert request.headers["x-stainless-package-version"]
        body = json.loads(request.content)
        requests.append(body)
        usage = {"input_tokens": 5, "output_tokens": 3, "cache_read_input_tokens": 11,
                 "cache_creation_input_tokens": 7}
        content = blocks if len(requests) == 1 else [{"type": "text", "text": "done"}]
        reason = "tool_use" if len(requests) == 1 else "end_turn"
        reply = {"type": "message", "id": f"msg_{len(requests)}", "model": body["model"], "role": "assistant",
                 "content": content, "stop_reason": reason, "stop_sequence": None, "usage": usage}
        if not body.get("stream"):
            return httpx.Response(200, request=request, json=reply)
        frames = [{"type": "message_start", "message": {**reply, "stop_reason": None, "content": []}}]
        for index, block in enumerate(content):
            start = dict(block)
            if block["type"] == "tool_use":
                start["input"] = {}
            elif block["type"] == "thinking":
                start.update(thinking="", signature="")
            frames.append({"type": "content_block_start", "index": index, "content_block": start})
            if block["type"] == "tool_use":
                frames.append({"type": "content_block_delta", "index": index,
                               "delta": {"type": "input_json_delta", "partial_json": json.dumps(block["input"])}})
            elif block["type"] == "thinking":
                for kind, field in (("thinking_delta", "thinking"), ("signature_delta", "signature")):
                    frames.append({"type": "content_block_delta", "index": index,
                                   "delta": {"type": kind, field: block[field]}})
            frames.append({"type": "content_block_stop", "index": index})
        frames.extend([{"type": "message_delta", "delta": {"stop_reason": reason, "stop_sequence": None},
                        "usage": {"output_tokens": 3}}, {"type": "message_stop"}])
        return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"},
                              stream=SyntheticSSEStream(frames))

    monkeypatch.setattr(httpx.AsyncClient, "send", send)
    history = [{"role": "user", "content": "Inspect"}]
    options = dict(model="claude-sonnet-4-6", provider="default", base_url="https://synthetic.invalid/proxy/v1",
                   api_key="test-key", stream=stream, model_settings=ModelSettings(
                       max_tokens=1024, extra_args={"thinking": {"type": "adaptive"}, "output_config": OUTPUT_CONFIG},
                   ))
    if entry == "session":
        from siada.provider.default.default_provider import DefaultProvider

        @function_tool
        def read(path: str) -> str:
            """Return the synthetic tool result."""
            return "ok"

        monkeypatch.setenv("BASE_URL", options["base_url"])
        monkeypatch.setenv("API_KEY", options["api_key"])
        model = DefaultProvider().get_model(options["model"])
        config = RunConfig(tracing_disabled=True, model_settings=options["model_settings"])
        session = baseline.session()
        result = await run_default(baseline, session, model, stream=stream, input="Inspect", tools=[read], config=config)
        assert result.final_output == "done"
        store = session.openai_session
        store.migrate_to_jsonl_sync()
        session.state.openai_session = FileSession.from_file(store.session_file)
        await run_default(baseline, session, model, stream=stream, input="Continue", tools=[read], config=config)
        assert len(requests) == 3
    else:
        result = await one_shot_completion(history, **options)
        assert result.usage.total_tokens == 26
        assert result.usage.input_tokens_details.cached_tokens == 11
        assert result.usage.input_tokens_details.cache_write_tokens == 7
        history.extend(item.model_dump(exclude_none=True) for item in result.output)
        history.append({"type": "function_call_output", "call_id": "toolu_1", "output": "ok"})
        history.append({"type": "function_call_output", "call_id": "toolu_2", "output": "ok"})
        await one_shot_completion(history, **options)
    for request in requests:
        assert request["messages"][-1]["content"][-1].pop("cache_control") == {"type": "ephemeral"}
    for request in requests[1:]:
        assert request.get("system") == requests[0].get("system")
        assert request.get("tools") == requests[0].get("tools")
        assert request["messages"][:len(requests[0]["messages"])] == requests[0]["messages"]
        messages = request["messages"]
        assistant = next(i for i, msg in enumerate(messages) if msg["role"] == "assistant")
        assert messages[assistant]["content"] == blocks
        assert [b["tool_use_id"] for b in messages[assistant + 1]["content"] if b["type"] == "tool_result"] == [
            "toolu_1", "toolu_2",
        ]
    assert requests[-1]["output_config"] == OUTPUT_CONFIG
    assert requests[-1]["thinking"] == {"type": "adaptive"}


@pytest.mark.asyncio
async def test_native_claude_replays_only_complete_legacy_thinking_from_compatible_history():
    legacy = {"type": "reasoning", "id": "old", "summary": [],
              "content": [{"type": "reasoning_text", "text": "A"}, {"type": "reasoning_text", "text": "B"}],
              "provider_data": {"model": "anthropic/claude-sonnet-4-6"}, "encrypted_content": "sig-a\nsig-b"}
    redacted = {"type": "redacted_thinking", "data": "redacted-only"}
    history = [
        {"role": "user", "content": "Inspect"},
        {**legacy, "encrypted_content": "incomplete"},
        {**legacy, "provider_data": {"model": "claude-other"}},
        legacy,
        {"type": "reasoning", "summary": [], "provider_data": {"thinking_blocks": [redacted]}},
        {"role": "assistant", "content": "Done"},
        {"role": "user", "content": "Continue"},
    ]
    capture, requests = _capture_request_bodies()
    with capture:
        await one_shot_completion(history, model="claude-sonnet-4-6", provider="default", stream=False,
                                  base_url="https://synthetic.invalid", api_key="test-key")
    assert requests[0]["messages"][1]["content"] == [
        {"type": "thinking", "thinking": "A", "signature": "sig-a"},
        {"type": "thinking", "thinking": "B", "signature": "sig-b"},
        redacted, {"type": "text", "text": "Done"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_li_claude_rebuilds_headers_after_rejected_credentials(monkeypatch, stream):
    from agents import ModelSettings, ModelTracing
    siada_client = pytest.importorskip("siada.internal.provider.li.siada_client")
    from siada.internal.provider.li.li_provider import LiProvider

    refresh = AsyncMock()
    monkeypatch.setattr(siada_client, "ensure_valid_auth", refresh)
    invalidate = patch.object(siada_client, "invalidate_access_token")
    monkeypatch.setattr(siada_client, "_build_extra_headers", lambda uid: {
        "uuid": uid, "X-Siada-Token": "fresh" if refresh.await_count == 2 else "expired",
    })
    monkeypatch.setattr(siada_client, "_resolve_external_proxy_override", lambda *_: None)
    monkeypatch.setattr(siada_client, "get_base_url_by_model", lambda _: ("https://synthetic.invalid/proxy", "anthropic"))
    patcher, captured = _capture_request_bodies(include_wire_metadata=True)
    rejected = []
    with patcher:
        success = httpx.AsyncClient.send

        async def send(client, request, **kwargs):
            if request.headers["x-siada-token"] == "expired":
                rejected.append(request.headers["uuid"])
                return httpx.Response(403, request=request, json={"type": "error", "error": {"type": "permission_error"}})
            return await success(client, request, **kwargs)

        with patch.object(httpx.AsyncClient, "send", send), invalidate as invalidated:
            model = LiProvider().get_model("claude-sonnet-4.6")
            args = ("system", "hi", ModelSettings(), [], None, [], ModelTracing.DISABLED)
            if stream:
                assert [event async for event in model.stream_response(*args)][-1].type == "response.completed"
            else:
                assert extract_response_text(await model.get_response(*args)) == "hi"
    invalidated.assert_called_once_with()
    assert refresh.await_count == 2
    request, = captured
    assert rejected == [request["headers"]["uuid"]]
    assert request["body"]["model"] == "claude-sonnet-4-6"
    assert request["body"]["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert request["body"]["messages"][0]["content"][0]["cache_control"] == {"type": "ephemeral"}


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(("model_name", "instructions", "cache_override", "marker"), [
    ("claude-sonnet-4-6", "system", None, {"type": "ephemeral"}),
    ("claude-sonnet-4-6", None, None, {"type": "ephemeral"}),
    ("claude-sonnet-4-6", "system", {"type": "ephemeral", "ttl": "1h"}, None),
    ("anthropic/other-model", "system", None, None),
])
async def test_native_claude_providers_share_prompt_cache_breakpoints(
    monkeypatch, stream, model_name, instructions, cache_override, marker,
):
    from agents import ModelSettings, ModelTracing
    siada_client = pytest.importorskip("siada.internal.provider.li.siada_client")
    from siada.internal.provider.li.li_provider import LiProvider
    from siada.provider.default.default_provider import DefaultProvider

    endpoint = "https://synthetic.invalid/proxy"
    monkeypatch.setattr(siada_client, "ensure_valid_auth", AsyncMock())
    monkeypatch.setattr(siada_client, "_build_extra_headers", lambda _: {})
    monkeypatch.setattr(siada_client, "_resolve_external_proxy_override", lambda *_: None)
    monkeypatch.setattr(siada_client, "get_base_url_by_model", lambda _: (endpoint, "anthropic"))
    tool = FunctionTool(name="read", description="Read", params_json_schema={"type": "object"},
                        on_invoke_tool=AsyncMock())
    history = [
        {"role": "user", "content": "First"},
        {"role": "assistant", "content": "Answer"},
        {"role": "user", "content": "Next"},
    ]
    settings = ModelSettings(extra_args={"cache_control": cache_override} if cache_override else None)
    args = (instructions, history, settings, [tool], None, [], ModelTracing.DISABLED)
    patcher, captured = _capture_request_bodies()
    default_provider = DefaultProvider()
    li_provider = LiProvider()
    try:
        with patcher, default_provider.request_scope(base_url=endpoint, api_key="synthetic-key"):
            for provider in (default_provider, li_provider):
                model = provider.get_model(model_name)
                if stream:
                    assert [event async for event in model.stream_response(*args)][-1].type == "response.completed"
                else:
                    assert extract_response_text(await model.get_response(*args)) == "hi"
    finally:
        await default_provider.aclose()
        await li_provider.aclose()

    default_body, li_body = captured
    assert li_body == default_body
    assert li_body.get("cache_control") == cache_override
    assert "cache_control" not in li_body["messages"][0]["content"][-1]
    assert li_body["messages"][-1]["content"][-1].get("cache_control") == marker
    prefix = li_body.get("system") or li_body["tools"]
    assert prefix[-1].get("cache_control") == marker


@pytest.mark.asyncio
async def test_one_shot_anthropic_history_uses_supplied_agent_tools(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://synthetic.invalid")
    monkeypatch.setenv("API_KEY", "synthetic-key")
    tool = FunctionTool(
        name="read", description="Read a file",
        params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_tool=AsyncMock(),
    )
    history = [
        {"role": "user", "content": "Inspect the project"},
        {"type": "function_call", "call_id": "call-1", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call-1", "output": "done"},
    ]
    patcher, captured = _capture_request_bodies()

    with patcher:
        response = await one_shot_completion(
            history, model="anthropic/claude-sonnet-4-6", provider="default",
            tools=[tool], stream=False,
        )

    assert extract_response_text(response) == "hi"
    body = captured[-1]
    assert body["tools"][0]["name"] == "read"
    assert any(
        block.get("type") == "tool_use"
        for message in body["messages"] if isinstance(message.get("content"), list)
        for block in message["content"]
    )
    tool.on_invoke_tool.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["default", "li"])
@pytest.mark.parametrize("max_tokens", [16_384, None], ids=["configured", "fallback"])
async def test_claude_compaction_sends_tool_history_without_tool_definitions(monkeypatch, provider, max_tokens):
    from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
    from siada.provider.provider_factory import provider_runtime

    endpoint = "https://synthetic.invalid/proxy"
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setenv("BASE_URL", endpoint)
    monkeypatch.setenv("API_KEY", "synthetic-key")
    if provider == "li":
        siada_client = pytest.importorskip("siada.internal.provider.li.siada_client")
        monkeypatch.setattr(siada_client, "get_base_url_by_model", lambda _: (endpoint, "anthropic"))
        monkeypatch.setattr(siada_client, "_resolve_external_proxy_override", lambda *_: None)
        monkeypatch.setattr(siada_client, "ensure_valid_auth", AsyncMock())
        monkeypatch.setattr(siada_client, "_build_extra_headers", lambda _: {})

    model = "oceanbase-claude-fable-5-2"
    config = ModelRunConfig(model, model_config=ModelBaseConfig(model, context_window=100_000, max_tokens=max_tokens))
    config.provider = provider
    history = [
        {"role": "user", "content": "Inspect the project"},
        {"type": "reasoning", "summary": [], "provider_data": {"thinking_blocks": [
            {"type": "thinking", "thinking": "Check the source", "signature": "synthetic-signature"},
        ]}},
        {"type": "function_call", "call_id": "toolu_1", "name": "read", "arguments": '{"path":"sample"}'},
        {"type": "function_call_output", "call_id": "toolu_1", "output": "Synthetic evidence"},
    ]
    summary = "<context>Source inspected; retain the evidence.</context>"
    patcher, captured = _capture_request_bodies(include_wire_metadata=True, text=summary)
    with patcher:
        async with provider_runtime():
            assert await SummarizeWithHeaderCompaction().call_llm_to_compact(config, history) == summary

    (request,) = captured
    assert request["url"].endswith("/v1/messages")
    body = request["body"]
    assert body["stream"] is True
    assert body["max_tokens"] == (8_192 if max_tokens is None else max_tokens)
    assert "tools" not in body and "tool_choice" not in body
    assert body["messages"][1] == {"role": "assistant", "content": [
        {"type": "tool_use", "id": "toolu_1", "name": "read", "input": {"path": "sample"}},
    ]}
    assert body["messages"][2]["role"] == "user"
    assert body["messages"][2]["content"][0] == {
        "type": "tool_result", "tool_use_id": "toolu_1",
        "content": [{"type": "text", "text": "Synthetic evidence"}],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_default_provider_sends_configured_extra_headers_to_anthropic(monkeypatch, stream):
    from siada.provider.request_config import (
        configure_default_provider_request_config,
        reset_default_provider_request_config,
    )

    configure_default_provider_request_config(
        extra_headers={"X-Sticky-Key": 1},
        base_url="https://synthetic.invalid/proxy",
    )
    monkeypatch.setenv("BASE_URL", "https://synthetic.invalid/proxy")
    monkeypatch.setenv("API_KEY", "synthetic-key")
    seen_headers = []

    async def fake_send(self, request, **kwargs):
        seen_headers.append(request.headers.get_list("x-sticky-key"))
        body = json.loads(request.content)
        reply = {
            "id": "msg_test", "type": "message", "role": "assistant", "model": "synthetic-model",
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        if body.get("stream"):
            events = [
                {"type": "message_start", "message": {**reply, "content": [], "stop_reason": None}},
                {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
                {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "ok"}},
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "delta": {"stop_reason": "end_turn"}, "usage": {"output_tokens": 1}},
                {"type": "message_stop"},
            ]
            sse = "".join(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n" for event in events)
            return httpx.Response(200, request=request, headers={"content-type": "text/event-stream"}, content=sse)
        return httpx.Response(200, request=request, json=reply)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    try:
        response = await one_shot_completion(
            [{"role": "user", "content": "hello"}],
            model="claude-sonnet-4-6", provider="default", stream=stream,
        )
    finally:
        reset_default_provider_request_config()

    assert extract_response_text(response) == "ok"
    assert seen_headers == [["1"]]


@pytest.mark.asyncio
async def test_default_provider_sends_headers_for_anthropic_env_endpoint(monkeypatch):
    from siada.provider.request_config import (
        configure_default_provider_request_config,
        reset_default_provider_request_config,
    )

    configure_default_provider_request_config(
        extra_headers={"X-Sticky-Key": 1},
        base_url="https://native.example.test",
    )
    monkeypatch.delenv("BASE_URL", raising=False)
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://native.example.test")
    monkeypatch.setenv("API_KEY", "synthetic-key")
    seen = []

    async def fake_send(self, request, **kwargs):
        seen.append((request.url.host, request.headers.get_list("x-sticky-key")))
        reply = {
            "id": "msg_test", "type": "message", "role": "assistant", "model": "synthetic-model",
            "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
            "stop_sequence": None, "usage": {"input_tokens": 1, "output_tokens": 1},
        }
        return httpx.Response(200, request=request, json=reply)

    monkeypatch.setattr(httpx.AsyncClient, "send", fake_send)
    try:
        response = await one_shot_completion(
            [{"role": "user", "content": "hello"}],
            model="claude-sonnet-4-6", provider="default", stream=False,
        )
    finally:
        reset_default_provider_request_config()

    assert extract_response_text(response) == "ok"
    assert seen == [("native.example.test", ["1"])]


@pytest.mark.asyncio
async def test_one_shot_anthropic_history_uses_supplied_agent_tools(monkeypatch):
    monkeypatch.setenv("BASE_URL", "https://synthetic.invalid")
    monkeypatch.setenv("API_KEY", "synthetic-key")
    tool = FunctionTool(
        name="read", description="Read a file",
        params_json_schema={"type": "object", "properties": {}, "additionalProperties": False},
        on_invoke_tool=AsyncMock(),
    )
    history = [
        {"role": "user", "content": "Inspect the project"},
        {"type": "function_call", "call_id": "call-1", "name": "read", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "call-1", "output": "done"},
    ]
    patcher, captured = _capture_request_bodies()

    with patcher:
        response = await one_shot_completion(
            history, model="anthropic/claude-sonnet-4-6", provider="default",
            tools=[tool], stream=False,
        )

    assert extract_response_text(response) == "hi"
    body = captured[-1]
    assert body["tools"][0]["name"] == "read"
    assert any(
        block.get("type") == "tool_use"
        for message in body["messages"] if isinstance(message.get("content"), list)
        for block in message["content"]
    )
    tool.on_invoke_tool.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_image_budget_projection_does_not_change_anthropic_wire_input(synthetic_images, stream):
    url = png_data_url(synthetic_images["detailed"])
    items = [{"role": "user", "content": [
        {"type": "input_text", "text": "Inspect the synthetic image."},
        {"type": "input_image", "image_url": url, "detail": "high"},
    ]}]
    model = AnthropicMessagesModel(
        model="anthropic/claude-sonnet-4-6", api_key="synthetic-key", base_url="https://synthetic.invalid",
    )
    details = {}
    assert calculate_tokens(model.model, items, diagnostics=details) < len(url) // 4
    assert details["image_tokens"] == 255
    patcher, captured = _capture_request_bodies()
    agent = Agent(name="vision", model=model)
    config = RunConfig(tracing_disabled=True)
    with patcher:
        if stream:
            result = Runner.run_streamed(agent, items, run_config=config)
            async for _ in result.stream_events():
                pass
        else:
            result = await Runner.run(agent, items, run_config=config)
    assert result.final_output == "hi"
    assert len(captured) == 1
    assert captured[0]["messages"][0]["content"][1] == {
        "type": "image", "source": {"type": "base64", "media_type": "image/png", "data": url.split(",", 1)[1]},
    }


NATIVE_WIRE_ROUTES = ("default", "li", "default-codex", "li-codex")


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("route", NATIVE_WIRE_ROUTES)
async def test_migrated_jsonl_preserves_wire_requests(baseline, monkeypatch, stream, route):
    legacy, migrated = await collect_wire_requests(
        baseline, monkeypatch, stream=stream, route=route, formats=(False, True),
    )
    assert legacy == migrated


async def collect_wire_requests(baseline, monkeypatch, *, stream, route, formats):
    from itertools import count
    from types import SimpleNamespace
    from uuid import UUID

    from siada.services import effective_context_session
    from siada.services.file_session import FileSession

    monkeypatch.setattr("siada.agent_hub.context_filter.utils._tokenizer_source", lambda _: "synthetic")
    patcher, captured = _capture_request_bodies(include_wire_metadata=True)
    codex = route.endswith("-codex")
    if codex:
        from openai import AsyncOpenAI
        from siada.provider.default import responses_transport as default_responses

        def create_client(**kwargs):
            return AsyncOpenAI(**kwargs, http_client=httpx.AsyncClient())

        monkeypatch.setattr(default_responses, "AsyncOpenAI", create_client)
    if route.startswith("li"):
        pytest.importorskip("siada.internal.provider.li")
        from siada.internal.provider.li import siada_client
        from siada.internal.provider.li.li_provider import LiProvider

        monkeypatch.setattr(siada_client, "get_base_url_by_model", lambda _: (
            "https://synthetic.invalid/proxy", "openai" if codex else "anthropic",
        ))
        monkeypatch.setattr(siada_client, "_resolve_external_proxy_override", lambda *_: None)
        monkeypatch.setattr(siada_client, "ensure_valid_auth", AsyncMock())
        monkeypatch.setattr(siada_client, "uuid", SimpleNamespace(uuid4=lambda: "synthetic-trace"))
        monkeypatch.setattr(siada_client, "_build_extra_headers", lambda request_id: {
            "uuid": request_id, "X-Siada-Token": "synthetic-token",
        })
        if codex:
            from siada.internal.provider.li import responses_transport

            monkeypatch.setattr(responses_transport, "AsyncOpenAI", create_client)
            monkeypatch.setattr(responses_transport, "ensure_valid_auth", AsyncMock())
            monkeypatch.setattr(responses_transport, "get_username", lambda: "synthetic")
            monkeypatch.setattr(responses_transport, "_build_extra_headers", siada_client._build_extra_headers)
            monkeypatch.setattr(responses_transport, "uuid", siada_client.uuid)
        model = LiProvider().get_model("codex-mini-latest" if codex else "claude-sonnet-4-6")
    else:
        from siada.provider.default.default_provider import DefaultProvider

        monkeypatch.setenv("BASE_URL", "https://synthetic.invalid")
        monkeypatch.setenv("API_KEY", "synthetic-key")
        model = DefaultProvider().get_model("codex-mini-latest" if codex else "claude-sonnet-4-6")
    samples = []
    with patcher:
        for use_jsonl in formats:
            admission_ids = count(100)
            monkeypatch.setattr(effective_context_session, "uuid", SimpleNamespace(
                uuid4=lambda: UUID(int=next(admission_ids)),
            ))
            workspace = baseline.workspace("claude-jsonl" if use_jsonl else "claude-json")
            session = baseline.session("claude", workspace=workspace)
            store = session.openai_session
            await store.add_items([
                {"role": "user", "content": "Synthetic earlier instruction."},
                {"role": "assistant", "content": "Synthetic earlier answer."},
            ])
            before = await store.migrate_legacy_context(allow_history_only=True)
            if use_jsonl:
                store.migrate_to_jsonl_sync()
            session.state.openai_session = FileSession.from_file(store.session_file)
            assert await session.openai_session.get_context_snapshot() == before
            result = await run_default(baseline, session, model, stream=stream, input="Synthetic next request.")
            assert result.final_output == "hi"
            assert len(captured) == len(samples) + 1
            samples.append({
                "http": [captured[-1]], "outputs": [result.final_output],
                "contexts": [before, await session.openai_session.get_context_snapshot()],
            })
    expected_path = "/responses" if codex else "/v1/messages"
    assert captured[0]["url"].endswith(expected_path)
    if route.startswith("li"):
        assert captured[0]["url"].startswith("https://synthetic.invalid/proxy/")
        assert captured[0]["headers"]["x-siada-token"] == "synthetic-token"
    return samples


class TestConverterChannelChoice:
    """The converter must keep Claude thinking/output_config in extra_args."""

    def test_claude_params_in_extra_args_not_extra_body(self):
        from siada.models.model_run_config import ModelRunConfig
        from siada.models.model_setting_converter import ModelSettingsConverter

        cfg = ModelRunConfig("claude-sonnet-5")
        # claude-sonnet-5 defaults to adaptive thinking (DT=-1); token
        # budgets are never emitted (effort is the only strength control), so
        # "thinking" only ever appears in its adaptive form — which exercises
        # the same extra_args channel choice as the old budget form.
        cfg.reasoning_effort = "high"
        s = ModelSettingsConverter.convert_model_settings(cfg)

        # Top-level (extra_args) channel — natively mapped by the anthropic
        # transformation (see TestAnthropicProviderChannels above).
        assert s.extra_args is not None
        assert s.extra_args["thinking"] == {"type": "adaptive", "display": "summarized"}
        assert s.extra_args["output_config"] == {"effort": "high"}
        # Never in extra_body: the anthropic provider forwards it verbatim
        # and the gateway rejects it.
        assert s.extra_body is None

