"""Offline HTTP-boundary diagnostics, prefix parity and request ownership."""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import httpx2
import pytest
from agents import ModelSettings
from agents.models.interface import ModelTracing
from openai import APIConnectionError, AsyncOpenAI

from siada.foundation.log_category import LogCategory
from siada.foundation.logging import CategoryFilter
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.responses import cache_diagnostics as diagnostics
from siada.provider.responses.responses_model import ResponsesModel


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _response(response_id="resp_synthetic"):
    return {
        "id": response_id, "created_at": 1, "model": "gpt-6-luna", "object": "response",
        "status": "completed", "parallel_tool_calls": False, "tool_choice": "auto",
        "tools": [], "output": [],
        "usage": {
            "input_tokens": 100, "input_tokens_details": {"cached_tokens": 80},
            "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 5},
            "total_tokens": 110,
        },
    }


def _http_response(request, response_id="resp_synthetic", *, http_module=httpx):
    response = _response(response_id)
    if json.loads(request.content).get("stream"):
        event = {"type": "response.completed", "sequence_number": 0, "response": response}
        return http_module.Response(200, headers={"content-type": "text/event-stream", "x-request-id": response_id},
                              content=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
    return http_module.Response(200, headers={"x-request-id": response_id}, json=response)


def _arguments(items, *, settings=None):
    return {
        "system_instructions": "Synthetic instructions: 你好", "input": items,
        "model_settings": settings or ModelSettings(), "tools": [], "output_schema": None,
        "handoffs": [], "tracing": ModelTracing.DISABLED, "previous_response_id": None,
        "conversation_id": None, "prompt": None,
    }


async def _call(model, *, streaming, items, settings=None):
    arguments = _arguments(items, settings=settings)
    if streaming:
        return [event async for event in model.stream_response(**arguments)]
    return await model.get_response(**arguments)


@pytest.fixture
def captured(monkeypatch):
    monkeypatch.setenv("SIADA_RESPONSES_CACHE_DIAGNOSTICS", "1")
    records = []
    monkeypatch.setattr(diagnostics, "_emit", lambda stage, payload: records.append((stage, payload)))
    return records


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("http_stack", ["httpx", "httpx2", "sdk-default"])
async def test_fingerprints_use_final_sdk_body_and_raw_usage(captured, monkeypatch, streaming, http_stack):
    requests = []
    http_module = httpx if http_stack == "httpx" else httpx2

    def respond(request):
        requests.append(request)
        return _http_response(request, http_module=http_module)

    transport = DefaultResponsesTransport()
    options = {}
    mock_transport = http_module.MockTransport(respond)
    if http_stack != "sdk-default":
        options["http_client"] = http_module.AsyncClient(transport=mock_transport)
    async with AsyncOpenAI(
        api_key="synthetic-secret", base_url="https://responses.example/v1", max_retries=0, **options,
    ) as client:
        if http_stack == "sdk-default":
            # Preserve SDK default client construction and hook dispatch. Replace
            # only transport selection, including environment-proxy mounts.
            assert isinstance(client._client, httpx2.AsyncClient)
            monkeypatch.setattr(client._client, "_transport_for_url", lambda url: mock_transport)
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model="openai/responses/gpt-6-luna", transport=transport)
        # SDK extra_body merging must be observed, not guessed from model params.
        settings = ModelSettings(extra_body={
            "instructions": "Final synthetic instructions", "tools": [{"type": "web_search"}],
            "prompt_cache_key": "synthetic-cache-key",
        }, extra_headers={
            "uuid": "wire-synthetic", "X-Siada-Task-ID": "session-goalverify-synthetic",
            "X-Siada-Event-Type": "GoalVerifier", "X-Sticky-Key": "synthetic-sticky",
        })
        items = [{"role": "user", "content": "Synthetic private conversation"}]
        result = await _call(model, streaming=streaming, items=items, settings=settings)
        assert len(client._client.event_hooks["request"]) == 1

    body = json.loads(requests[0].content)
    request_record = next(payload for stage, payload in captured if stage == "request")
    assert request_record["model"] == "gpt-6-luna"
    assert request_record["stream"] is streaming
    assert request_record["body_sha256"] == hashlib.sha256(requests[0].content).hexdigest()
    for field in ("instructions", "tools", "input"):
        assert request_record[f"{field}_sha256"] == _digest(body[field])
    assert request_record["params_sha256"] == _digest({k: v for k, v in body.items() if k not in {"input", "stream"}})
    assert request_record["task_id"] == "session-goalverify-synthetic"
    assert request_record["event_type"] == "GoalVerifier"
    assert request_record["sticky_key_sha256"] == _digest("synthetic-sticky")
    assert request_record["prompt_cache_key_sha256"] == _digest("synthetic-cache-key")
    response_record = next(payload for stage, payload in captured if stage == "response")
    assert response_record["diagnostic_id"] == request_record["diagnostic_id"]
    assert response_record["wire_uuid"] == "wire-synthetic"
    assert response_record["upstream_request_id"] == "resp_synthetic"
    assert response_record["reported_input_tokens"] == 100
    assert response_record["input_tokens_total"] == 100
    assert response_record["uncached_input_tokens"] == 20
    assert response_record["cached_tokens"] == 80
    assert response_record["output_tokens"] == 10
    assert response_record["reasoning_tokens"] == 5
    assert response_record["total_tokens"] == 110
    normalized_usage = result[-1].response.usage if streaming else result.usage
    assert normalized_usage.input_tokens == 20
    serialized = json.dumps(captured)
    for private in ("synthetic-secret", "Synthetic private conversation", "Final synthetic instructions",
                    "synthetic-cache-key", "synthetic-sticky"):
        assert private not in serialized
    assert diagnostics._active.get() is None


