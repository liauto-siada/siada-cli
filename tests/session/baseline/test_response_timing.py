"""Request-local model timing under cached, concurrent and unsuccessful calls."""

import asyncio
from contextvars import ContextVar
from types import SimpleNamespace

import pytest
from openai.types.responses import (
    Response,
    ResponseCodeInterpreterCallCodeDeltaEvent,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseCustomToolCall,
    ResponseCustomToolCallInputDeltaEvent,
    ResponseFailedEvent,
    ResponseFunctionCallArgumentsDeltaEvent,
    ResponseFunctionToolCall,
    ResponseIncompleteEvent,
    ResponseMcpCallArgumentsDeltaEvent,
    ResponseOutputItemAddedEvent,
    ResponseOutputMessage,
    ResponseReasoningItem,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseReasoningTextDeltaEvent,
    ResponseReasoningTextDoneEvent,
    ResponseRefusalDeltaEvent,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response import IncompleteDetails
from openai.types.responses.response_error import ResponseError
from openai.types.responses.response_output_item import McpCall, ResponseOutputItem
from openai.types.responses.response_usage import InputTokensDetails, OutputTokensDetails, ResponseUsage

from siada.provider.responses.responses_model import ResponsesModel
from siada.services.model_wrapper import ModelProviderWrapper, ModelWrapper
from siada.services.response_throughput import ResponseTimingSample
from tests.session.baseline.test_model_request_boundary import request_args


def terminal(identity="response", *, usage=True, status="completed") -> ResponseCompletedEvent:
    return ResponseCompletedEvent(
        type="response.completed", sequence_number=0,
        response=Response(
            id=identity, created_at=0, model="synthetic-model", object="response",
            output=[], parallel_tool_calls=False, tool_choice="auto", tools=[],
            usage=ResponseUsage(
                input_tokens=0, output_tokens=100, total_tokens=100,
                input_tokens_details=InputTokensDetails(cached_tokens=0, cache_write_tokens=0),
                output_tokens_details=OutputTokensDetails(reasoning_tokens=0),
            ) if usage else None,
            status=status, incomplete_details=None, error=None,
        ),
    )


def text_delta(delta: str = "text") -> ResponseTextDeltaEvent:
    return ResponseTextDeltaEvent(
        type="response.output_text.delta", sequence_number=0, item_id="message",
        output_index=0, content_index=0, delta=delta, logprobs=[],
    )


def output_item_added(item: ResponseOutputItem) -> ResponseOutputItemAddedEvent:
    return ResponseOutputItemAddedEvent(
        type="response.output_item.added", sequence_number=0, output_index=0, item=item,
    )


def created() -> ResponseCreatedEvent:
    return ResponseCreatedEvent(type="response.created", sequence_number=0, response=terminal().response)


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    text_delta(),
    ResponseRefusalDeltaEvent(
        type="response.refusal.delta", sequence_number=0, item_id="message",
        output_index=0, content_index=0, delta="refusal",
    ),
    ResponseReasoningSummaryTextDeltaEvent(
        type="response.reasoning_summary_text.delta", sequence_number=0, item_id="reasoning",
        output_index=0, summary_index=0, delta="reasoning",
    ),
    ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta", sequence_number=0, item_id="reasoning",
        output_index=0, content_index=0, delta="reasoning",
    ),
    ResponseFunctionCallArgumentsDeltaEvent(
        type="response.function_call_arguments.delta", sequence_number=0, item_id="tool",
        output_index=0, delta="{}",
    ),
    ResponseMcpCallArgumentsDeltaEvent(
        type="response.mcp_call_arguments.delta", sequence_number=0, item_id="tool",
        output_index=0, delta="{}",
    ),
    ResponseCustomToolCallInputDeltaEvent(
        type="response.custom_tool_call_input.delta", sequence_number=0, item_id="tool",
        output_index=0, delta="patch",
    ),
    ResponseCodeInterpreterCallCodeDeltaEvent(
        type="response.code_interpreter_call_code.delta", sequence_number=0, item_id="tool",
        output_index=0, delta="print(1)",
    ),
    output_item_added(ResponseFunctionToolCall(type="function_call", call_id="call", arguments="", name="read_file")),
    output_item_added(ResponseCustomToolCall(type="custom_tool_call", call_id="call", input="", name="apply_patch")),
    output_item_added(McpCall(type="mcp_call", id="call", arguments="", server_label="synthetic", name="search")),
])
async def test_first_observable_output_ignores_lifecycle_and_empty_deltas(baseline, monkeypatch, first):
    events = [created(), text_delta(""), first, terminal()]

    async def stream(**kwargs):
        for event in events:
            yield event

    times = iter([0.0, 1.0, 2.0, 10.0, 12.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    assert [event async for event in model.stream_response(**request_args([]))] == events
    assert samples == [("response", 100, 12.0, 10.0, 10.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("ignored", [
    created(),
    text_delta(""),
    # Bypass SDK validation only for intentionally malformed stream payloads.
    text_delta().model_copy(update={"delta": None}),
    text_delta().model_copy(update={"delta": 123}),
    ResponseFunctionCallArgumentsDeltaEvent(
        type="response.function_call_arguments.delta", sequence_number=0, item_id="tool",
        output_index=0, delta="",
    ),
    ResponseReasoningTextDeltaEvent(
        type="response.reasoning_text.delta", sequence_number=0, item_id="reasoning",
        output_index=0, content_index=0, delta="",
    ),
    ResponseReasoningTextDoneEvent(
        type="response.reasoning_text.done", sequence_number=0, item_id="reasoning",
        output_index=0, content_index=0, text="reasoning",
    ),
    SimpleNamespace(type="response.unknown.delta", delta="metadata"),
    # Protocol-shaped objects are not SDK events, even with a known type name.
    SimpleNamespace(type="response.output_text.delta", delta="text"),
    SimpleNamespace(type="response.reasoning_future.delta", delta="reasoning"),
    SimpleNamespace(
        type="response.output_item.added",
        item=ResponseFunctionToolCall(type="function_call", call_id="call", arguments="", name="read_file"),
    ),
    SimpleNamespace(type="response.completed", response=terminal().response),
    ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added", item=SimpleNamespace(type="function_call", name="read_file"),
    ),
    ResponseOutputItemAddedEvent.model_construct(type="response.output_item.added"),
    output_item_added(ResponseOutputMessage(type="message", id="message", content=[], role="assistant", status="in_progress")),
    output_item_added(ResponseFunctionToolCall(type="function_call", call_id="call", arguments="", name="")),
    ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added",
        item=ResponseCustomToolCall.model_construct(type="custom_tool_call", name=None),
    ),
    ResponseOutputItemAddedEvent.model_construct(
        type="response.output_item.added", item=McpCall.model_construct(type="mcp_call"),
    ),
])
async def test_non_output_events_do_not_start_or_reset_ttft(baseline, monkeypatch, ignored):
    first = text_delta("first")
    later = text_delta("later")
    events = [ignored, first, later, terminal()]

    async def stream(**kwargs):
        for event in events:
            yield event

    times = iter([0.0, 1.0, 3.0, 4.0, 7.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    received = [event async for event in model.stream_response(**request_args([]))]
    assert all(actual is expected for actual, expected in zip(received, events, strict=True))
    assert samples == [("response", 100, 7.0, 3.0, 3.0)]


@pytest.mark.asyncio
async def test_reasoning_item_starts_decode_before_ttft(baseline, monkeypatch):
    reasoning = ResponseReasoningItem(type="reasoning", id="reasoning", summary=[])
    now = 0.0

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield output_item_added(reasoning)
        now = 9.0
        yield text_delta("answer")
        now = 10.0
        yield terminal()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    async for _ in model.stream_response(**request_args([])):
        pass
    # The reasoning item is buffered by retry_model_stream until the text arrives,
    # so generation must still start at its arrival (1.0), not buffer release (9.0).
    assert samples == [("response", 100, 10.0, 9.0, 1.0)]
    sample = ResponseTimingSample.from_observation(*samples[0][1:])
    assert sample.decode_seconds == pytest.approx(9.0)


@pytest.mark.asyncio
@pytest.mark.parametrize("fields,expected", [
    ({"status": None}, ("response", 100, 3.0, 1.0, 1.0)),
    ({"status": "incomplete"}, ("response", 100, None, None, None)),
    ({"status": "failed"}, ("response", 100, None, None, None)),
    ({"error": ResponseError(code="server_error", message="synthetic error")}, ("response", 100, None, None, None)),
    ({"incomplete_details": IncompleteDetails(reason="max_output_tokens")}, ("response", 100, None, None, None)),
    ({"usage": None}, ("response", None, 3.0, 1.0, 1.0)),
])
async def test_completion_preserves_usage_and_invalid_duration_contract(baseline, monkeypatch, fields, expected):
    end = terminal()
    end.response = end.response.model_copy(update=fields)

    async def stream(**kwargs):
        yield text_delta()
        yield end

    times = iter([0.0, 1.0, 3.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    async for _ in model.stream_response(**request_args([])):
        pass
    assert samples == [expected]


@pytest.mark.asyncio
async def test_elapsed_request_includes_time_before_buffer_release(baseline, monkeypatch):
    from unittest.mock import AsyncMock

    now = 0.0
    end = terminal()

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield text_delta("first")
        now = 9.0
        yield end

    async def validate(_output):
        nonlocal now
        now = 11.0
        return False

    validation = AsyncMock(side_effect=validate)
    monkeypatch.setattr("siada.services.garbled_output.is_garbled_output", validation)
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    model = ModelWrapper(
        SimpleNamespace(model="lpai-glm-5.3", stream_response=stream),
        response_timing=lambda *args: samples.append(args),
    )

    events = [event async for event in model.stream_response(**request_args([]))]

    validation.assert_awaited_once()
    assert events == [text_delta("first"), end]
    assert samples == [("response", 100, 11.0, 11.0, 11.0)]


@pytest.mark.asyncio
async def test_disabled_timing_does_not_read_clock(baseline, monkeypatch):
    events = [text_delta(), terminal()]

    def unexpected_clock_read():
        pytest.fail("Timing-disabled requests must not read the clock")

    async def stream(**kwargs):
        for event in events:
            yield event

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", unexpected_clock_read)
    model = ModelWrapper(SimpleNamespace(stream_response=stream))
    assert [event async for event in model.stream_response(**request_args([]))] == events


@pytest.mark.asyncio
@pytest.mark.parametrize("callback_fails", [False, True])
async def test_completion_callback_precedes_forwarding_and_failure_closes_stream(baseline, monkeypatch, callback_fails):
    order = []
    first = text_delta()
    end = terminal()

    async def stream(**kwargs):
        try:
            yield first
            yield end
        finally:
            order.append("closed")

    def report(*args):
        order.append("timing")
        if callback_fails:
            raise RuntimeError("synthetic timing callback failure")

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: 1.0)
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=report)
    iterator = model.stream_response(**request_args([]))
    assert await anext(iterator) is first
    assert order == []
    if callback_fails:
        with pytest.raises(RuntimeError, match="timing callback failure"):
            await anext(iterator)
        assert order == ["timing", "closed"]
    else:
        assert await anext(iterator) is end
        assert order == ["timing"]
        await iterator.aclose()
        assert order == ["timing", "closed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrapper", ["single", "nested", "custom"])
async def test_cancelled_stream_closes_without_reporting_unfinished_response(baseline, monkeypatch, wrapper):
    waiting = asyncio.Event()
    closed = []
    samples = []

    async def stream(**kwargs):
        try:
            yield text_delta()
            waiting.set()
            await asyncio.Event().wait()
            yield terminal()
        finally:
            closed.append(True)

    class CustomWrapper(ModelWrapper):
        def stream_response(self, **kwargs):
            return stream(**kwargs)

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: 1.0)
    provider = SimpleNamespace(stream_response=stream)
    if wrapper == "nested":
        provider = ModelWrapper(provider)
    elif wrapper == "custom":
        provider = CustomWrapper(provider)
    model = ModelWrapper(provider, response_timing=lambda *args: samples.append(args))

    async def consume():
        async for _ in model.stream_response(**request_args([])):
            pass

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1.0)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert closed == [True]
    assert samples == []


@pytest.mark.asyncio
@pytest.mark.parametrize("end", [
    terminal(usage=False),
    terminal(status="incomplete"),
    ResponseFailedEvent(type="response.failed", sequence_number=0, response=terminal(status="failed").response),
    ResponseIncompleteEvent(type="response.incomplete", sequence_number=0, response=terminal(status="incomplete").response),
])
async def test_missing_usage_or_incomplete_responses_have_no_valid_sample(baseline, monkeypatch, end):
    async def stream(**kwargs):
        yield text_delta()
        yield end

    times = iter([0.0, 1.0, 2.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    async for _ in model.stream_response(**request_args([])):
        pass
    assert not samples or samples[0][1] is None or samples[0][2] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse_wrapper", [False, True])
async def test_cached_resolution_keeps_sequential_and_concurrent_timings_local(baseline, monkeypatch, reuse_wrapper):
    clock = ContextVar("synthetic_output_clock", default=0)
    closed = []

    async def stream(**kwargs):
        identity = kwargs["input"][0]["content"]
        try:
            first, last = (10.0, 12.0) if identity == "a" else (30.0, 35.0)
            clock.set(first)
            yield text_delta(identity)
            await asyncio.sleep(0)
            clock.set(last)
            yield terminal(identity)
        finally:
            closed.append(identity)

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", clock.get)
    samples = []
    cached_model = SimpleNamespace(stream_response=stream)
    provider = ModelProviderWrapper(SimpleNamespace(get_model=lambda _: cached_model),
                                    response_timing=lambda *args: samples.append(args))
    shared_wrapper = provider.get_model("cached") if reuse_wrapper else None

    async def consume(identity):
        clock.set(3.0 if identity == "a" else 20.0)
        wrapper = shared_wrapper if shared_wrapper is not None else provider.get_model("cached")
        assert wrapper.wrapped_model is cached_model
        async for _ in wrapper.stream_response(**request_args([{"role": "user", "content": identity}])):
            pass

    await consume("a")
    await consume("b")
    await asyncio.gather(consume("a"), consume("b"))
    assert samples == [("a", 100, 9.0, 7.0, 7.0), ("b", 100, 15.0, 10.0, 10.0),
                       ("a", 100, 9.0, 7.0, 7.0), ("b", 100, 15.0, 10.0, 10.0)]
    assert sorted(closed) == ["a", "a", "b", "b"]


@pytest.mark.asyncio
async def test_failure_early_close_and_next_request_do_not_reuse_first_output(baseline, monkeypatch):
    clock = ContextVar("failure_clock", default=0)
    closed = []

    async def stream(**kwargs):
        identity = kwargs["input"][0]["content"]
        try:
            clock.set(10.0)
            if identity != "no-output":
                yield text_delta()
            if identity == "failure":
                raise RuntimeError("synthetic model failure")
            clock.set(15.0)
            yield terminal(identity)
        finally:
            closed.append(identity)

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", clock.get)
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    with pytest.raises(RuntimeError, match="model failure"):
        async for _ in model.stream_response(**request_args([{"role": "user", "content": "failure"}])):
            pass
    iterator = model.stream_response(**request_args([{"role": "user", "content": "closed"}]))
    await anext(iterator)
    await iterator.aclose()
    async for _ in model.stream_response(**request_args([{"role": "user", "content": "no-output"}])):
        pass
    assert samples == [("no-output", 100, 5.0, None, 5.0)]
    assert closed == ["failure", "closed", "no-output"]


@pytest.mark.asyncio
async def test_nested_wrapper_timing_observes_inner_transport_events(baseline, monkeypatch):
    reasoning = ResponseReasoningItem(type="reasoning", id="reasoning", summary=[])
    now = 0.0

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield output_item_added(reasoning)
        now = 9.0
        yield text_delta("answer")
        now = 10.0
        yield terminal()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=stream))
    outer = ModelWrapper(inner, response_timing=lambda *args: samples.append(args))
    async for _ in outer.stream_response(**request_args([])):
        pass
    # The inner wrapper owns retry buffering; timing must still see the reasoning
    # item at 1.0 instead of its buffer release at 9.0.
    assert samples == [("response", 100, 10.0, 9.0, 1.0)]
    sample = ResponseTimingSample.from_observation(*samples[0][1:])
    assert sample.decode_seconds == pytest.approx(9.0)


@pytest.mark.asyncio
async def test_nested_provider_wrappers_use_inner_transport_timing(baseline, monkeypatch):
    reasoning = ResponseReasoningItem(type="reasoning", id="reasoning", summary=[])
    now = 0.0

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield output_item_added(reasoning)
        now = 9.0
        yield text_delta("answer")
        now = 10.0
        yield terminal()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    base = SimpleNamespace(
        get_model=lambda _: SimpleNamespace(model="synthetic", stream_response=stream),
    )
    inner_provider = ModelProviderWrapper(base, input_processor=lambda items: items)
    samples = []
    outer_provider = ModelProviderWrapper(
        inner_provider, response_timing=lambda *args: samples.append(args),
    )
    model = outer_provider.get_model("synthetic")
    # Mirrors SiadaRunner's provider wrapper plus EffectiveContextSession's outer
    # wrapper: the timing callback must reach the inner transport owner.
    assert isinstance(model, ModelWrapper)
    assert isinstance(model.wrapped_model, ModelWrapper)
    async for _ in model.stream_response(**request_args([])):
        pass
    assert samples == [("response", 100, 10.0, 9.0, 1.0)]


@pytest.mark.asyncio
async def test_nested_wrapper_keeps_public_stream_response_override(baseline, monkeypatch):
    calls = []
    now = 0.0

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield text_delta("answer")
        now = 3.0
        yield terminal()

    class DispatchingWrapper(ModelWrapper):
        async def stream_response(self, *args, **kwargs):
            calls.append("dispatch")
            async for event in super().stream_response(*args, **kwargs):
                yield event

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    inner = DispatchingWrapper(SimpleNamespace(model="synthetic", stream_response=stream))
    outer = ModelWrapper(inner, response_timing=lambda *args: samples.append(args))
    async for _ in outer.stream_response(**request_args([])):
        pass
    assert calls == ["dispatch"]
    assert samples == [("response", 100, 3.0, 1.0, 1.0)]

    # Timing disabled must still dispatch through the public override.
    calls.clear()
    async for _ in ModelWrapper(inner).stream_response(**request_args([])):
        pass
    assert calls == ["dispatch"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repeated", [False, True], ids=["distinct-callbacks", "repeated-callback"])
async def test_nested_wrappers_notify_every_timing_callback(baseline, monkeypatch, repeated):
    now = 0.0
    samples = []

    async def stream(**kwargs):
        nonlocal now
        now = 1.0
        yield text_delta("answer")
        now = 3.0
        yield terminal()

    def observe(layer):
        return lambda *args: samples.append((layer, args))

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    inner_callback = observe("inner")
    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=stream), response_timing=inner_callback)
    middle = ModelWrapper(inner, response_timing=observe("middle"))
    outer = ModelWrapper(middle, response_timing=inner_callback if repeated else observe("outer"))
    async for _ in outer.stream_response(**request_args([])):
        pass
    expected = ("response", 100, 3.0, 1.0, 1.0)
    assert samples == [("inner", expected), ("middle", expected), ("inner" if repeated else "outer", expected)]


@pytest.mark.asyncio
async def test_timing_override_does_not_leak_into_side_model_calls(baseline, monkeypatch):
    now = 0.0

    async def side_stream(**kwargs):
        nonlocal now
        now = 0.5
        yield text_delta("side")
        now = 1.0
        yield terminal()

    side = ModelWrapper(SimpleNamespace(model="side", stream_response=side_stream))

    async def main_stream(**kwargs):
        nonlocal now
        async for _ in side.stream_response(**request_args([])):
            pass
        now = 2.0
        yield text_delta("main")
        now = 3.0
        yield terminal()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=main_stream))
    outer = ModelWrapper(inner, response_timing=lambda *args: samples.append(args))
    async for _ in outer.stream_response(**request_args([])):
        pass
    # Only the main stream may observe; a side model call must not inherit the
    # outer wrapper's timing override.
    assert samples == [("response", 100, 3.0, 2.0, 2.0)]


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True], ids=["close-in-start-order", "finish-in-start-order"])
async def test_interleaved_nested_streams_isolate_shared_wrapper_callbacks(baseline, complete):
    async def stream(**kwargs):
        identity = kwargs["input"][0]["content"]
        yield text_delta(identity)
        yield terminal(identity)

    def args(identity):
        return request_args([{"role": "user", "content": identity}])

    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=stream))
    first_samples, second_samples = [], []
    first = ModelWrapper(inner, response_timing=lambda identity, *_: first_samples.append(identity))
    second = ModelWrapper(inner, response_timing=lambda identity, *_: second_samples.append(identity))
    first_stream = first.stream_response(**args("first"))
    second_stream = second.stream_response(**args("second"))

    assert (await anext(first_stream)).delta == "first"
    assert (await anext(second_stream)).delta == "second"
    assert [event async for event in inner.stream_response(**args("during"))][-1] == terminal("during")
    for iterator in (first_stream, second_stream):
        if complete:
            assert len([event async for event in iterator]) == 1
        else:
            await iterator.aclose()
    assert [event async for event in inner.stream_response(**args("after"))][-1] == terminal("after")
    assert first_samples == (["first"] if complete else [])
    assert second_samples == (["second"] if complete else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [False, True], ids=["close", "finish"])
