"""Offline SDK coverage for the shared DeepSeek and GLM reminder lifecycle."""

import asyncio

import pytest
from agents import Agent, RunConfig, Runner, function_tool

from siada.agent_hub.hooks.processors.model_hallucination_suppression_processor import (
    ModelHallucinationSuppressionProcessor,
)
from siada.agent_hub.hooks.processors.repeated_tool_reminder_processor import (
    RepeatedToolReminderProcessor,
    build_repeated_tool_reminder_text,
)
from siada.agent_hub.hooks.siada_agent_hooks import SiadaAgentHooks
from siada.services.effective_context_session import EffectiveContextSession
from siada.support.message_classifier import format_native_items_for_display
from tests.session.baseline.test_compaction_runtime_recovery import configure_compaction


@function_tool
def inspect_status(query: str) -> str:
    """Return deterministic status evidence without touching external resources."""
    return f"Synthetic status for {query}"


async def _run(
    session, model, context, *, stream: bool, input="Check the synthetic status", max_turns=14,
    processors=None,
):
    bridge = EffectiveContextSession(session.openai_session)
    agent = Agent(
        name="CodeGenAgent", model=model, instructions="# Context", tools=[inspect_status],
        hooks=SiadaAgentHooks(processors=processors if processors is not None else [
            ModelHallucinationSuppressionProcessor(), RepeatedToolReminderProcessor(),
        ]),
    )
    config = bridge.configure_run(RunConfig(tracing_disabled=True), agent=agent)
    kwargs = dict(input=input, context=context, session=bridge, run_config=config, max_turns=max_turns)
    if stream:
        result = Runner.run_streamed(agent, **kwargs)
        async for _ in result.stream_events():
            pass
        return result
    return await Runner.run(agent, **kwargs)


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["kivy-deepseek-v4-flash-0731", "deepseek-v4-pro", "lpai-glm-5.3"])
@pytest.mark.parametrize("failure", [None, "storage", "model", "cancel"])
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_reminder_is_admitted_once_and_survives_retry(
    baseline, monkeypatch, stream, model_name, failure, completed_calls,
):
    session = baseline.session()
    session.siada_config.llm_config.model_name = model_name
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8) if count <= completed_calls
    ]
    reminder = reminders[-1]
    steps = [
        [baseline.call(f"status-{index}", "inspect_status", {"query": "same"})]
        for index in range(completed_calls)
    ]
    error = {
        "storage": OSError("synthetic reminder storage failure"),
        "model": RuntimeError("synthetic model failure"),
        "cancel": asyncio.CancelledError("synthetic model cancellation"),
    }.get(failure)
    steps.append(error if failure in ("model", "cancel") else [baseline.text("Checked")])
    model = baseline.model(session, steps)
    update = store._update_metadata

    if failure == "storage":
        def fail(items):
            if reminder in items:
                raise error
            update(items)

        monkeypatch.setattr(store, "_update_metadata", fail)

    if failure is None:
        result = await _run(session, model, context, stream=stream)
        assert result.final_output == "Checked"
    else:
        if failure == "cancel" and stream:
            # The SDK closes a cancelled stream without a final output rather
            # than re-raising its background task's CancelledError to the reader.
            result = await _run(session, model, context, stream=stream)
            assert result.final_output is None or result.final_output == ""
        else:
            with pytest.raises(type(error), match=str(error)):
                await _run(session, model, context, stream=stream)
        assert len(model.requests) == (completed_calls if failure == "storage" else completed_calls + 1)
        assert context.pending_repeated_tool_reminder_items == ([reminder] if failure == "storage" else [])
        assert (await store.get_history_items()).count(reminder) == (failure != "storage")
        monkeypatch.setattr(store, "_update_metadata", update)
        retried_model = baseline.model(session, [[baseline.text("Recovered")]])
        result = await _run(session, retried_model, context, stream=stream, input=[])
        assert result.final_output == "Recovered"
        for item in reminders:
            assert retried_model.requests[0]["input"].count(item) == 1

    assert all(reminder not in request["input"] for request in model.requests[:completed_calls])
    if failure != "storage":
        assert model.requests[completed_calls]["input"].count(reminder) == 1
    persisted = await store.get_history_items()
    for item in reminders:
        assert persisted.count(item) == 1
    assert context.pending_repeated_tool_reminder_items == []
    assert context.pending_hallucination_reminder_items == []
    assert sum(item.get("type") == "function_call" for item in persisted) == completed_calls
    assert all("siada.runtime.repeated-tool" not in item["content"] for item in format_native_items_for_display(persisted))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["deepseek-v4-pro", "lpai-glm-5.3"])