def test_prefix_digests_detect_item_schema_order_and_parameter_drift():
    main = {
        "instructions": "synthetic", "tools": [{"name": "read"}, {"name": "search"}],
        "input": [{"id": "item-1", "role": "user", "content": "一"},
                  {"id": "item-2", "role": "assistant", "content": "two"}],
        "reasoning": {"effort": "high"}, "prompt_cache_key": "synthetic-key",
    }
    verifier = copy.deepcopy(main)
    verifier["stream"] = True
    verifier["input"].append({"role": "user", "content": "Verify"})
    summary = diagnostics._request_summary(json.dumps(main).encode())
    verify_summary = diagnostics._request_summary(json.dumps(verifier).encode())
    assert summary["input_prefix_sha256"][-1] == verify_summary["input_prefix_sha256"][len(main["input"]) - 1]
    assert summary["params_sha256"] == verify_summary["params_sha256"]
    assert summary["input_sha256"] != verify_summary["input_sha256"]
    for changed in (
        {"id": "new-id", "role": "user", "content": "一"},
        {"id": "item-1", "role": "user", "content": "changed"},
    ):
        mutated = copy.deepcopy(verifier)
        mutated["input"][0] = changed
        assert diagnostics._request_summary(json.dumps(mutated).encode())["input_prefix_sha256"][1] != summary["input_prefix_sha256"][-1]
    for field, value in (
        ("instructions", "different"), ("tools", list(reversed(main["tools"]))),
        ("tools", [{"name": "read", "parameters": {"type": "object"}}]),
        ("reasoning", {"effort": "low"}), ("prompt_cache_key", "other-key"),
    ):
        mutated = copy.deepcopy(main)
        mutated[field] = value
        assert diagnostics._request_summary(json.dumps(mutated).encode())["params_sha256"] != summary["params_sha256"]
    reordered_keys = {key: main[key] for key in reversed(main)}
    assert diagnostics._request_summary(json.dumps(reordered_keys).encode())["params_sha256"] == summary["params_sha256"]