async def test_nested_stream_can_resume_in_a_different_task(baseline, complete):
    closed = []

    async def stream(**kwargs):
        try:
            yield text_delta("answer")
            yield terminal()
        finally:
            closed.append(True)

    samples = []
    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=stream))
    outer = ModelWrapper(inner, response_timing=lambda identity, *_: samples.append(identity))
    iterator = outer.stream_response(**request_args([]))
    assert await asyncio.create_task(anext(iterator)) == text_delta("answer")

    if complete:
        assert [event async for event in iterator] == [terminal()]
    else:
        await iterator.aclose()
    assert closed == [True]
    assert samples == (["response"] if complete else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("override", ["async", "sync", "unconsumed-super"])
async def test_nested_stream_reports_fallback_timing_without_delegated_events(baseline, monkeypatch, override):
    now = 1.0
    reasoning = output_item_added(ResponseReasoningItem(type="reasoning", id="reasoning", summary=[]))

    async def stream():
        nonlocal now
        assert now == 2.0
        now = 4.0
        yield reasoning
        now = 7.0
        yield text_delta("custom")
        now = 10.0
        yield terminal()

    class AsyncWrapper(ModelWrapper):
        async def stream_response(self, *args, **kwargs):
            nonlocal now
            now = 2.0
            async for event in stream():
                yield event

    class SyncWrapper(ModelWrapper):
        def stream_response(self, *args, **kwargs):
            nonlocal now
            if override == "unconsumed-super":
                super().stream_response(*args, **kwargs)
            now = 2.0
            return stream()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: now)
    samples = []
    inner = (AsyncWrapper if override == "async" else SyncWrapper)(SimpleNamespace(model="synthetic"))
    outer = ModelWrapper(inner, response_timing=lambda *args: samples.append(args))
    assert [event async for event in outer.stream_response(**request_args([]))] == [
        reasoning, text_delta("custom"), terminal(),
    ]
    assert samples == [("response", 100, 9.0, 6.0, 3.0)]


