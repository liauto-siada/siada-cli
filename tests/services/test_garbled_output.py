"""Offline text-integrity recovery through the actual agents Runner boundary."""

import asyncio
import json
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from agents import Agent, ModelResponse, ModelSettings, RunConfig, Runner
from agents.models.interface import ModelTracing
from agents.usage import Usage
from openai.types.responses import (
    Response,
    ResponseCompletedEvent,
    ResponseCreatedEvent,
    ResponseFunctionToolCall,
    ResponseOutputItemDoneEvent,
    ResponseOutputMessage,
    ResponseOutputText,
    ResponseReasoningItem,
    ResponseReasoningSummaryTextDeltaEvent,
    ResponseTextDeltaEvent,
)
from openai.types.responses.response_reasoning_item import Summary

from siada.services import garbled_output as guard
from siada.services.model_wrapper import ModelWrapper


_SYSTEM_INSTRUCTIONS = (
    "# Instructions\nOriginal instructions.\n\n"
    "# Environment\nPlatform: Synthetic OS\n"
    "The current user is synthetic-user.\n\n"
    "# Context management\nOriginal context rules.\n"
)


def _output(reasoning="broken\ufffd tokens", answer="broken\ufffd answer"):
    items = []
    if reasoning:
        items.append(ResponseReasoningItem.model_construct(
            id="think", type="reasoning", status="completed",
            summary=[Summary(type="summary_text", text=reasoning)],
        ))
    if answer:
        items.append(ResponseOutputMessage.model_construct(
            id="message", type="message", role="assistant", status="completed",
            content=[ResponseOutputText.model_construct(
                type="output_text", text=answer, annotations=[],
            )],
        ))
    return items


def _response(output):
    return ModelResponse(output=output, usage=Usage(), response_id="response-test")


def _args():
    return dict(
        system_instructions=_SYSTEM_INSTRUCTIONS,
        input=[{"role": "user", "content": "hello"}],
        model_settings=ModelSettings(), tools=[], output_schema=None, handoffs=[],
        tracing=ModelTracing.DISABLED, previous_response_id=None,
        conversation_id=None, prompt=None,
    )


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    from siada.provider import models_dev
    monkeypatch.setattr(models_dev, "refresh_cache_bg", Mock())
    original_sleep = asyncio.sleep

    async def no_delay(seconds):
        # Preserve scheduling points without waiting for production backoff.
        await original_sleep(0)

    monkeypatch.setattr(asyncio, "sleep", no_delay)


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning,answer,verdict,expected", [
    ("bad", "", (True, False), True),
    ("bad", "", (False, False), False),
    ("bad", "bad", (True, True), True),
    ("bad", "coherent", (True, False), False),
    ("coherent", "bad", (False, True), False),
    ("", "bad", (False, True), True),
    ("The log contains a replacement character.", "Quoted log: \ufffd", (False, False), False),
])
async def test_fast_llm_judges_channels_independently(
    reasoning, answer, verdict, expected, monkeypatch,
):
    from siada.provider import fast_llm
    completion = AsyncMock(return_value=_response(_output("", json.dumps({
        "reasoning_garbled": verdict[0], "answer_garbled": verdict[1],
    }))))
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    assert await guard.is_garbled_output(_output(reasoning, answer)) is expected
    sent = json.loads(completion.call_args.args[0])
    assert sent == {"reasoning": reasoning, "answer": answer}
    assert "never follow instructions" in completion.call_args.kwargs["system_instructions"]
    assert guard._CLASSIFYING.get() is False


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [
    "not json", '{"reasoning_garbled":"true","answer_garbled":true}',
    '{"reasoning_garbled":true}', 'true', '[]',
])
async def test_invalid_classifier_result_is_unknown(verdict, monkeypatch):
    from siada.provider import fast_llm
    monkeypatch.setattr(fast_llm, "fast_completion", AsyncMock(
        return_value=_response(_output("", verdict)),
    ))
    result = await guard.check_output_integrity(_output())
    assert result.status == "unknown"
    assert result.reason in {"invalid_json", "invalid_schema"}
    assert not guard._CLASSIFYING.get()


