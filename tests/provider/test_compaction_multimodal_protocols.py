"""Exercise multimodal compaction through native SDK HTTP serialization."""

from __future__ import annotations

import base64
import copy
import json
import logging
from types import SimpleNamespace

import httpx
import pytest
import pytest_asyncio
from agents.exceptions import UserError
from google import genai
from google.genai import types
from openai import AsyncOpenAI

from siada.agent_hub.context_filter import api_message_transfer_filter as transfer, compaction_strategy as shared
from siada.agent_hub.context_filter import request_token_estimator as estimator
from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction
from siada.agent_hub.context_filter.turn_prune_compaction_strategy import TurnPruneSummaryCompaction
from siada.entrypoint.interaction.turn import conversation_turn
from siada.provider import one_shot, provider_factory
from siada.provider.default.chat_completions import DefaultOpenAIChatCompletionsModel
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.gemini import GeminiModel
from siada.provider.gemini.stream_handler import GeminiResponseAssembly
from siada.provider.reasoning_replay import should_replay_reasoning_content
from siada.provider.responses.responses_model import ResponsesModel
from siada.provider.token_counting import token_counting_info_from_model
from tests.agent_hub.context_filter.test_compaction_multimodal_context import inline_image, prompt_text, request, understanding_context
from tests.fixtures.compaction_images import synthetic_images
from tests.session.baseline.conftest import baseline
from tests.session.baseline.test_default_context_cutover import run_default


SUMMARY = "<context>Continue implementing the retained image request.</context>"
_REAL_TRY_COMPACT = transfer.ApiMessageTransferFilter._try_compact_real_api_messages


def sse(*events: dict) -> bytes:
    return b"".join(b"data: " + json.dumps(event).encode() + b"\n\n" for event in events)