@pytest.mark.asyncio
@pytest.mark.parametrize("http_module", [httpx, httpx2], ids=["httpx", "httpx2"])
async def test_cached_transport_concurrent_and_sequential_calls_are_isolated(captured, monkeypatch, http_module):
    async def respond(request):
        body = json.loads(request.content)
        marker = body["input"][0]["content"]
        await asyncio.sleep(0)
        return _http_response(request, f"resp_{marker}", http_module=http_module)

    transport = DefaultResponsesTransport()
    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=http_module.AsyncClient(transport=http_module.MockTransport(respond)),
    ) as client:
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model="gpt-6-luna", transport=transport)
        await asyncio.gather(*(
            _call(model, streaming=streaming, items=[{"role": "user", "content": str(index)}])
            for index, streaming in enumerate((False, True, False, True))
        ))
        await _call(model, streaming=False, items=[{"role": "user", "content": "4"}])
        assert len(client._client.event_hooks["request"]) == 1
        assert len(client._client.event_hooks["response"]) == 1
        monkeypatch.setenv("SIADA_RESPONSES_CACHE_DIAGNOSTICS", "0")
        count = len(captured)
        await _call(model, streaming=True, items=[{"role": "user", "content": "off"}])
        assert len(captured) == count
    request_records = [payload for stage, payload in captured if stage == "request"]
    assert len({record["diagnostic_id"] for record in request_records}) == 5
    for record in request_records:
        matching = [payload for stage, payload in captured if stage == "response" and payload["diagnostic_id"] == record["diagnostic_id"]]
        assert len(matching) == 1
        response_id = matching[0]["response_id"]
        assert matching[0]["upstream_request_id"] == response_id
        marker = response_id.removeprefix("resp_")
        assert record["input_sha256"] == _digest([{"role": "user", "content": marker}])
    assert diagnostics._active.get() is None


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("cancel", [False, True])
@pytest.mark.parametrize("http_module", [httpx, httpx2], ids=["httpx", "httpx2"])
async def test_failure_and_cancellation_reset_scope(captured, monkeypatch, streaming, cancel, http_module):
    started = asyncio.Event()

    async def respond(request):
        started.set()
        if cancel:
            await asyncio.Event().wait()
        raise http_module.ConnectError("synthetic failure", request=request)

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=http_module.AsyncClient(transport=http_module.MockTransport(respond)),
    ) as client:
        transport = DefaultResponsesTransport()
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model="gpt-6-luna", transport=transport)

        async def run():
            try:
                await _call(model, streaming=streaming, items="synthetic")
            finally:
                assert diagnostics._active.get() is None

        task = asyncio.create_task(run())
        await started.wait()
        if cancel:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else APIConnectionError):
            await task
    assert len([record for stage, record in captured if stage == "request"]) == 1
    assert not [record for stage, record in captured if stage == "response"]


@pytest.mark.asyncio
async def test_diagnostic_failure_does_not_block_http(captured, monkeypatch):
    def fail(content):
        raise ValueError("must not log private body")

    monkeypatch.setattr(diagnostics, "_request_summary", fail)
    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(_http_response)),
    ) as client:
        transport = DefaultResponsesTransport()
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        result = await _call(ResponsesModel(model="gpt-6-luna", transport=transport), streaming=False, items="synthetic")
        assert result.response_id == "resp_synthetic"
    unavailable = next(payload for stage, payload in captured if stage == "unavailable")
    assert unavailable["error_type"] == "ValueError"
    assert "must not log private body" not in json.dumps(captured)


def test_missing_usage_is_not_logged_as_zero_and_logs_are_file_only(monkeypatch):
    info = Mock()
    monkeypatch.setattr(diagnostics.logger, "info", info)
    diagnostics.log_response_diagnostics(
        diagnostics._RequestDiagnostics("synthetic", "SyntheticTransport"),
        SimpleNamespace(id="resp_missing", status="incomplete", usage=None),
    )
    payload = json.loads(info.call_args.args[2])
    assert payload["cached_tokens"] is None
    assert payload["reported_input_tokens"] is None
    assert payload["total_tokens"] is None
    assert info.call_args.kwargs["extra"]["log_category"] == LogCategory.FILE_ONLY
    record = SimpleNamespace(log_category=LogCategory.FILE_ONLY)
    assert CategoryFilter.for_general_logs().filter(record)
    assert not CategoryFilter.for_console().filter(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("http_module", [httpx, httpx2], ids=["httpx", "httpx2"])
async def test_cancellation_during_sse_closes_stream_and_resets_scope(captured, monkeypatch, http_module):
    started = asyncio.Event()

    class WaitingStream(http_module.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            event = {"type": "response.created", "sequence_number": 0, "response": _response()}
            yield f"data: {json.dumps(event)}\n\n".encode()
            started.set()
            await asyncio.Event().wait()

        async def aclose(self):
            self.closed = True

    body_stream = WaitingStream()
    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=http_module.AsyncClient(transport=http_module.MockTransport(
            lambda request: http_module.Response(200, headers={"content-type": "text/event-stream"}, stream=body_stream),
        )),
    ) as client:
        transport = DefaultResponsesTransport()
        monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel(model="gpt-6-luna", transport=transport)

        async def run():
            try:
                await _call(model, streaming=True, items="synthetic")
            finally:
                assert diagnostics._active.get() is None

        task = asyncio.create_task(run())
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert body_stream.closed
    assert len([payload for stage, payload in captured if stage == "request"]) == 1
    assert not [payload for stage, payload in captured if stage == "response"]