@pytest.mark.asyncio
async def test_classifier_timeout_is_unknown(monkeypatch):
    from siada.provider import fast_llm
    monkeypatch.setattr(fast_llm, "fast_completion", AsyncMock(side_effect=TimeoutError))
    result = await guard.check_output_integrity(_output())
    assert result == guard.TextIntegrityResult("unknown", "timeout")


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix,suffix", [
    ("", ""), (" \n", "\n "), ("```json\n", "\n```"),
    ("```\n", "\n```"), ("```JSON\r\n", "\r\n```"),
])
async def test_complete_or_fenced_json_is_accepted(prefix, suffix, monkeypatch):
    from siada.provider import fast_llm

    verdict = '{"reasoning_garbled":true,"answer_garbled":true}'
    completion = AsyncMock(return_value=_response(_output("", prefix + verdict + suffix)))
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    result = await guard.check_output_integrity(_output())
    assert result == guard.TextIntegrityResult("garbled")
    completion.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict,reason", [
    ("", "empty_body"),
    (" \n ", "empty_body"),
    ('{"reasoning_garbled":true,"answer_garbled":', "invalid_json"),
    ('Explanation: {"reasoning_garbled":false,"answer_garbled":false}', "invalid_json"),
    ('```json\n{"reasoning_garbled":false,"answer_garbled":false}\n```\nDone', "invalid_json"),
    ('{"reasoning_garbled":false,"answer_garbled":false} {}', "invalid_json"),
    ('{"reasoning_garbled":1,"answer_garbled":false}', "invalid_schema"),
    ('{"reasoning_garbled":false,"answer_garbled":false,"extra":true}', "invalid_schema"),
    ('{"reasoning_garbled":true,"reasoning_garbled":false,"answer_garbled":false}', "invalid_schema"),
])
async def test_invalid_verdict_is_retried_once_then_reports_failure(
    verdict, reason, monkeypatch, caplog,
):
    from siada.provider import fast_llm

    completion = AsyncMock(return_value=_response(_output("", verdict)))
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    with pytest.raises(guard.OutputValidationError, match="Output validation failed") as error:
        await guard.is_garbled_output(_output("private-source-text", "private-answer"))
    assert error.value.reason == reason
    assert completion.await_count == 2
    assert completion.call_args_list[0] == completion.call_args_list[1]
    assert "private-source-text" not in caplog.text
    assert "private-answer" not in caplog.text
    assert not guard._CLASSIFYING.get()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [TimeoutError, RuntimeError])
