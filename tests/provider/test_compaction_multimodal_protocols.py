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
from siada.models import model_base_config
from siada.models.model_base_config import ModelBaseConfig
from siada.models.model_run_config import ModelRunConfig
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
    route, _, model_alias = request.param.partition(":")
    protocol = route.removeprefix("li-")
    captured = []
    parallel_next = False
    request_observer = None

    async def respond(http_request):
        nonlocal parallel_next
        body = json.loads(http_request.content)
        captured.append({
            "method": http_request.method, "url": str(http_request.url),
            "path": http_request.url.path, "body": body,
            "headers": {
                key: value for key, value in http_request.headers.items()
                if key in {"authorization", "content-type", "x-goog-api-key", "openai-beta", "anthropic-version"}
                or "cache" in key or key.startswith("x-siada-")
                or key in {"uuid", "siada-trace-id", "x-sticky-key", "client-type"}
            },
        })
        if request_observer is not None:
            await request_observer(captured[-1])
        parallel = parallel_next
        parallel_next = False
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
            if parallel:
                payload["output"] = [
                    {
                        "id": f"fc_{index}", "type": "function_call", "status": "completed",
                        "call_id": f"call_{index}", "name": "inspect_evidence",
                        "arguments": json.dumps({"index": index}),
                    }
                    for index in range(2)
                ]
            events = [{"type": "response.completed", "sequence_number": 0, "response": payload}]
        else:
            answer = SUMMARY
            if any(
                item.get("role") == "system" and "reasoning_garbled" in str(item.get("content"))
                for item in body.get("messages", [])
            ):
                answer = '{"reasoning_garbled":false,"answer_garbled":false}'
            payload = {
                "id": "chatcmpl-synthetic", "object": "chat.completion", "created": 1, "model": body["model"],
                "choices": [{"index": 0, "message": {"role": "assistant", "content": answer}, "finish_reason": "stop"}],
            }
            stream = body.get("stream", False)
            common = {"id": payload["id"], "object": "chat.completion.chunk", "created": 1, "model": body["model"]}
            events = [
                {**common, "choices": [{"index": 0, "delta": {"role": "assistant", "content": answer}, "finish_reason": None}]},
                {**common, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
            ]
            if parallel:
                calls = [
                    {
                        "index": index, "id": f"call_{index}", "type": "function",
                        "function": {"name": "inspect_evidence", "arguments": json.dumps({"index": index})},
                    }
                    for index in range(2)
                ]
                events[0]["choices"][0]["delta"] = {"role": "assistant", "tool_calls": calls}
                events[1]["choices"][0]["finish_reason"] = "tool_calls"
        if stream:
            tail = b"data: [DONE]\n\n" if protocol == "chat" else b""
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse(*events) + tail)
        return httpx.Response(200, json=payload)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond), trust_env=False)
    google_client = None
    openai_client = None
    transport = None
    li_provider = None
    default_provider = None
    try:
        if route.startswith("li-"):
            pytest.importorskip("siada.internal.provider.li")
            from siada.internal.provider.li import gemini_transport, responses_transport, siada_client
            from siada.internal.provider.li.li_provider import LiProvider
            from siada.provider.gemini import transport as native_gemini_transport
            from siada.provider.li import chat_completions

            base_url = "https://synthetic.invalid/proxy/v1"
            route_config = lambda _: (base_url, "openai")
            if protocol == "gemini":
                module = gemini_transport
                alias = "gemini-3.5-flash"
                monkeypatch.setattr(module, "get_base_url_by_model", lambda _: (
                    "https://synthetic.invalid/proxy/v1beta", "gemini",
                ))
                monkeypatch.setattr(module, "_resolve_external_proxy_override", lambda *_: None)
                monkeypatch.setattr(native_gemini_transport, "genai", SimpleNamespace(
                    Client=lambda *, http_options, **kwargs: genai.Client(
                        **kwargs, http_options=http_options.model_copy(update={"httpx_async_client": http_client}),
                    ),
                ))
            else:
                module = responses_transport if protocol == "responses" else chat_completions
                alias = "gpt-5.4" if protocol == "responses" else "kivy-deepseek-v4-pro"
                monkeypatch.setattr(siada_client, "get_base_url_by_model", route_config)
                monkeypatch.setattr(chat_completions, "get_base_url_by_model", route_config)
                monkeypatch.setattr(chat_completions, "_resolve_external_proxy_override", lambda *_: None)
                if protocol == "responses":
                    monkeypatch.setattr(module, "AsyncOpenAI", lambda **kwargs: AsyncOpenAI(
                        **kwargs, http_client=http_client, max_retries=0,
                    ))
                else:
                    chat_client = chat_completions.ChatCompletionsClient
                    monkeypatch.setattr(module, "ChatCompletionsClient", lambda **kwargs: chat_client(
                        **kwargs, http_client=http_client,
                    ))

            async def synthetic_auth():
                return "synthetic-user", "synthetic-token"

            monkeypatch.setattr(module, "ensure_valid_auth", synthetic_auth)
            monkeypatch.setattr(module, "_build_extra_headers", lambda uid: {
                "uuid": uid, "X-Siada-Token": "synthetic-token", "X-Siada-User-ID": "synthetic-user",
                "X-Siada-Dedup": "synthetic-dedup",
            })
            monkeypatch.setattr(module, "uuid", SimpleNamespace(uuid4=lambda: "11111111-1111-4111-8111-111111111111"))
            if protocol == "responses":
                monkeypatch.setattr(module, "get_username", lambda: "synthetic-user")
                monkeypatch.setattr(module, "_generate_sticky_key", lambda _: "synthetic-sticky")
            elif protocol == "chat":
                monkeypatch.setattr(module, "_generate_session_fingerprint", lambda: "synthetic-dedup")
                monkeypatch.setattr(module, "_get_version", lambda: "0.0.0")
            li_provider = LiProvider()
            model = li_provider.get_model(model_alias or alias)
        elif model_alias:
            from siada.provider.default import chat_completions
            from siada.provider.default.default_provider import DefaultProvider

            monkeypatch.setenv("BASE_URL", "https://synthetic.invalid/v1")
            monkeypatch.setenv("API_KEY", "synthetic-key")
            chat_client = chat_completions.ChatCompletionsClient
            monkeypatch.setattr(chat_completions, "ChatCompletionsClient", lambda **kwargs: chat_client(
                **kwargs, http_client=http_client,
            ))
            default_provider = DefaultProvider()
            model = default_provider.get_model(model_alias)
        elif protocol == "gemini":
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
        def return_parallel_tools():
            nonlocal parallel_next
            parallel_next = True

        def observe_requests(observer):
            nonlocal request_observer
            request_observer = observer

        yield SimpleNamespace(
            protocol=protocol, route=route, model=model, info=info, config=config, captured=captured,
            return_parallel_tools=return_parallel_tools, observe_requests=observe_requests,
        )
    finally:
        if li_provider is not None:
            await li_provider.aclose()
        if default_provider is not None:
            await default_provider.aclose()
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