@pytest.mark.parametrize("jsonl", [False, True], ids=["json", "jsonl"])
async def test_repeated_real_compaction_does_not_rearm_the_same_streak(
    baseline, monkeypatch, stream, model_name, jsonl,
):
    from siada.agent_hub.context_filter import api_message_transfer_filter as transfer

    session, _, completion = configure_compaction(baseline, monkeypatch)
    session.siada_config.llm_config.model_name = model_name
    session.siada_config.compaction_strategy = "header_summary"
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    if jsonl:
        store.migrate_to_jsonl_sync()
    context = baseline.context(session)
    real_compact = transfer.ApiMessageTransferFilter._try_compact_real_api_messages

    async def compact_after_nine_calls(processor, **kwargs):
        # Execute real retention, checkpoint reconstruction and storage. Only
        # the external summarizer is mocked by configure_compaction().
        calls = sum(item.get("type") == "function_call" for item in kwargs["real_api_messages"])
        if calls < 9:
            return kwargs["real_api_messages"]
        return await real_compact(processor, **kwargs)

    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", compact_after_nine_calls)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8)
    ]
    steps = [
        [baseline.call(f"compact-status-{index}", "inspect_status", {"query": "same"})]
        for index in range(45)
    ]
    steps.append([baseline.text("Checked")])
    model = baseline.model(session, steps)

    result = await _run(session, model, context, stream=stream, max_turns=47)

    assert result.final_output == "Checked"
    assert completion.await_count >= 5
    assert len(model.requests) == 46
    for request_index, request in enumerate(model.requests):
        expected = [item for count, item in zip((3, 5, 8), reminders) if count <= request_index]
        assert [item for item in request["history"] if item in reminders] == expected
        for reminder in reminders:
            assert request["input"].count(reminder) <= 1
    persisted = await store.get_history_items()
    assert [item for item in persisted if item in reminders] == reminders
    assert sum(item.get("type") == "function_call" for item in persisted) == 45
    assert context.pending_repeated_tool_reminder_items == []

    # A real request, even with identical text, must still start a fresh streak.
    # Keep this second phase uncompressed so every threshold remains visible.
    session.siada_config.auto_compact = False
    new_steps = [
        [baseline.call(f"new-task-status-{index}", "inspect_status", {"query": "same"})]
        for index in range(12)
    ]
    new_model = baseline.model(session, [*new_steps, [baseline.text("New task checked")]])
    result = await _run(session, new_model, context, stream=stream)
    assert result.final_output == "New task checked"
    for request_index, request in enumerate(new_model.requests):
        expected = [item for count, item in zip((3, 5, 8), reminders) if count <= request_index]
        assert [item for item in request["history"][len(persisted):] if item in reminders] == expected
    assert [item for item in (await store.get_history_items()) if item in reminders] == [*reminders, *reminders]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["kivy-deepseek-v4-flash-0731", "deepseek-v4-pro", "lpai-glm-5.3"])