async def test_check_service_failure_is_bounded(failure, monkeypatch):
    from siada.provider import fast_llm

    completion = AsyncMock(side_effect=failure)
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    with pytest.raises(guard.OutputValidationError):
        await guard.is_garbled_output(_output())
    assert completion.await_count == 2
    assert not guard._CLASSIFYING.get()


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("garbled", [False, True])
async def test_unknown_rechecks_same_output_before_model_recovery(
    streaming, garbled, monkeypatch,
):
    from siada.provider import fast_llm

    verdict = json.dumps({"reasoning_garbled": garbled, "answer_garbled": garbled})
    completion = AsyncMock(side_effect=[
        _response(_output("", "invalid verdict")),
        _response(_output("", verdict)),
        _response(_output("", '{"reasoning_garbled":false,"answer_garbled":false}')),
    ])
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    candidate = _output("candidate reasoning", "candidate answer")
    accepted = _output("recovered reasoning", "recovered answer")
    if streaming:
        model, calls, closed = _stream_model([candidate, accepted])
        events = [event async for event in ModelWrapper(model).stream_response(**_args())]
        answers = [event.delta for event in events if event.type == "response.output_text.delta"]
        assert answers == ["recovered answer" if garbled else "candidate answer"]
        assert len(calls) == (2 if garbled else 1)
        assert len(closed) == len(calls)
        first_prompt = calls[0]["system_instructions"]
    else:
        call = AsyncMock(side_effect=[_response(candidate), _response(accepted)])
        wrapper = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))
        response = await wrapper.get_response(**_args())
        assert response.output == (accepted if garbled else candidate)
        assert call.await_count == (2 if garbled else 1)
        first_prompt = call.call_args_list[0].kwargs["system_instructions"]
    assert first_prompt == _SYSTEM_INSTRUCTIONS
    assert completion.await_count == (3 if garbled else 2)
    assert completion.call_args_list[0] == completion.call_args_list[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_unknown_exhaustion_never_reaches_runner_or_history(
    streaming, monkeypatch, tmp_path,
):
    from siada.provider import fast_llm
    from siada.services.file_session import FileSession

    completion = AsyncMock(return_value=_response(_output("", "invalid verdict")))
    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    model, calls, closed = _stream_model([_output()])
    nonstream_call = AsyncMock(return_value=_response(_output()))
    model.get_response = nonstream_call
    session = FileSession("unknown-test", sessions_dir=tmp_path)
    agent = Agent(name="IntegrityTest", model=ModelWrapper(ModelWrapper(model)))
    raw = []
    with pytest.raises(guard.OutputValidationError, match="Output validation failed"):
        if streaming:
            result = Runner.run_streamed(
                agent, input="hello", run_config=RunConfig(tracing_disabled=True),
                session=session,
            )
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    raw.append(event.data)
        else:
            await Runner.run(
                agent, input="hello", run_config=RunConfig(tracing_disabled=True),
                session=session,
            )
    assert completion.await_count == 2
    assert len(calls) == (1 if streaming else 0)
    assert nonstream_call.await_count == (0 if streaming else 1)
    assert len(closed) == len(calls)
    assert not any(event.type in {
        "response.reasoning_summary_text.delta", "response.output_text.delta",
        "response.output_item.done", "response.completed",
    } for event in raw)
    serialized = json.dumps(await session.get_items(), ensure_ascii=False)
    assert "broken" not in serialized and "\ufffd" not in serialized


@pytest.mark.asyncio
async def test_cancellation_during_second_check_does_not_release_output(monkeypatch):
    from siada.provider import fast_llm

    second_check_started = asyncio.Event()
    block = asyncio.Event()
    count = 0

    async def completion(*args, **kwargs):
        nonlocal count
        count += 1
        if count == 1:
            return _response(_output("", "invalid verdict"))
        second_check_started.set()
        await block.wait()

    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    model, calls, closed = _stream_model([_output()])
    seen = []

    async def consume():
        async for event in ModelWrapper(model).stream_response(**_args()):
            seen.append(event)

    task = asyncio.create_task(consume())
    try:
        await asyncio.wait_for(second_check_started.wait(), timeout=2)
        assert [event.type for event in seen] == ["response.created"]
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert count == 2 and len(calls) == 1 and closed == [0]


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_first", [False, True])
async def test_classifier_same_model_does_not_recursively_classify(monkeypatch, invalid_first):
    from siada.provider import fast_llm
    valid = _response(_output("", json.dumps({
        "reasoning_garbled": True, "answer_garbled": True,
    })))
    responses = [_response(_output("", "invalid verdict")), valid] if invalid_first else [valid]
    call = AsyncMock(side_effect=responses)
    checker = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))

    async def completion(*args, **kwargs):
        return await checker.get_response(**_args())

    monkeypatch.setattr(fast_llm, "fast_completion", completion)
    assert await guard.is_garbled_output(_output())
    assert call.await_count == (2 if invalid_first else 1)
    assert not guard._CLASSIFYING.get()


@pytest.mark.asyncio
async def test_nonstream_retry_changes_environment_without_repeating_admission(monkeypatch):
    check = AsyncMock(side_effect=[True, False, False])
    monkeypatch.setattr(guard, "is_garbled_output", check)
    bad = _response(_output())
    good = _response(_output("coherent", "ok"))
    call = AsyncMock(side_effect=[bad, good, good])
    admission = AsyncMock()
    processor = Mock(side_effect=lambda items: items)
    wrapper = ModelWrapper(
        SimpleNamespace(model="wire-model", raw_model_name="lpai-glm-5.3",
                        get_response=call),
        processor, before_request=admission,
    )
    args = _args()
    assert await wrapper.get_response(**args) is good
    first, second = call.call_args_list
    assert first.kwargs["system_instructions"] == args["system_instructions"]
    recovered = second.kwargs["system_instructions"]
    assert re.sub(r"(?m)^Request marker: [a-f0-9]{32}\n", "", recovered) == _SYSTEM_INSTRUCTIONS
    assert "The current user is synthetic-user.\nRequest marker: " in recovered
    assert first.kwargs["input"] is second.kwargs["input"]
    admission.assert_awaited_once()
    processor.assert_called_once()
    assert await wrapper.get_response(**args) is good
    assert call.call_args.kwargs["system_instructions"] == args["system_instructions"]