NATIVE_WIRE_ROUTES = (
    "gemini", "responses", "chat", "li-responses", "li-chat", "li-gemini",
    "chat:glm-5.3", "chat:qwen3.7-plus", "chat:deepseek-v4-pro", "chat:kimi-k3",
    "li-chat:lpai-glm-5.3", "li-chat:kivy-qwen-3.7-plus", "li-chat:kivy-kimi-k3_1-pro",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("protocol_runtime", NATIVE_WIRE_ROUTES, indirect=True)
async def test_jsonl_reopen_and_observation_preserve_native_wire_request(protocol_runtime, baseline, monkeypatch, stream):
    legacy, migrated = await collect_native_wire_requests(
        protocol_runtime, baseline, monkeypatch, stream=stream, formats=(False, True),
    )
    assert legacy == migrated


async def collect_native_wire_requests(protocol_runtime, baseline, monkeypatch, *, stream, formats):
    from itertools import count
    from uuid import UUID


    from siada.services import effective_context_session
    from siada.services.file_session import FileSession

    monkeypatch.setattr("siada.agent_hub.context_filter.utils._tokenizer_source", lambda _: "synthetic")
    requests_per_turn = 2 if protocol_runtime.model.model == "lpai-glm-5.3" else 1
    pair = []
    for use_jsonl in formats:
        ids = count(1)
        admission_ids = count(100)
        monkeypatch.setattr(effective_context_session, "uuid", SimpleNamespace(
            uuid4=lambda: UUID(int=next(admission_ids)),
        ))
        monkeypatch.setattr("siada.provider.gemini.stream_handler.uuid", SimpleNamespace(
            uuid4=lambda: SimpleNamespace(hex=f"{next(ids):032x}"),
        ))
        workspace = baseline.workspace("wire-jsonl" if use_jsonl else "wire-json")
        session = baseline.session("wire", workspace=workspace)
        store = session.openai_session
        await store.add_items([
            {"role": "user", "content": "Inspect a synthetic design."},
            {
                "type": "function_call", "id": "fc_synthetic", "call_id": "call_synthetic",
                "name": "inspect", "arguments": "{\"subject\":\"design\"}", "status": "completed",
            },
            {"type": "function_call_output", "call_id": "call_synthetic", "output": "Synthetic tool evidence."},
            {"role": "assistant", "content": "Ready for the next constraint."},
        ])
        before = await store.migrate_legacy_context(allow_history_only=True)
        if use_jsonl:
            store.migrate_to_jsonl_sync()
            binding = store.frontend_history_binding("synthetic-client")
            assert binding is not None
            assert store.record_frontend_operation(
                {
                    **binding, "type": "ui.panel_toggled", "requestId": "wire-observation",
                    "payload": {"panel": "diff", "open": True},
                },
                "synthetic-client", received_at="2026-01-01T00:00:00.000Z",
            )
        session.state.openai_session = FileSession.from_file(store.session_file)
        assert await session.openai_session.get_context_snapshot() == before
        start = len(protocol_runtime.captured)
        first = await run_default(
            baseline, session, protocol_runtime.model, stream=stream,
            input=[request(inline_image(1), "Apply the next constraint.")],
        )
        assert len(protocol_runtime.captured) == start + requests_per_turn
        first_context = await session.openai_session.get_context_snapshot()
        session.state.openai_session = FileSession.from_file(store.session_file)
        second = await run_default(
            baseline, session, protocol_runtime.model, stream=stream,
            input="Confirm the result after reopening.",
        )
        assert len(protocol_runtime.captured) == start + 2 * requests_per_turn
        wire = protocol_runtime.captured[start:]
        if protocol_runtime.route.startswith("li-"):
            assert wire[0]["path"].startswith("/proxy/")
            assert wire[0]["headers"]["x-siada-token"] == "synthetic-token"
        pair.append({
            "http": wire, "outputs": [first.final_output, second.final_output],
            "contexts": [before, first_context, await session.openai_session.get_context_snapshot()],
        })
    return pair


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "protocol_runtime", ["responses", "li-chat:kivy-kimi-k3_1-pro"], indirect=True,
)
async def test_jsonl_chain_matches_json_after_routed_delivery_and_compaction(
    protocol_runtime, baseline, monkeypatch,
):
    pairs = await collect_routed_delivery_and_compaction(
        protocol_runtime, baseline, monkeypatch, formats=(False, True),
    )
    for left, right in zip(pairs[0], pairs[1], strict=True):
        if isinstance(left, dict):
            for key in left.keys() | right.keys():
                assert left[key] == right[key], key
        else:
            assert left == right