@pytest.mark.asyncio
async def test_nested_timing_binding_expires_in_copied_task_context(baseline):
    async def provider_stream(**kwargs):
        yield text_delta("independent")
        yield terminal("independent")

    resume = asyncio.Event()

    class DispatchingWrapper(ModelWrapper):
        async def stream_response(self, *args, **kwargs):
            base_stream_response = super().stream_response

            async def independent_request():
                await resume.wait()
                return [event async for event in base_stream_response(*args, **kwargs)]

            task = asyncio.create_task(independent_request())
            try:
                yield text_delta("custom")
                await task
                yield terminal("custom")
            finally:
                if not task.done():
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

    samples = []
    inner = DispatchingWrapper(SimpleNamespace(model="synthetic", stream_response=provider_stream))
    outer = ModelWrapper(inner, response_timing=lambda identity, *_: samples.append(identity))
    iterator = outer.stream_response(**request_args([]))
    assert await anext(iterator) == text_delta("custom")
    resume.set()
    assert [event async for event in iterator] == [terminal("custom")]
    assert samples == ["custom"]


@pytest.mark.asyncio
async def test_nested_wrapper_retry_resets_all_origins(monkeypatch):
    from unittest.mock import AsyncMock

    from siada.provider import retry

    monkeypatch.setattr(retry, "_backoff", AsyncMock())
    attempts = []

    async def stream(**kwargs):
        attempt = len(attempts)
        attempts.append(attempt)
        if attempt == 0:
            yield ResponseReasoningTextDeltaEvent(
                type="response.reasoning_text.delta", sequence_number=0,
                item_id="thinking", output_index=0, content_index=0, delta="think",
            )
            return
        yield text_delta("answer")
        yield terminal()

    times = iter([0.0, 1.0, 6.0, 9.0, 10.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    inner = ModelWrapper(SimpleNamespace(model="synthetic", stream_response=stream))
    outer = ModelWrapper(inner, response_timing=lambda *args: samples.append(args))
    async for _ in outer.stream_response(**request_args([])):
        pass
    assert attempts == [0, 1]
    # The inner retry owns the attempt boundary; the outer timing must receive
    # the reset even though it is not the layer that runs retry_model_stream.
    assert samples == [("response", 100, 4.0, 3.0, 3.0)]


@pytest.mark.asyncio
async def test_retry_resets_all_origins_to_the_successful_attempt(monkeypatch):
    from unittest.mock import AsyncMock

    from siada.provider import retry

    monkeypatch.setattr(retry, "_backoff", AsyncMock())
    attempts = []

    async def stream(**kwargs):
        attempt = len(attempts)
        attempts.append(attempt)
        if attempt == 0:
            yield ResponseReasoningTextDeltaEvent(
                type="response.reasoning_text.delta", sequence_number=0,
                item_id="thinking", output_index=0, content_index=0, delta="think",
            )
            return
        yield text_delta("answer")
        yield terminal()

    times = iter([0.0, 1.0, 6.0, 9.0, 10.0])
    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", lambda: next(times))
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), response_timing=lambda *args: samples.append(args))
    async for _ in model.stream_response(**request_args([])):
        pass
    assert attempts == [0, 1]
    # Attempt 1 starts at 6.0, text arrives at 9.0 and completion at 10.0.
    # TTFT, generation and the request duration all use that attempt's origin.
    assert samples == [("response", 100, 4.0, 3.0, 3.0)]
    sample = ResponseTimingSample.from_observation(*samples[0][1:])
    assert sample.ttft_seconds == pytest.approx(3.0)
    assert sample.decode_seconds == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_request_timing_excludes_admission_verification_and_input_processing(baseline, monkeypatch):
    clock = ContextVar("admission_clock", default=0.0)

    def verify(_model):
        clock.set(10.0)

    async def admit(_input):
        clock.set(20.0)

    def process(input):
        clock.set(30.0)
        return input

    async def stream(**kwargs):
        clock.set(35.0)
        yield text_delta()
        clock.set(37.0)
        yield terminal()

    monkeypatch.setattr("siada.services.model_wrapper.perf_counter", clock.get)
    samples = []
    model = ModelWrapper(SimpleNamespace(stream_response=stream), verify_model=verify, before_request=admit,
                         input_processor=process, response_timing=lambda *args: samples.append(args))
    async for _ in model.stream_response(**request_args([])):
        pass
    assert samples == [("response", 100, 7.0, 5.0, 5.0)]


def test_responses_nonstream_preserves_reasoning_details_without_double_counting():
    raw = SimpleNamespace(usage=ResponseUsage(
        input_tokens=41, output_tokens=247, total_tokens=288,
        input_tokens_details=InputTokensDetails(cached_tokens=0, cache_write_tokens=0),
        output_tokens_details=OutputTokensDetails(reasoning_tokens=239),
    ))
    usage = ResponsesModel._extract_usage(None, raw)
    assert usage.output_tokens == 247
    assert usage.output_tokens_details.reasoning_tokens == 239
    assert usage.total_tokens == 288