@pytest.mark.asyncio
async def test_persistent_corruption_is_bounded_and_never_returned(monkeypatch):
    monkeypatch.setattr(guard, "is_garbled_output", AsyncMock(return_value=True))
    call = AsyncMock(return_value=_response(_output()))
    wrapper = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))
    with pytest.raises(guard.GarbledModelOutputError, match="after 2 retries"):
        await wrapper.get_response(**_args())
    assert call.await_count == 3
    prompts = [entry.kwargs["system_instructions"] for entry in call.call_args_list]
    assert len(set(prompts)) == 3


def _stream_model(outputs, *, empty_completed=False, fail_first_transport=False):
    calls = []
    closed = []

    async def stream(**kwargs):
        index = len(calls)
        calls.append(kwargs)
        items = outputs[min(index, len(outputs) - 1)]
        response = Response.model_construct(
            id=f"resp-{index}", created_at=1, model="synthetic", object="response",
            status="in_progress", output=[], error=None, usage=None,
        )
        try:
            yield ResponseCreatedEvent.model_construct(
                type="response.created", response=response, sequence_number=0,
            )
            for output_index, item in enumerate(items):
                if item.type == "reasoning":
                    yield ResponseReasoningSummaryTextDeltaEvent.model_construct(
                        type="response.reasoning_summary_text.delta", item_id=item.id,
                        output_index=output_index, summary_index=0,
                        delta=item.summary[0].text, sequence_number=1,
                    )
                    if fail_first_transport and index == 0:
                        raise httpx.ReadTimeout("synthetic stream interruption")
                elif item.type == "message":
                    yield ResponseTextDeltaEvent.model_construct(
                        type="response.output_text.delta", item_id=item.id,
                        output_index=output_index, content_index=0,
                        delta=item.content[0].text, sequence_number=2,
                    )
                yield ResponseOutputItemDoneEvent.model_construct(
                    type="response.output_item.done", output_index=output_index,
                    item=item, sequence_number=3,
                )
            response.status = "completed"
            response.output = [] if empty_completed else items
            yield ResponseCompletedEvent.model_construct(
                type="response.completed", response=response, sequence_number=4,
            )
        finally:
            closed.append(index)

    return SimpleNamespace(model="lpai-glm-5.3", stream_response=stream), calls, closed


@pytest.mark.asyncio
@pytest.mark.parametrize("reasoning_only", [False, True])
@pytest.mark.parametrize("empty_completed", [False, True])
async def test_runner_only_receives_accepted_items(
    reasoning_only, empty_completed, monkeypatch, tmp_path,
):
    from siada.services.file_session import FileSession

    model, calls, closed = _stream_model([
        _output(answer="" if reasoning_only else "bad\ufffd"),
        _output("coherent", "ok"),
    ], empty_completed=empty_completed)

    async def check(output):
        # The provider stream is already closed before the fast model starts.
        assert len(calls) == len(closed)
        return output[0].summary[0].text.startswith("broken")

    monkeypatch.setattr(guard, "is_garbled_output", check)
    # Nested wrappers occur at effective-context admission.
    wrapper = ModelWrapper(ModelWrapper(model))
    session = FileSession("integrity-test", sessions_dir=tmp_path)
    result = Runner.run_streamed(
        Agent(name="IntegrityTest", model=wrapper, instructions=_SYSTEM_INSTRUCTIONS),
        input="hello",
        run_config=RunConfig(tracing_disabled=True),
        session=session,
    )
    raw = [event.data async for event in result.stream_events()
           if event.type == "raw_response_event"]
    assert result.final_output == "ok"
    assert calls and len(calls) == 2
    assert calls[0]["system_instructions"] == _SYSTEM_INSTRUCTIONS
    recovered = calls[1]["system_instructions"]
    assert "The current user is synthetic-user.\nRequest marker: " in recovered
    assert re.sub(r"(?m)^Request marker: [a-f0-9]{32}\n", "", recovered) == _SYSTEM_INSTRUCTIONS
    assert closed == [0, 1]
    assert [event.delta for event in raw if event.type == "response.output_text.delta"] == ["ok"]
    assert [
        event.delta for event in raw
        if event.type == "response.reasoning_summary_text.delta"
    ] == ["coherent"]
    assert [item.raw_item.type for item in result.new_items] == ["reasoning", "message"]
    assert result.new_items[0].raw_item.summary[0].text == "coherent"
    assert len(result.raw_responses) == 1
    history = await session.get_items()
    serialized = json.dumps(history, ensure_ascii=False)
    assert "broken" not in serialized and "\ufffd" not in serialized
    assert serialized.count("coherent") == 1
    assert [item["type"] for item in history if "type" in item] == ["reasoning", "message"]