async def collect_routed_delivery_and_compaction(
    protocol_runtime, baseline, monkeypatch, *, formats, pinned=False,
):
    from datetime import datetime, timezone
    from unittest.mock import AsyncMock
    from uuid import UUID

    from agents import function_tool

    from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
    from siada.im.feishu.ipc_handler import IpcMessageHandler
    from siada.services import background_task_state, effective_context_session, file_session, session_runtime_state
    from siada.services.session_runtime_state import load_state, notification_identity
    from tests.session.baseline.test_state_resume import load_and_restore

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 1, 1, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(background_task_state, "datetime", FixedClock)
    monkeypatch.setattr(background_task_state, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(file_session, "datetime", FixedClock)
    monkeypatch.setattr("siada.agent_hub.context_filter.utils._tokenizer_source", lambda _: "synthetic")
    pairs = []
    for jsonl in formats:
        ids = iter(range(100, 200))
        monkeypatch.setattr(effective_context_session, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(ids))))
        usage_ids = iter(range(300, 400))
        monkeypatch.setattr(session_runtime_state, "uuid", SimpleNamespace(uuid4=lambda: UUID(int=next(usage_ids))))
        workspace = baseline.workspace("chain-jsonl" if jsonl else "chain-json")
        session = baseline.session("chain", workspace=workspace)
        store = session.openai_session
        for index in range(4):
            await store.add_items([
                {"role": "user", "content": f"Inspect synthetic task {index}."},
                {"role": "assistant", "content": f"Observed synthetic evidence {index}. " * 40},
            ])
        await store.migrate_legacy_context(allow_history_only=True)
        if jsonl:
            store.migrate_to_jsonl_sync()
        context = baseline.context(session)
        start = len(protocol_runtime.captured)
        calls = []

        @function_tool
        async def inspect_evidence(index: int) -> str:
            calls.append(index)
            return f"Synthetic tool result {index}."

        protocol_runtime.return_parallel_tools()
        first = await run_default(
            baseline, session, protocol_runtime.model, stream=True, context=context,
            input="Start chain.", tools=[inspect_evidence], hooks=SiadaRunHooks(processors=[]),
        )
        assert sorted(calls) == [0, 1]
        assert len(protocol_runtime.captured) == start + 2
        tool_follow_up = json.dumps(protocol_runtime.captured[-1]["body"])
        assert "Synthetic tool result 0." in tool_follow_up
        assert "Synthetic tool result 1." in tool_follow_up
        sender = SimpleNamespace(
            send_card_json=AsyncMock(return_value="synthetic-lark-message"),
            send_im=AsyncMock(return_value="synthetic-lark-notification"),
        )
        ipc = IpcMessageHandler(
            card_sender=sender, get_routed_session_id=lambda *args: session.session_id,
            get_session=lambda _: session, is_single_chat=lambda _: True,
            resolve_notify_email=lambda: None, resolve_preferred_language=lambda: "en",
        )
        await ipc.enqueue("Synthetic Feishu quote.", source_session_id="synthetic-lark-origin")
        routing = SimpleNamespace(chats={"synthetic-chat": {}}, open_ids={})
        await ipc.drain_pending(routing)
        await ipc.enqueue("Synthetic Feishu notification.")
        storage_ids = iter(range(200, 300))
        with monkeypatch.context() as patches:
            if pinned:
                # The pinned writer imported uuid inside _add_items_sync.
                import uuid

                patches.setattr(uuid, "uuid4", lambda: UUID(int=next(storage_ids)))
            else:
                patches.setattr(file_session, "uuid4", lambda: UUID(int=next(storage_ids)))
            await ipc.drain_pending(routing)
        sender.send_card_json.assert_awaited_once()
        sender.send_im.assert_awaited_once()
        routed = (await store.get_context_snapshot())["routed_items"]
        assert routed[0]["message_id"] == "synthetic-lark-message"
        background_task_state.record_launch(context, "synthetic-child", "Read synthetic evidence")
        note = "Synthetic background completion."
        background_task_state.record_result(context, "synthetic-child", "completed", note)
        context.hook_pending_contexts.append("Synthetic long-session reminder.")
        second = await run_default(
            baseline, session, protocol_runtime.model, stream=True, context=context,
            input="Process the queued notification.", hooks=SiadaRunHooks(processors=[]),
        )
        second_wire = protocol_runtime.captured[-1]["body"]
        assert json.dumps(second_wire).count(note) == 1
        assert json.dumps(second_wire).count("Synthetic Feishu notification.") == 1
        assert json.dumps(second_wire).count("Synthetic long-session reminder.") == 1
        delivered = load_state(store.session_folder, store.session_id)
        assert delivered["background_tasks"]["synthetic-child"]["notification_status"] == "delivered"

        snapshot = await store.get_context_snapshot()
        event = None
        if jsonl:
            from siada.services.compaction_event import CompactionEvent

            event = CompactionEvent.for_snapshot(store, snapshot, trigger="manual")
            assert event is not None
            await event.start_async("SummarizeWithHeaderCompaction")
        strategy = SummarizeWithHeaderCompaction(recent_tokens=1)
        result = await strategy.compact(
            protocol_runtime.config, snapshot["items"], counting_info=protocol_runtime.info,
        )
        assert result.compacted
        assert len(protocol_runtime.captured) == start + 4
        summary_wire = protocol_runtime.captured[-1]["body"]
        assert summary_wire["stream"] is True
        assert "Create a task checkpoint" in json.dumps(summary_wire)
        if event is not None:
            event.commit(result.messages)
        else:
            await store.replace_context_items(result.messages, expected_version=snapshot["context_version"])
        fresh = baseline.session("chain-fresh", workspace=workspace)
        load_and_restore(session, fresh)
        assert fresh.openai_session is not store
        assert fresh.openai_session.context_file.suffix == (".jsonl" if jsonl else ".json")
        resume_note = fresh.state.pending_session_resume_note
        resumed = await run_default(
            baseline, fresh, protocol_runtime.model, stream=True,
            context=baseline.context(fresh), input="Continue after reopening.", hooks=SiadaRunHooks(processors=[]),
        )
        assert "[Session resume notice]" in json.dumps(protocol_runtime.captured[-1]["body"])
        assert note not in json.dumps(protocol_runtime.captured[-1]["body"])
        state = load_state(store.session_folder, store.session_id)
        assert state["pending_notifications"] == []
        assert state["delivered_notifications"] == [
            notification_identity(text) for text in (
                "Synthetic long-session reminder.", note, resume_note,
            )
        ]
        final = await fresh.openai_session.get_context_snapshot()
        assert final["routed_items"] == routed
        outputs = [first.final_output, second.final_output, resumed.final_output]
        assert outputs == [SUMMARY, SUMMARY, SUMMARY]
        pairs.append((
            protocol_runtime.captured[start:], outputs, snapshot, final, state,
        ))
        assert len(pairs[-1][0]) == 5
    return pairs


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
    assert not protocol_runtime.captured[0]["body"].get("tools")
    assert_wire_images(protocol_runtime, images, stream=True)
    assert history == original


