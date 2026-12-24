"""Offline contracts for program-owned compaction continuation and recovery."""

import asyncio
import copy
import json
import threading
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents import Agent, ModelResponse
from agents.run_config import CallModelData, ModelInputData

from siada.agent_hub.context_filter import api_message_transfer_filter as transfer
from siada.agent_hub.context_filter import compaction_strategy as shared
from siada.agent_hub.context_filter import compaction_threshold as threshold
from siada.foundation.code_agent_context import CodeAgentContext
from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.provider import provider_factory
from siada.provider.token_counting import TokenCountingInfo
from siada.services import compaction_recovery as recovery
from siada.services.goal.models import Goal
from siada.services.goal.prompts import build_goal_reminder_text, merge_goal_reminder_into_input
from siada.services.memory import combined_memory
from siada.services.session_storage import SessionStorageError
from siada.services.siada_runner import SiadaRunner
from siada.support.message_classifier import is_hidden_runtime_content
from siada.support.slash_commands import SlashCommands
from siada.tools.agent import sub_agent_compaction_filter as subagent
from siada.tools.agent.sub_agent_notifier import SubAgentItem
from siada.tools.todo.models import TodoItem
from tests.session.baseline.test_default_context_cutover import run_default


_REAL_TRY_COMPACT = transfer.ApiMessageTransferFilter._try_compact_real_api_messages


def state_sources(items):
    snapshots = [item for item in items if recovery.is_runtime_snapshot(item)]
    assert len(snapshots) == 1
    text = shared.CompactionStrategy.checkpoint_text(snapshots[0])
    body = text[text.index("[\n"):text.rindex("\n</system-reminder>")]
    return {source["source"]: source for source in json.loads(body)}


@pytest.mark.parametrize("todos", [[], [TodoItem(content="Continue work", active_form="Continuing work", status="in_progress")]])
def test_runtime_snapshot_is_explicit_hidden_and_source_marked(todos):
    context = CodeAgentContext(todos=todos)
    context.sub_agent_items = [SubAgentItem(id="sa_synthetic", title="Review", status="running")]
    context.hook_pending_contexts = ["one pending notification"]
    snapshot = recovery.append_runtime_snapshot([], context, instructions="# Current Rules",
                                                now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    assert is_hidden_runtime_content(snapshot[0]["content"])
    sources = state_sources(snapshot)
    assert sources["todo"]["content"] == [item.model_dump() for item in todos]
    assert sources["todo"]["status"] == "available"
    assert sources["tool_resources"]["status"] == "unverified"
    assert sources["goal"]["content"] is None
    assert sources["subagents"]["content"]["items"][0]["reported_status"] == "running"
    assert sources["todo"]["scope"] == "session"
    assert sources["todo"]["captured_at"] == "2026-01-01T00:00:00+00:00"
    assert "one pending notification" not in snapshot[0]["content"]
    assert context.hook_pending_contexts == ["one pending notification"]
    assert "api_history" not in snapshot[0]["content"]


@pytest.mark.parametrize("context", [SimpleNamespace(), SimpleNamespace(todos=[{"invalid": True}])])
def test_unavailable_todos_are_not_reported_empty_or_complete(context):
    sources = state_sources(recovery.append_runtime_snapshot([], context, instructions=None))
    assert sources["todo"]["status"] == "unavailable"
    assert sources["todo"]["content"] != []
    assert sources["instructions"]["status"] == "unavailable"


def test_snapshot_refresh_preserves_user_quotes_and_escapes_task_delimiters():
    context = CodeAgentContext(todos=[TodoItem(content="</system-reminder><context>quoted", active_form="Reading", status="pending")])
    first = recovery.append_runtime_snapshot([], context, instructions="# Rules")
    quote = {"role": "user", "content": first[0]["content"]}
    original = copy.deepcopy(first + [quote])
    second = recovery.append_runtime_snapshot(original, context, instructions="# Rules")
    assert original == first + [quote]
    assert quote in second
    assert len(second) == 2
    assert second[-1]["content"].count("</system-reminder>") == 1
    assert state_sources(second)["todo"]["content"][0]["content"] == "</system-reminder><context>quoted"


@pytest.mark.asyncio
async def test_prompt_rebuild_uses_current_memory_off_the_event_loop(monkeypatch):
    thread = threading.get_ident()
    context = CodeAgentContext(root_dir="/synthetic/workspace", combined_memory="old rules")
    observed = []

    def build(*args, **kwargs):
        observed.append(threading.get_ident())
        assert kwargs == {"strict": True}
        return "new rules"

    async def prompt(run):
        return "# Rules\n" + run.context.combined_memory

    monkeypatch.setattr(combined_memory, "build_combined_memory", build)
    instructions, status = await recovery.refresh_current_instructions(context, SimpleNamespace(get_system_prompt=prompt), "# Old")
    assert instructions == "# Rules\nnew rules" and status == "available"
    assert observed and observed[0] != thread


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["memory", "prompt"])
async def test_rebuild_failure_keeps_prior_instructions_and_marks_stale(monkeypatch, failure):
    context = CodeAgentContext(combined_memory="previous rules")
    if failure == "memory":
        def fail(*args, **kwargs):
            raise OSError("synthetic read failure")
        monkeypatch.setattr(combined_memory, "build_combined_memory", fail)
    else:
        monkeypatch.setattr(combined_memory, "build_combined_memory", lambda *args, **kwargs: "new rules")
    prompt = AsyncMock(side_effect=ValueError("synthetic prompt failure"))
    instructions, status = await recovery.refresh_current_instructions(context, SimpleNamespace(get_system_prompt=prompt), "# Prior Rules")
    assert instructions == "# Prior Rules" and status == "stale"
    if failure == "memory":
        assert context.combined_memory == "previous rules"
        prompt.assert_not_awaited()