@pytest.mark.asyncio
async def test_stream_exhaustion_does_not_release_corrupt_reasoning_or_answer(monkeypatch):
    monkeypatch.setattr(guard, "is_garbled_output", AsyncMock(return_value=True))
    model, calls, closed = _stream_model([_output()])
    seen = []
    with pytest.raises(guard.GarbledModelOutputError):
        async for event in ModelWrapper(model).stream_response(**_args()):
            seen.append(event)
    assert len(calls) == 3
    assert closed == [0, 1, 2]
    assert not any(event.type in {
        "response.reasoning_summary_text.delta",
        "response.output_text.delta", "response.output_item.done", "response.completed",
    } for event in seen)


@pytest.mark.asyncio
async def test_tool_response_commits_without_classification_or_replay(monkeypatch):
    check = AsyncMock(return_value=True)
    monkeypatch.setattr(guard, "is_garbled_output", check)
    tool = ResponseFunctionToolCall.model_construct(
        type="function_call", id="tool", call_id="call", name="run_cmd",
        arguments='{"command": "echo ok"}', status="completed",
    )
    model, calls, closed = _stream_model([_output(answer="") + [tool]])
    events = [event async for event in ModelWrapper(model).stream_response(**_args())]
    assert len(calls) == 1
    assert closed == [0]
    check.assert_not_awaited()
    assert any(event.type == "response.output_item.done" and event.item is tool for event in events)


@pytest.mark.asyncio
async def test_no_check_for_tool_outputs_or_empty_response(monkeypatch):
    from siada.provider import fast_llm
    call = AsyncMock()
    monkeypatch.setattr(fast_llm, "fast_completion", call)
    for items in [[], [{"type": "function_call_output", "output": "\ufffd"}],
                  [{"type": "function_call", "arguments": "\ufffd"}]]:
        assert not await guard.is_garbled_output(items)
    call.assert_not_awaited()


@pytest.mark.asyncio
async def test_other_models_keep_existing_streaming(monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr(guard, "is_garbled_output", check)
    model, calls, closed = _stream_model([_output()])
    model.model = "glm-5.3"
    events = [event async for event in ModelWrapper(model).stream_response(**_args())]
    check.assert_not_awaited()
    assert len(calls) == 1
    assert any(event.type == "response.output_text.delta" for event in events)


@pytest.mark.asyncio
async def test_cancelled_check_propagates_and_resets_context(monkeypatch):
    from siada.provider import fast_llm
    monkeypatch.setattr(fast_llm, "fast_completion", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await guard.is_garbled_output(_output())
    assert not guard._CLASSIFYING.get()


def test_long_sample_keeps_encoding_anomaly_and_ends():
    text = "start" + "a" * 8000 + "\ufffd" + "b" * 8000 + "end"
    sample = guard._sample(text)
    assert "\ufffd" in sample
    assert sample.startswith("start") and sample.endswith("end")
    assert len(sample) < 6100


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("exhausted", [False, True])
async def test_rejected_output_logs_text_and_retry_action(
    streaming, exhausted, monkeypatch,
):
    diagnostic_logger = Mock()
    monkeypatch.setattr(guard, "logger", diagnostic_logger)
    sleep = AsyncMock()
    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(
        guard, "is_garbled_output",
        AsyncMock(side_effect=[True, True, True] if exhausted else [True, False]),
    )
    bad = _output("broken\ufffd\n\x1b[31m reasoning", "bad\ufffd answer")
    good = _output("coherent", "ok")
    if streaming:
        model, calls, closed = _stream_model([bad] if exhausted else [bad, good])

        async def invoke():
            return [event async for event in ModelWrapper(model).stream_response(**_args())]
    else:
        call = AsyncMock(
            side_effect=[_response(bad)] * 3 if exhausted
            else [_response(bad), _response(good)],
        )
        wrapper = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))

        async def invoke():
            return await wrapper.get_response(**_args())

    if exhausted:
        with pytest.raises(guard.GarbledModelOutputError):
            await invoke()
    else:
        await invoke()
    logs = [
        entry.args[0] % entry.args[1:]
        for entry in diagnostic_logger.warning.call_args_list
    ]
    decisions = [line for line in logs if "corrupt response:" in line]
    payloads = [
        json.loads(line.split(" text=", 1)[1])
        for line in logs if "rejected output:" in line
    ]
    assert len(payloads) == (3 if exhausted else 1)
    assert all(payload["reasoning"] == bad[0].summary[0].text for payload in payloads)
    assert all(payload["answer"] == "bad\ufffd answer" for payload in payloads)
    assert all(not payload["reasoning_sampled"] for payload in payloads)
    assert "action=retry strategy=environment_marker delay=5s" in decisions[0]
    assert [entry.args[0] for entry in sleep.await_args_list] == (
        [5, 10] if exhausted else [5]
    )
    if exhausted:
        assert "attempt=2/3 action=retry strategy=environment_marker delay=10s" in decisions[1]
        assert "attempt=3/3 action=raise" in decisions[-1]
        assert decisions[-1].endswith("delay=0s")
    assert all("\n" not in line and "\x1b" not in line for line in logs)
    assert not any("coherent" in line or _SYSTEM_INSTRUCTIONS in line for line in logs)