@pytest_asyncio.fixture(params=["gemini", "responses", "chat"])
async def protocol_runtime(request, baseline, monkeypatch):
    protocol = request.param
    captured = []

    async def respond(http_request):
        body = json.loads(http_request.content)
        captured.append({"path": http_request.url.path, "body": body})
        if protocol == "gemini":
            payload = {
                "candidates": [{"content": {"role": "model", "parts": [{"text": SUMMARY}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 10, "totalTokenCount": 30},
            }
            stream = http_request.url.path.endswith(":streamGenerateContent")
            events = [payload]
        elif protocol == "responses":
            payload = {
                "id": "resp-synthetic", "object": "response", "created_at": 1, "status": "completed",
                "model": body["model"], "output": [{
                    "id": "msg-synthetic", "type": "message", "role": "assistant", "status": "completed",
                    "content": [{"type": "output_text", "text": SUMMARY, "annotations": []}],
                }],
                "usage": {"input_tokens": 20, "output_tokens": 10, "total_tokens": 30,
                          "input_tokens_details": {"cached_tokens": 0}, "output_tokens_details": {"reasoning_tokens": 0}},
            }
            stream = body.get("stream", False)
            events = [{"type": "response.completed", "sequence_number": 0, "response": payload}]
        else:
            payload = {
                "id": "chatcmpl-synthetic", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": SUMMARY}, "finish_reason": "stop"}],
            }
            stream = body.get("stream", False)
            common = {"id": payload["id"], "object": "chat.completion.chunk", "created": 1, "model": body["model"]}
            events = [
                {**common, "choices": [{"index": 0, "delta": {"role": "assistant", "content": SUMMARY}, "finish_reason": None}]},
                {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
        if stream:
            tail = b"data: [DONE]\n\n" if protocol == "chat" else b""
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events) + tail)
        return httpx.Response(200, json=payload)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
    google_client = None
    openai_client = None
    transport = None
    try:
        if protocol == "gemini":
            google_client = genai.Client(vertexai=False, api_key="synthetic-key", http_options=types.HttpOptions(
                base_url="https://synthetic.invalid", api_version="v1beta", httpx_async_client=http_client,
                retry_options=types.HttpRetryOptions(attempts=1),
            ))
            model = GeminiModel("gemini-3.5-flash", client=google_client)
        else:
            openai_client = AsyncOpenAI(
                api_key="synthetic-key", base_url="https://synthetic.invalid/v1", http_client=http_client, max_retries=0,
            )
            if protocol == "responses":
                transport = DefaultResponsesTransport()
                monkeypatch.setattr(transport, "_get_client", lambda: openai_client)
                model = ResponsesModel("gpt-5.4", transport)
            else:
                model = DefaultOpenAIChatCompletionsModel(
                    "gpt-4o", SimpleNamespace(get_client=lambda: openai_client), should_replay_reasoning_content,
                )
        info = token_counting_info_from_model(model)
        provider = SimpleNamespace(get_model=lambda _: model, get_token_counting_info=lambda _: info)
        monkeypatch.setattr(one_shot, "get_provider", lambda _: provider)
        monkeypatch.setattr(provider_factory, "get_provider", lambda _: provider)
        monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
        config = SimpleNamespace(model_name=model.model, provider="default", context_window=100_000)
        yield SimpleNamespace(protocol=protocol, model=model, info=info, config=config, captured=captured)
    finally:
        if transport is not None:
            await transport.aclose()
        if openai_client is not None:
            await openai_client.close()
        if google_client is not None:
            await google_client.aio.aclose()
            google_client.close()
        await http_client.aclose()


def assert_wire_images(runtime, images: list[dict], *, stream: bool) -> str:
    sent = runtime.captured[-1]
    body = sent["body"]
    if runtime.protocol == "gemini":
        method = "streamGenerateContent" if stream else "generateContent"
        assert sent["path"] == f"/v1beta/models/{runtime.model.model}:{method}"
        parts = body["contents"][-1]["parts"]
        text = parts[0]["text"]
        assert len(parts) == len(images) + 1
        for part, image in zip(parts[1:], images, strict=True):
            url = image["image_url"]
            if url.startswith("data:"):
                header, encoded = url.split(",", 1)
                native = part["inlineData"]
                assert native["mimeType"] == header[5:-7]
                assert base64.urlsafe_b64decode(native["data"]) == base64.b64decode(encoded)
            else:
                assert part == {"fileData": {"fileUri": url, "mimeType": "image/png"}}
    elif runtime.protocol == "responses":
        assert sent["path"] == "/v1/responses"
        assert body.get("stream", False) is stream
        parts = body["input"][-1]["content"]
        text = parts[0]["text"]
        assert parts[1:] == images
    else:
        assert sent["path"] == "/v1/chat/completions"
        assert body.get("stream", False) is stream
        parts = body["messages"][-1]["content"]
        text = parts[0]["text"]
        assert parts[1:] == [
            {"type": "image_url", "image_url": {"url": image["image_url"], "detail": image.get("detail", "auto")}}
            for image in images
        ]
    assert "base64," not in text
    assert "provider_data" not in json.dumps(body)
    return text


def retained_images(*, legacy: bool = True) -> tuple[list, list[dict]]:
    first, second, third = inline_image(80_000), inline_image(1), inline_image(2)
    second_part = {"type": "image_url", "image_url": second["image_url"], "detail": second["detail"]} if legacy else second
    recent = [
        request(first), request(second_part, "Preserve this second design constraint."),
        {"type": "function_call", "call_id": "latest", "name": "view", "arguments": "{}"},
        {"type": "function_call_output", "call_id": "latest", "output": [
            {"type": "input_text", "text": "Current visual verification evidence."}, third,
        ]},
    ]
    return recent, [first, second, third]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("limit_offset", [1, 0, -1], ids=["below", "at", "over"])
async def test_uploaded_image_budget_at_http_boundary(
    protocol_runtime, baseline, synthetic_images, monkeypatch, caplog, stream, limit_offset,
):
    runtime = protocol_runtime
    path = synthetic_images["detailed"]
    logger = logging.getLogger(__name__)
    caplog.set_level(logging.INFO, logger=logger.name)
    monkeypatch.setattr(conversation_turn, "logger", logger)
    monkeypatch.setattr(estimator, "logger", logger)
    items = conversation_turn._build_multimodal_input("Inspect the synthetic attachment.", [str(path)])
    picture = items[0]["content"][1]
    budget = shared.calculate_tokens(runtime.model.model, items, counting_info=runtime.info)
    budget += shared.calculate_tokens(runtime.model.model, "# Test", counting_info=runtime.info)
    limit = budget + limit_offset
    session = baseline.session()
    context = baseline.context(session)
    context.model_run_config.context_window = (limit * 10 + 8) // 9
    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", _REAL_TRY_COMPACT)

    if limit_offset < 0:
        with pytest.raises(shared.CompactionBudgetError, match=rf"{budget} > {limit}"):
            await run_default(baseline, session, runtime.model, stream=stream, context=context, input=items)
        assert not runtime.captured
    else:
        result = await run_default(baseline, session, runtime.model, stream=stream, context=context, input=items)
        assert result.final_output == SUMMARY
        assert len(runtime.captured) == 1
        assert_wire_images(runtime, [picture], stream=stream)

    log = next(record.getMessage() for record in caplog.records if "[CTX-BUILD][effective]" in record.getMessage())
    assert "user_images=1 tool_images=0" in log
    assert f"budget_tokens={budget}" in log and f"request_limit={limit}" in log
    if runtime.protocol == "gemini":
        assert "native_media_tokens=8192 image_estimator=gemini:media_reserve" in log
    else:
        assert "image_tokens=85" in log
    assert "[multimodal] status=attached" in caplog.text
    assert str(path) not in caplog.text and picture["image_url"] not in caplog.text
    assert "Inspect the synthetic attachment" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_multimodal_summary_content_reaches_native_http_without_text_payloads(protocol_runtime, stream):
    recent, images = retained_images()
    original = copy.deepcopy(recent)
    strategy = TurnPruneSummaryCompaction()
    content = strategy._build_compaction_user_prompt(
        retained_recent=recent, current_instructions="# Scope\nKeep the design constraints.", compaction_prompt="generic",
    )
    admitted = [{"role": "system", "content": strategy._get_compaction_system_prompt()}, {"role": "user", "content": content}]
    tokens = shared.calculate_tokens(protocol_runtime.model.model, admitted, counting_info=protocol_runtime.info)
    assert tokens < 75_000
    if protocol_runtime.protocol == "gemini":
        assert tokens > len(images) * 8192
    response = await one_shot.one_shot_completion(
        admitted[1:], model=protocol_runtime.model.model, provider="default",
        system_instructions=admitted[0]["content"], stream=stream,
    )

    assert one_shot.extract_response_text(response) == SUMMARY
    assert len(protocol_runtime.captured) == 1
    text = assert_wire_images(protocol_runtime, images, stream=stream)
    assert understanding_context(text)["retained_recent_interactions"][1]["content"][0] == recent[1]["content"][0]
    assert recent == original


@pytest.mark.asyncio
@pytest.mark.parametrize("strategy_type", [SummarizeWithHeaderCompaction, TurnPruneSummaryCompaction])
async def test_shared_compaction_admission_uses_the_actual_protocol_route(protocol_runtime, strategy_type):
    recent, images = retained_images(legacy=protocol_runtime.protocol == "gemini")
    history = [
        {"role": "user", "content": "Earlier superseded request."},
        {"role": "assistant", "content": "Old context " * 1000}, *recent,
    ]
    original = copy.deepcopy(history)
    recent_tokens = shared.calculate_tokens(protocol_runtime.model.model, recent, counting_info=protocol_runtime.info)
    result = await strategy_type(recent_tokens=recent_tokens).compact(
        protocol_runtime.config, history, fixed_overhead_tokens=2_000, counting_info=protocol_runtime.info,
    )

    assert result.compacted
    assert result.messages[-len(recent):] == recent
    assert len(protocol_runtime.captured) == 1
    assert_wire_images(protocol_runtime, images, stream=True)
    assert history == original


@pytest.mark.asyncio
async def test_native_images_survive_summary_history_pruning_for_each_protocol(protocol_runtime):
    recent = [request(inline_image(80_000))]
    history = []
    for index in range(30):
        history.extend([
            {"role": "user", "content": f"Historical task {index}."},
            {"role": "assistant", "content": "Old verification evidence " * 1000},
        ])
    original = copy.deepcopy((history, recent))
    budget = 24_000
    summary = await TurnPruneSummaryCompaction().call_llm_to_compact(
        protocol_runtime.config, history, retained_recent=recent, budget_tokens=budget,
    )

    assert summary == SUMMARY
    text = assert_wire_images(protocol_runtime, [recent[0]["content"][1]], stream=True)
    context = understanding_context(text)
    assert 0 < context["replacement_history_omitted_items"] < len(history)
    body = protocol_runtime.captured[-1]["body"]
    if protocol_runtime.protocol == "gemini":
        admitted = [types.Content.model_validate(content).model_dump(mode="json", exclude_none=True) for content in body["contents"]]
        admitted.append(body["systemInstruction"])
    else:
        admitted = body["messages"] if protocol_runtime.protocol == "chat" else [
            {"role": "system", "content": body["instructions"]}, *body["input"],
        ]
    assert shared.calculate_tokens(
        protocol_runtime.model.model, admitted, counting_info=protocol_runtime.info,
    ) <= budget
    assert (history, recent) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_remote_image_uri_keeps_native_protocol_representation(protocol_runtime, stream):
    image = {"type": "input_image", "image_url": "https://synthetic.invalid/design.png", "detail": "low"}
    content = SummarizeWithHeaderCompaction()._build_compaction_user_prompt(
        retained_recent=[request(image)], current_instructions=None, compaction_prompt="generic",
    )
    response = await one_shot.one_shot_completion(
        [{"role": "user", "content": content}], model=protocol_runtime.model.model,
        provider="default", stream=stream,
    )

    assert one_shot.extract_response_text(response) == SUMMARY
    assert_wire_images(protocol_runtime, [image], stream=stream)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_openai_file_image_reference_is_not_reinterpreted_by_other_protocols(protocol_runtime, stream):
    image = {"type": "input_image", "file_id": "file-synthetic-design", "detail": "auto"}
    recent = [request(image)]
    original = copy.deepcopy(recent)
    content = SummarizeWithHeaderCompaction()._build_compaction_user_prompt(
        retained_recent=recent, current_instructions=None, compaction_prompt="generic",
    )

    async def send():
        return await one_shot.one_shot_completion(
            [{"role": "user", "content": content}], model=protocol_runtime.model.model,
            provider="default", stream=stream,
        )

    if protocol_runtime.protocol == "responses":
        response = await send()
        assert one_shot.extract_response_text(response) == SUMMARY
        assert_wire_images(protocol_runtime, [image], stream=stream)
    else:
        with pytest.raises(UserError):
            await send()
        assert not protocol_runtime.captured
    assert recent == original


@pytest.mark.asyncio
async def test_summary_admission_counts_native_image_cost_before_http(protocol_runtime):
    strategy = TurnPruneSummaryCompaction(compaction_prompt="generic")
    recent = [request(inline_image(80_000))]
    content = strategy._build_compaction_user_prompt(
        retained_recent=recent, current_instructions=None, compaction_prompt="generic",
    )
    system = {"role": "system", "content": strategy._get_compaction_system_prompt()}
    native_cost = shared.calculate_tokens(
        protocol_runtime.model.model, [system, {"role": "user", "content": content}], counting_info=protocol_runtime.info,
    )
    text_cost = shared.calculate_tokens(
        protocol_runtime.model.model, [system, {"role": "user", "content": prompt_text(content)}], counting_info=protocol_runtime.info,
    )
    assert native_cost > text_cost
    with pytest.raises(shared.CompactionError, match="understanding context exceeds"):
        await strategy.call_llm_to_compact(
            protocol_runtime.config, [{"role": "user", "content": "Earlier task."}],
            retained_recent=recent, budget_tokens=native_cost - 1,
        )
    assert not protocol_runtime.captured


@pytest.mark.asyncio
async def test_signed_gemini_history_and_model_override_keep_protocol_boundaries(protocol_runtime, monkeypatch):
    origin = {"provider": "google", "model": "gemini-3.5-flash", "backend": "gemini_api"}
    assembly = GeminiResponseAssembly(origin)
    signed = [
        {"text": "Synthetic earlier reasoning.", "thought": True, "thoughtSignature": "cmVhc29u"},
        {"text": "Synthetic earlier explanation.", "thoughtSignature": "dGV4dA=="},
        {"functionCall": {"name": "lookup", "args": {"value": 1}}, "thoughtSignature": "dG9vbA=="},
    ]
    assembly.add(types.GenerateContentResponse.model_validate({
        "candidates": [{"content": {"role": "model", "parts": signed}, "finishReason": "STOP"}],
    }))
    items = [item.model_dump(mode="json", exclude_unset=True) for item in assembly.finalize()]
    call = next(item for item in items if item["type"] == "function_call")
    history = [
        {"role": "user", "content": "Earlier task."}, *items,
        {"type": "function_call_output", "call_id": call["call_id"], "output": "Synthetic saved result."},
    ]
    recent = [request(inline_image(80_000))]
    original = copy.deepcopy((history, recent))
    config = copy.copy(protocol_runtime.config)
    config.model_name = "gpt-4o" if protocol_runtime.protocol == "gemini" else "gemini-3.5-flash"
    monkeypatch.setenv("SIADA_COMPACT_MODEL", protocol_runtime.model.model)
    summary = await TurnPruneSummaryCompaction().call_llm_to_compact(
        config, history, retained_recent=recent, budget_tokens=75_000,
    )

    assert summary == SUMMARY
    assert_wire_images(protocol_runtime, [recent[0]["content"][1]], stream=True)
    body = protocol_runtime.captured[-1]["body"]
    encoded = json.dumps(body)
    assert "Synthetic earlier explanation." in encoded
    assert "Synthetic saved result." in encoded
    if protocol_runtime.protocol == "gemini":
        model_parts = [part for content in body["contents"] if content["role"] == "model" for part in content["parts"]]
        assert model_parts == signed
    else:
        assert "thoughtSignature" not in encoded and "thought_signature" not in encoded
    assert (history, recent) == original