@pytest.mark.asyncio
async def test_child_rebuild_does_not_load_parent_memory(monkeypatch):
    build = MagicMock(side_effect=AssertionError("parent memory must not be loaded"))
    monkeypatch.setattr(combined_memory, "build_combined_memory", build)
    child = CodeAgentContext(is_subagent=True)
    agent = Agent(name="child", instructions="# Child Scope")
    instructions, status = await recovery.refresh_current_instructions(child, agent, "# Child Scope")
    assert instructions == "# Child Scope" and status == "available"
    assert state_sources(recovery.append_runtime_snapshot([], child, instructions=instructions))["todo"]["content"] == []
    build.assert_not_called()


def test_strict_memory_rebuild_rejects_partial_project_rules(monkeypatch):
    from siada.services import rule_memory

    monkeypatch.setattr(rule_memory, "load_hierarchical_context", MagicMock(side_effect=OSError("unavailable rules")))
    with pytest.raises(OSError, match="unavailable rules"):
        combined_memory.build_combined_memory("/synthetic/workspace", None, None, strict=True)


def configure_compaction(baseline, monkeypatch):
    monkeypatch.delenv("SIADA_COMPACT_MODEL", raising=False)
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: SimpleNamespace(get_token_counting_info=TokenCountingInfo))
    monkeypatch.setattr(transfer.ApiMessageTransferFilter, "_try_compact_real_api_messages", _REAL_TRY_COMPACT)
    session = baseline.session()
    config = session.siada_config.llm_config
    config.model_name, config.provider, config.context_window = "gpt-4o", "synthetic", 100_000
    monkeypatch.setattr(threshold, "COMPACTION_HEADROOM_TOKENS", config.context_window)
    from siada.agent_hub.context_filter import recent_history

    original = recent_history.retention_budget
    monkeypatch.setattr(recent_history, "retention_budget", lambda window, overhead=0, configured=None, **kwargs: original(window, overhead, configured=1, **kwargs))
    history = [{"role": "user", "content": f"Earlier work {index}: " + "x" * 700} for index in range(8)]
    history.append({"role": "user", "content": "Only phase two. Do not publish or build history lookup."})
    completion = AsyncMock(return_value=ModelResponse(output=[baseline.text("<context>Continue phase two.</context>")], usage=baseline.usage(), response_id="synthetic-summary"))
    monkeypatch.setattr(shared, "one_shot_completion", completion)
    return session, history, completion


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("manual", [False, True])
async def test_first_post_compaction_request_contains_current_todos_and_one_prefix(baseline, monkeypatch, stream, manual):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.todos = [TodoItem(content="Write regression coverage", active_form="Writing regression coverage", status="in_progress")]
    context.hook_pending_contexts = ["<system-reminder>One pending child result.</system-reminder>"]
    if manual:
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: Agent(name="cached", instructions="# Current Rules")})
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert not io.print_error.called
        session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("continue", "continued")]])
    await run_default(baseline, session, model, stream=stream, context=context, input=[], hooks=SiadaRunHooks(processors=[]))
    request = model.requests[0]
    sources = state_sources(request["input"])
    assert sources["todo"]["content"] == [todo.model_dump() for todo in context.todos]
    prefix = recovery.CHECKPOINT_CONTINUATION_PREFIX
    assert json.dumps(request["input"]).count(prefix.splitlines()[0]) == 1
    assert request["input"].count({"role": "system", "content": "<system-reminder>One pending child result.</system-reminder>"}) == 1
    assert context.hook_pending_contexts == []
    committed = store.get_context_snapshot_sync()["items"]
    assert state_sources(committed) == sources
    assert (await store.get_history_items())[:len(history)] == history
    # Recovery is owned by the effective checkpoint, not an end-hook write.
    assert not any(recovery.is_runtime_snapshot(item) for item in await store.get_history_items())
    completion.assert_awaited_once()
    if not manual:
        assert request["instructions"] == "# Test"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_repeated_manual_compaction_persists_one_current_goal_reminder(baseline, monkeypatch, stream):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    context = baseline.context(session)
    goal = Goal.create("Finish the synthetic phase two")
    goal.reminder_injected = True
    context.goal = goal
    retained_text = history[-1]["content"]
    history[-1:] = merge_goal_reminder_into_input(retained_text, goal)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)

    monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
    agent = Agent(name="cached", instructions="# Current Rules")
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: agent})
    completion.side_effect = [
        ModelResponse(
            output=[baseline.text(f"<context>Continue phase two, checkpoint {step}.</context>")],
            usage=baseline.usage(), response_id=f"summary-{step}",
        )
        for step in (1, 2)
    ]
    io = MagicMock()
    commands = SlashCommands(io=io)
    fresh_reminder = build_goal_reminder_text(goal, post_compaction=True)
    retained_request = {"role": "user", "content": [
        {"type": "input_text", "text": retained_text},
        {"type": "input_text", "text": fresh_reminder},
    ]}
    version = store.get_context_snapshot_sync()["context_version"]
    for step in (1, 2):
        commands.cmd_compact(session, "")
        io.print_error.assert_not_called()
        assert completion.await_count == step
        snapshot = store.get_context_snapshot_sync()
        assert snapshot["context_version"] > version
        version = snapshot["context_version"]
        assert retained_request in snapshot["items"]
        assert state_sources(snapshot["items"])["goal"]["content"]["objective"] == goal.objective

    session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("continue", "continued")]])
    await run_default(baseline, session, model, stream=stream, context=context, input=[], hooks=SiadaRunHooks(processors=[]))
    assert retained_request in model.requests[0]["input"]
    assert (await store.get_history_items())[:len(history)] == history


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_recovery_survives_model_failure_without_duplicate_on_next_run(baseline, monkeypatch, stream):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    failed_model = baseline.model(session, [RuntimeError("synthetic model failure")])
    with pytest.raises(RuntimeError, match="synthetic model failure"):
        await run_default(baseline, session, failed_model, stream=stream, input=[], context=context)
    committed = store.get_context_snapshot_sync()["items"]
    sources = state_sources(committed)
    session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("retry completed")]])
    await run_default(baseline, session, model, stream=stream, input=[], context=context)
    assert state_sources(model.requests[0]["input"]) == sources
    assert json.dumps(model.requests[0]["input"]).count("# Task Checkpoint Continuation") == 1
    completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_storage_failure_does_not_publish_checkpoint_or_call_model(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    before = store.get_context_snapshot_sync()
    original = store.replace_context_items

    async def fail(items, **kwargs):
        if any(recovery.is_runtime_snapshot(item) for item in items):
            raise SessionStorageError("synthetic recovery write failed")
        return await original(items, **kwargs)

    monkeypatch.setattr(store, "replace_context_items", fail)
    model = baseline.model(session, [[baseline.text("should not run")]])
    with pytest.raises(SessionStorageError, match="synthetic recovery write failed"):
        await run_default(baseline, session, model, stream=False, input=[])
    assert store.get_context_snapshot_sync()["items"] == before["items"]
    assert model.requests == []
    completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_budget_checks_include_runtime_snapshot_before_subagent_replacement(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    config = session.siada_config.llm_config
    memory = subagent.InMemorySession()
    await memory.add_items(history)
    original = copy.deepcopy(await memory.get_items())
    child = CodeAgentContext(is_subagent=True)
    agent = Agent(name="child", instructions="# Child Rules")
    validate = shared.CompactionStrategy.validate_compacted_request
    observed = []

    def reject(self, messages, *args, **kwargs):
        if any(recovery.is_runtime_snapshot(item) for item in messages):
            observed.append(messages)
            raise shared.CompactionError("runtime recovery exceeds budget")
        return validate(self, messages, *args, **kwargs)

    monkeypatch.setattr(shared.CompactionStrategy, "validate_compacted_request", reject)
    result = await subagent.make_sub_agent_compaction_filter(config, memory)(CallModelData(
        context=child, agent=agent, model_data=ModelInputData(input=original, instructions="# Child Rules"),
    ))
    assert observed and state_sources(observed[0])["todo"]["scope"] == "subagent"
    assert result.input == await memory.get_items()
    assert "trimmed without a summary" in shared.CompactionStrategy.checkpoint_text(result.input[0])
    completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_first_request_uses_rebuilt_instructions_not_only_next_turn(baseline, monkeypatch):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    await session.openai_session.add_items(history)
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.combined_memory = "Old project rules"
    monkeypatch.setattr(combined_memory, "build_combined_memory", lambda *args, **kwargs: "Current project rules: do not publish")

    async def prompt(self, run):
        return "# Rules\n" + run.context.combined_memory

    monkeypatch.setattr(Agent, "get_system_prompt", prompt)
    model = baseline.model(session, [[baseline.text("continued")]])
    await run_default(baseline, session, model, stream=False, input=[], context=context)
    assert model.requests[0]["instructions"] == "# Rules\nCurrent project rules: do not publish"
    assert state_sources(model.requests[0]["input"])["instructions"]["status"] == "available"


@pytest.mark.asyncio
async def test_rebuilt_instruction_budget_failure_uses_basic_trim_with_original_instructions(baseline, monkeypatch):
    session, history, _ = configure_compaction(baseline, monkeypatch)
    await session.openai_session.add_items(history)
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.combined_memory = "Original rules"
    monkeypatch.setattr(combined_memory, "build_combined_memory", lambda *args, **kwargs: "Budget expansion " * 100_000)

    async def prompt(self, run):
        return "# Rules\n" + run.context.combined_memory

    monkeypatch.setattr(Agent, "get_system_prompt", prompt)
    model = baseline.model(session, [[baseline.text("continued")]])
    await run_default(baseline, session, model, stream=False, input=[], context=context)
    sent = model.requests[0]["input"]
    assert "trimmed without a summary" in sent[0]["content"][0]["text"]
    assert model.requests[0]["instructions"] == "# Rules\nOriginal rules"
    assert session.openai_session.get_context_snapshot_sync()["items"][:len(sent)] == sent
    assert (await session.openai_session.get_history_items())[:len(history)] == history


@pytest.mark.asyncio
async def test_cancelled_rebuild_never_commits_successful_checkpoint(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    await session.openai_session.add_items(history)
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    prompt_calls = 0

    async def prompt(self, run):
        nonlocal prompt_calls
        prompt_calls += 1
        if prompt_calls > 1:
            raise asyncio.CancelledError()
        return "# Rules"

    monkeypatch.setattr(Agent, "get_system_prompt", prompt)
    model = baseline.model(session, [[baseline.text("should not run")]])
    with pytest.raises(asyncio.CancelledError):
        await run_default(baseline, session, model, stream=False, input=[])
    assert session.openai_session.get_context_snapshot_sync()["items"] == history
    assert not model.requests
    completion.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("prompt", ["generic", "gpt"])
async def test_rolling_checkpoint_excludes_program_prefix_and_old_snapshots(baseline, monkeypatch, prompt):
    from siada.agent_hub.context_filter.header_summary_compaction_strategy import SummarizeWithHeaderCompaction

    session, history, completion = configure_compaction(baseline, monkeypatch)
    strategy = SummarizeWithHeaderCompaction(compaction_prompt=prompt, recent_tokens=1)
    config = session.siada_config.llm_config
    first = await strategy.compact(config, history, counting_info=TokenCountingInfo(model_name="gpt-4o"))
    checkpoint = recovery.append_runtime_snapshot(first.messages, baseline.context(session), instructions="# Rules")
    second = await strategy.compact(config, checkpoint + history, counting_info=TokenCountingInfo(model_name="gpt-4o"))
    assert second.compacted
    assert json.dumps(second.messages).count("# Task Checkpoint Continuation") == 1
    assert shared.CompactionStrategy.checkpoint_text(second.messages[0]) == "<context>Continue phase two.</context>"
    assert not any(recovery.is_runtime_snapshot(item) for item in second.messages)
    payload = completion.await_args.args[0]
    assert "# Task Checkpoint Continuation" not in json.dumps(payload)
    assert "Current Runtime State After Compaction" not in json.dumps(payload)
    understanding = json.loads(payload[-1]["content"].split("\n# Understanding Context\n", 1)[1])
    assert understanding["previous_checkpoints"] == ["Continue phase two."]


@pytest.mark.asyncio
async def test_subagent_commits_own_state_once_and_reuses_it(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    memory = subagent.InMemorySession()
    await memory.add_items(history)
    child = CodeAgentContext(is_subagent=True, todos=[TodoItem(content="Child task", active_form="Working", status="pending")])
    agent = Agent(name="child", instructions="# Child Rules")
    callback = subagent.make_sub_agent_compaction_filter(session.siada_config.llm_config, memory)
    data = CallModelData(context=child, agent=agent, model_data=ModelInputData(input=history, instructions="# Child Rules"))
    first = await callback(data)
    assert state_sources(first.input)["todo"]["content"][0]["content"] == "Child task"
    assert first.instructions == "# Child Rules"
    assert await memory.get_items() == first.input
    monkeypatch.setattr(threshold, "COMPACTION_HEADROOM_TOKENS", 0)
    second = await callback(data)
    assert second.input == first.input
    completion.assert_awaited_once()


@pytest.mark.asyncio
async def test_unchanged_checkpoint_does_not_retimestamp_or_duplicate_snapshot(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    memory = subagent.InMemorySession()
    await memory.add_items(history)
    child = CodeAgentContext(is_subagent=True)
    agent = Agent(name="child", instructions="# Child Rules")
    callback = subagent.make_sub_agent_compaction_filter(session.siada_config.llm_config, memory)
    data = CallModelData(context=child, agent=agent, model_data=ModelInputData(input=history, instructions="# Child Rules"))
    first = await callback(data)
    second = await callback(data)
    assert second.input == first.input
    assert state_sources(second.input) == state_sources(first.input)
    assert await memory.get_items() == first.input
    assert completion.await_count == 2


@pytest.mark.asyncio
async def test_reopened_session_replays_checkpoint_and_durable_todos(baseline, monkeypatch):
    from siada.services.file_session import FileSession
    from siada.services.session_runtime_state import apply_state, load_state

    session, history, _ = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    context.todos = [TodoItem(content="Resume current task", active_form="Resuming", status="pending")]
    await run_default(baseline, session, baseline.model(session, [[baseline.text("first", "first")]]), stream=False, input=[], context=context)
    expected = state_sources(store.get_context_snapshot_sync()["items"])
    session.state.openai_session = FileSession.from_file(store.history_file)
    restored = baseline.context(session)
    apply_state(restored, load_state(store.session_folder, session.session_id))
    session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("resumed", "resumed")]])
    await run_default(baseline, session, model, stream=False, input=[], context=restored)
    assert restored.todos == context.todos
    assert state_sources(model.requests[0]["input"]) == expected
    assert json.dumps(model.requests[0]["input"]).count("# Task Checkpoint Continuation") == 1