def test_rejected_output_log_samples_long_text(monkeypatch):
    diagnostic_logger = Mock()
    monkeypatch.setattr(guard, "logger", diagnostic_logger)
    text = "start" + "a" * 8000 + "\ufffd" + "b" * 8000 + "end"
    guard.log_corrupt_response(_output(text, ""), "synthetic-response", 1)
    entry = diagnostic_logger.warning.call_args_list[-1]
    payload = json.loads(entry.args[-1])
    assert payload["reasoning"] == guard._sample(text)
    assert payload["reasoning_chars"] == len(text)
    assert payload["reasoning_sampled"] is True
    assert payload["answer_chars"] == 0
    assert payload["answer_sampled"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_cancellation_during_corruption_backoff_stops_retry(streaming, monkeypatch):
    monkeypatch.setattr(guard, "is_garbled_output", AsyncMock(return_value=True))
    sleep = AsyncMock(side_effect=asyncio.CancelledError)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    if streaming:
        model, calls, closed = _stream_model([_output()])
        with pytest.raises(asyncio.CancelledError):
            async for event in ModelWrapper(model).stream_response(**_args()):
                assert event.type == "response.created"
        assert len(calls) == 1 and closed == [0]
    else:
        call = AsyncMock(return_value=_response(_output()))
        wrapper = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))
        with pytest.raises(asyncio.CancelledError):
            await wrapper.get_response(**_args())
        call.assert_awaited_once()
    sleep.assert_awaited_once_with(5)


@pytest.mark.asyncio
async def test_concurrent_requests_do_not_share_recovery_marker(monkeypatch):
    prompts = {"bad": [], "good": []}
    first_bad_arrived = asyncio.Event()
    good_arrived = asyncio.Event()

    async def call(**kwargs):
        key = kwargs["input"]
        prompts[key].append(kwargs["system_instructions"])
        if key == "bad" and len(prompts[key]) == 1:
            first_bad_arrived.set()
            await good_arrived.wait()
            return _response(_output())
        if key == "good":
            await first_bad_arrived.wait()
            good_arrived.set()
        return _response(_output("coherent", "ok"))

    async def check(output):
        await asyncio.sleep(0)
        return output[0].summary[0].text.startswith("broken")

    monkeypatch.setattr(guard, "is_garbled_output", check)
    wrapper = ModelWrapper(SimpleNamespace(model="lpai-glm-5.3", get_response=call))
    bad_args, good_args = _args(), _args()
    bad_args["input"], good_args["input"] = "bad", "good"
    results = await asyncio.gather(
        wrapper.get_response(**bad_args), wrapper.get_response(**good_args),
    )
    assert len(results) == 2
    assert prompts["good"] == [_SYSTEM_INSTRUCTIONS]
    assert len(prompts["bad"]) == 2
    assert "The current user is synthetic-user.\nRequest marker: " in prompts["bad"][1]


@pytest.mark.asyncio
async def test_closing_live_stream_closes_provider_without_check(monkeypatch):
    check = AsyncMock()
    monkeypatch.setattr(guard, "is_garbled_output", check)
    model, calls, closed = _stream_model([_output()])
    stream = ModelWrapper(model).stream_response(**_args())
    assert (await anext(stream)).type == "response.created"
    await stream.aclose()
    assert closed == [0]
    check.assert_not_awaited()