async def test_long_streak_crosses_scan_window_without_repeating_reminders(baseline, stream, model_name):
    session = baseline.session()
    session.siada_config.llm_config.model_name = model_name
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8)
    ]
    steps = [
        [baseline.call(f"status-{index}", "inspect_status", {"query": "same"})]
        for index in range(220)
    ]
    steps.append([baseline.text("Checked")])
    model = baseline.model(session, steps)

    result = await _run(session, model, context, stream=stream, max_turns=222)

    assert result.final_output == "Checked"
    assert len(model.requests) == 221
    assert max(len(request["input"]) for request in model.requests) > 400
    for completed_calls, request in enumerate(model.requests):
        expected = [item for count, item in zip((3, 5, 8), reminders) if count <= completed_calls]
        observed = [item for item in request["input"] if item in reminders]
        assert observed == expected
        # Observe durability at the model boundary, not only after completion.
        assert [item for item in request["history"] if item in reminders] == expected
        if completed_calls in (3, 5, 8):
            assert request["input"][-2]["type"] == "function_call_output"
            assert request["input"][-1] == expected[-1]
    persisted = await store.get_history_items()
    assert [item for item in persisted if item in reminders] == reminders
    assert sum(item.get("type") == "function_call" for item in persisted) == 220
    assert context.pending_repeated_tool_reminder_items == []
    assert context.pending_hallucination_reminder_items == []
    assert all("siada.runtime.repeated-tool" not in item["content"] for item in format_native_items_for_display(persisted))


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["deepseek-v4-pro", "lpai-glm-5.3"])
@pytest.mark.parametrize("completed_calls", [3, 5, 8])
async def test_many_storage_failures_then_model_failures_and_cancellations_do_not_duplicate(
    baseline, monkeypatch, stream, model_name, completed_calls,
):
    session = baseline.session()
    session.siada_config.llm_config.model_name = model_name
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8) if count <= completed_calls
    ]
    reminder = reminders[-1]
    failures = [
        RuntimeError("synthetic repeated model failure") if index % 2 == 0
        else asyncio.CancelledError("synthetic repeated cancellation")
        for index in range(8)
    ]
    steps = [
        [baseline.call(f"retry-status-{index}", "inspect_status", {"query": "same"})]
        for index in range(completed_calls)
    ]
    model = baseline.model(session, [*steps, *failures, [baseline.text("Recovered")]])
    update = store._update_metadata

    def fail_reminder_write(items):
        if reminder in items:
            raise OSError("synthetic repeated storage failure")
        update(items)

    monkeypatch.setattr(store, "_update_metadata", fail_reminder_write)
    for attempt in range(8):
        with pytest.raises(OSError, match="synthetic repeated storage failure"):
            await _run(session, model, context, stream=stream, input="Inspect state" if attempt == 0 else [])
        assert len(model.requests) == completed_calls
        assert context.pending_repeated_tool_reminder_items == [reminder]
        assert (await store.get_history_items()).count(reminder) == 0

    monkeypatch.setattr(store, "_update_metadata", update)
    for attempt, error in enumerate(failures):
        if isinstance(error, asyncio.CancelledError) and stream:
            result = await _run(session, model, context, stream=stream, input=[])
            assert not result.final_output
        else:
            with pytest.raises(type(error), match=str(error)):
                await _run(session, model, context, stream=stream, input=[])
        assert len(model.requests) == completed_calls + attempt + 1
        request = model.requests[-1]
        assert [item for item in request["history"] if item in reminders] == reminders
        for item in reminders:
            assert request["input"].count(item) == 1
        assert context.pending_repeated_tool_reminder_items == []

    result = await _run(session, model, context, stream=stream, input=[])
    assert result.final_output == "Recovered"
    assert [item for item in (await store.get_history_items()) if item in reminders] == reminders
    assert sum(item.get("type") == "function_call" for item in model.requests[-1]["history"]) == completed_calls


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["deepseek-v4-pro", "lpai-glm-5.3"])
async def test_duplicate_hook_dispatch_is_idempotent_at_request_admission(baseline, stream, model_name):
    session = baseline.session()
    session.siada_config.llm_config.model_name = model_name
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8)
    ]
    steps = [
        [baseline.call(f"duplicate-hook-{index}", "inspect_status", {"query": "same"})]
        for index in range(12)
    ]
    model = baseline.model(session, [*steps, [baseline.text("Checked")]])

    # Two independently registered processors dispatch the same callback before
    # admission. The second must not replay an item already staged by the first.
    result = await _run(session, model, context, stream=stream, processors=[
        RepeatedToolReminderProcessor(), RepeatedToolReminderProcessor(),
    ])

    assert result.final_output == "Checked"
    for index, request in enumerate(model.requests):
        expected = [item for count, item in zip((3, 5, 8), reminders) if count <= index]
        assert [item for item in request["input"] if item in reminders] == expected
        assert [item for item in request["history"] if item in reminders] == expected
    assert [item for item in (await store.get_history_items()) if item in reminders] == reminders
    assert context.pending_repeated_tool_reminder_items == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("model_name", ["deepseek-v4-pro", "lpai-glm-5.3"])
async def test_full_default_hook_stack_does_not_rearm_reminders(baseline, monkeypatch, stream, model_name):
    monkeypatch.setattr("siada.foundation.herdr_reporter.report_state", lambda *args, **kwargs: None)
    session = baseline.session()
    session.siada_config.llm_config.model_name = model_name
    store = session.openai_session
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    reminders = [
        {"role": "user", "content": build_repeated_tool_reminder_text("inspect_status", count)}
        for count in (3, 5, 8)
    ]
    steps = [
        [baseline.call(f"default-hooks-{index}", "inspect_status", {"query": "same"})]
        for index in range(32)
    ]
    model = baseline.model(session, [*steps, [baseline.text("Checked")]])

    result = await _run(session, model, context, stream=stream, max_turns=34,
                        processors=SiadaAgentHooks().processors)

    assert result.final_output == "Checked"
    assert len(model.requests) == 33
    for index, request in enumerate(model.requests):
        expected = [item for count, item in zip((3, 5, 8), reminders) if count <= index]
        assert [item for item in request["input"] if item in reminders] == expected
        assert [item for item in request["history"] if item in reminders] == expected
    assert [item for item in (await store.get_history_items()) if item in reminders] == reminders
    assert context.pending_repeated_tool_reminder_items == []