@pytest.mark.asyncio
@pytest.mark.parametrize("use_override", [False, True], ids=["main-model", "override-model"])
@pytest.mark.parametrize("max_tokens", [16_384, None], ids=["configured", "unset"])
async def test_compaction_serializes_selected_model_output_limit(protocol_runtime, monkeypatch, use_override, max_tokens):
    summary_model = protocol_runtime.model.model
    summary_config = ModelBaseConfig(summary_model, context_window=100_000, max_tokens=max_tokens)
    main_config = summary_config
    if use_override:
        main_model = "gpt-4o" if protocol_runtime.protocol != "chat" else "gemini-3.5-flash"
        main_config = ModelBaseConfig(main_model, context_window=100_000, max_tokens=32_768)
        monkeypatch.setenv("SIADA_COMPACT_MODEL", summary_model)
        monkeypatch.setenv("SIADA_REMOTE_MODEL_CONFIG", "0")
        monkeypatch.setattr(model_base_config, "_user_model_settings", [main_config, summary_config])
    config = ModelRunConfig(main_config.model_name, model_config=main_config)
    config.provider = "default"

    summary = await TurnPruneSummaryCompaction().call_llm_to_compact(
        config, [{"role": "user", "content": "Summarize the synthetic task."}],
    )

    assert summary == SUMMARY
    (request,) = protocol_runtime.captured
    params = request["body"]
    field = "max_tokens"
    if protocol_runtime.protocol == "gemini":
        params = params["generationConfig"]
        field = "maxOutputTokens"
    elif protocol_runtime.protocol == "responses":
        field = "max_output_tokens"
    if max_tokens is None:
        assert field not in params
    else:
        assert params[field] == max_tokens
    assert config.model_name == main_config.model_name
    assert config.max_tokens == main_config.max_tokens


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