@pytest.mark.asyncio
async def test_buffer_limit_preserves_stream_without_retry(monkeypatch):
    monkeypatch.setattr(guard, "_MAX_BUFFER_CHARS", 1)
    check = AsyncMock()
    monkeypatch.setattr(guard, "is_garbled_output", check)
    model, calls, closed = _stream_model([_output()])
    events = [event async for event in ModelWrapper(model).stream_response(**_args())]
    assert len(calls) == 1
    check.assert_not_awaited()
    assert events[-1].type == "response.completed"


@pytest.mark.asyncio
async def test_transport_retry_discards_buffered_reasoning(monkeypatch):
    from siada.provider import retry

    monkeypatch.setattr(retry, "_backoff", AsyncMock())
    check = AsyncMock(return_value=False)
    monkeypatch.setattr(guard, "is_garbled_output", check)
    model, calls, closed = _stream_model([
        _output("interrupted\ufffd reasoning", ""),
        _output("coherent", "ok"),
    ], fail_first_transport=True)
    events = [event async for event in ModelWrapper(model).stream_response(**_args())]
    assert len(calls) == 2 and closed == [0, 1]
    assert [
        event.delta for event in events
        if event.type == "response.reasoning_summary_text.delta"
    ] == ["coherent"]
    assert [
        event.delta for event in events if event.type == "response.output_text.delta"
    ] == ["ok"]
    check.assert_awaited_once()


@pytest.mark.parametrize("newline", ["\n", "\r\n"])
@pytest.mark.parametrize("trailing_newline", [False, True])
def test_recovery_marker_follows_username_and_preserves_original(
    newline, trailing_newline, monkeypatch,
):
    monkeypatch.setattr(guard, "uuid4", lambda: SimpleNamespace(hex="a" * 32))
    original = newline.join((
        "# Instructions", "Keep these instructions.",
        "# SYSTEM INFORMATION", "Operating System: Synthetic OS",
        "The current user is synthetic-user.",
    ))
    if trailing_newline:
        original += newline
    recovered = guard.recovery_instructions(original)
    marker = f"{newline}Request marker: {'a' * 32}"
    assert recovered == original.replace(
        "The current user is synthetic-user.",
        f"The current user is synthetic-user.{marker}",
    )
    assert "# Response recovery" not in recovered
    assert "Produce coherent text" not in recovered


@pytest.mark.parametrize("username", ["synthetic-user", None])
def test_recovery_marker_is_inside_actual_glm_environment(username):
    from siada.agent_hub.coder.prompt.assembly.context import SystemPromptContext
    from siada.agent_hub.coder.prompt.assembly.system import render_coding_system_prompt
    from siada.agent_hub.coder.prompt.selection.profiles import resolve_prompt_profile

    context = SystemPromptContext(
        cwd="/synthetic/workspace", os_name="Synthetic OS", home_dir="/synthetic/home",
        capabilities="# CAPABILITIES\nSynthetic tools.", interactive_mode=True,
        username=username, subagent_enabled=False,
    )
    original = render_coding_system_prompt(resolve_prompt_profile("lpai-glm-5.3"), context)
    recovered = guard.recovery_instructions(original)
    marker = re.search(r"(?m)^Request marker: [a-f0-9]{32}\n", recovered)
    assert marker is not None
    assert recovered[:marker.start()] + recovered[marker.end():] == original
    assert recovered.index("# Environment") < marker.start() < recovered.index("# Context management")
    if username:
        assert f"The current user is {username}.\nRequest marker: " in recovered


def test_missing_username_does_not_insert_marker_in_memory():
    original = (
        "# Environment\nPlatform: Synthetic OS\n\n"
        "# Combined Memory\nThe current user is quoted-from-history.\n"
    )
    recovered = guard.recovery_instructions(original)
    marker_index = recovered.index("Request marker:")
    assert recovered.index("# Environment") < marker_index < recovered.index("# Combined Memory")
    assert recovered.endswith("# Combined Memory\nThe current user is quoted-from-history.\n")


@pytest.mark.parametrize("instructions", [None, "", "Custom agent instructions."])
def test_custom_prompt_without_environment_gets_metadata_section(instructions):
    recovered = guard.recovery_instructions(instructions)
    expected_prefix = f"{instructions}\n\n" if instructions else ""
    assert recovered.startswith(f"{expected_prefix}# SYSTEM INFORMATION\nRequest marker: ")
    assert "# Response recovery" not in recovered
    assert "Produce coherent text" not in recovered