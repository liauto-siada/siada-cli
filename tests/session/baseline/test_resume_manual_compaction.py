"""Offline regression coverage for /compact before the first resumed turn."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from agents import Agent
from filelock import FileLock

from siada.agent_hub.context_filter import utils
from siada.agent_hub.context_filter.compaction_strategy import CompactionStrategy
from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.services.goal import goal_storage
from siada.services import session_jsonl
from siada.services.goal.models import Goal
from siada.services.session_management import SessionManager
from siada.services.session_runtime_state import save_context
from siada.services.session_signature import compute_last_item_signature
from siada.services.siada_runner import SiadaRunner
from siada.support.resume_service import ResumeService
from siada.support.slash_commands import SlashCommands
from siada.tools.todo.models import TodoItem
from tests.session.baseline.test_compaction_runtime_recovery import configure_compaction, state_sources
from tests.session.baseline.test_default_context_cutover import run_default


@pytest.fixture(autouse=True)
def synthetic_tokenizer(monkeypatch):
    # Lifecycle tests must not download tokenizer data on a cold machine.
    monkeypatch.setattr(
        utils, "_calculate_tokens",
        lambda model, value, **kwargs: utils.estimate_tokens([value], safety_margin=1.0),
    )
    monkeypatch.setattr(utils, "_tokenizer_source", lambda _: "synthetic")


def install_agent(baseline, monkeypatch, session, *, cached=False):
    prompt_agent = Agent(name=session.siada_config.agent_name, instructions="# Current Rules")
    agent = SimpleNamespace(
        name=prompt_agent.name, tools=[], get_system_prompt=prompt_agent.get_system_prompt,
    )
    loader = AsyncMock(return_value=agent)
    builder = AsyncMock(side_effect=lambda agent, workspace, owner: baseline.context(owner))
    monkeypatch.setattr(SiadaRunner, "get_agent", loader)
    monkeypatch.setattr(SiadaRunner, "_build_agent_context", builder)
    monkeypatch.setattr(SiadaRunner, "_agent_cache", {agent.name: agent} if cached else {})
    return loader, builder


@pytest.mark.asyncio
@pytest.mark.parametrize("storage", ["legacy", "json", "jsonl"])
@pytest.mark.parametrize("warm", [False, True])
@pytest.mark.parametrize("stream", [False, True])
async def test_resume_then_compact_without_a_new_message(baseline, monkeypatch, storage, warm, stream):
    prepared = storage != "legacy"
    source, history, completion = configure_compaction(baseline, monkeypatch)
    store = source.openai_session
    await store.add_items(history)
    if prepared:
        await store.migrate_legacy_context(allow_history_only=True)
        if storage == "jsonl":
            store.migrate_to_jsonl_sync()
    else:
        SessionManager.sync_api_messages(
            store.session_folder, source.session_id, history,
            last_index=len(history) - 1, last_signature=compute_last_item_signature(history),
        )
    original = baseline.context(source)
    expected_todos = [TodoItem(content="Finish regression coverage", active_form="Finishing coverage", status="in_progress")]
    original.todos = expected_todos
    original.hook_pending_contexts = ["One pending result before resume."]
    original.goal = Goal.create("Preserve the restored task")
    original.goal.status = "paused"
    goal_storage.save_goal(store.session_folder, original.goal)
    save_context(original)
    if warm:
        # A cached context must follow durable restored state, not stale values.
        original.todos = []
        original.goal = Goal.create("Stale cached goal")
        original.activated_skill_names = {"synthetic-prior-skill"}
        source.state.agent_context = original
        SiadaRunner._context_cache[(source.siada_config.agent_name, source.siada_config.workspace, source.session_id)] = original

    resume = ResumeService(source.siada_config.workspace)
    data = resume.session_manager.load_session(source.session_id, store.session_folder)
    target = source if warm else baseline.session("fresh", workspace=baseline.workspace("other-workspace"))
    target.siada_config.llm_config = source.siada_config.llm_config
    resume.restore_to_running_session(data, target)
    assert target.state.agent_context is None
    resume_note = target.state.pending_session_resume_note
    target.state.pending_skill_names = ["synthetic-hidden-skill"]
    loader, builder = install_agent(baseline, monkeypatch, target, cached=warm)
    history_before = await target.openai_session.get_history_items()
    compaction_loops = []
    original_build = builder.side_effect

    async def build_in_compaction(*args, **kwargs):
        # A provider can keep its event loop alive after the worker exits.
        compaction_loops.append(asyncio.get_running_loop())
        return original_build(*args, **kwargs)

    builder.side_effect = build_in_compaction

    io = target.siada_config.io
    SlashCommands(io=io).cmd_compact(target, "")

    assert not io.print_error.called
    lock = target.openai_session.session_folder / "managed_agents" / ".runtime.lease"
    lock.parent.mkdir(exist_ok=True)
    with FileLock(lock, timeout=0):
        pass
    if storage == "jsonl":
        header, rows = session_jsonl.read_history(target.openai_session.history_file, source.session_id)
        started, finished = rows[-2:]
        assert started["type"] == "context.compaction.started"
        assert started["payload"]["trigger"] == "manual"
        assert finished["type"] == "context.compaction.finished"
        assert finished["payload"]["status"] == "committed"
        assert header["has_context_snapshot"]
    io.print_info.assert_not_called()
    compacted = target.openai_session.get_context_snapshot_sync()["items"] if prepared else target.task_message_state.get_real_messages()
    assert io.print_compaction_notice.call_args_list == [
        call("Compacting context..."),
        call(f"Compacted: {len(history)} → {len(compacted)} messages ({len(history) - len(compacted)} removed)"),
    ]
    completion.assert_awaited_once()
    context = SiadaRunner.find_session_context(target)
    assert context is not None and context.session is target
    assert target.state.agent_context is context
    assert context.bound_session_id == target.session_id
    assert context.root_session_id == target.session_id
    assert context.todos == expected_todos
    assert context.goal.objective == "Preserve the restored task" and context.goal.status == "paused"
    assert context.activated_skill_names == ({"synthetic-prior-skill"} if warm else set())
    assert target.state.pending_runtime_state is None
    assert target.state.pending_todos is None and target.state.pending_goal is None
    assert target.state.pending_session_resume_note is None
    assert context.hook_pending_contexts.count(resume_note) == 1
    assert target.state.pending_skill_names == ["synthetic-hidden-skill"]
    SiadaRunner._prepare_checkpoint_with_timeout.assert_not_awaited()
    assert loader.await_count == builder.await_count == int(not warm)
    assert await target.openai_session.get_history_items() == history_before
    if not prepared:
        await target.openai_session.migrate_legacy_context()
    sources = state_sources(target.openai_session.get_context_snapshot_sync()["items"])
    assert sources["todo"]["content"] == [todo.model_dump() for todo in expected_todos]
    assert sources["goal"]["content"]["status"] == "paused"

    await SiadaRunner._prepare_context_for_run(context, target)
    target.siada_config.auto_compact = False
    model = baseline.model(target, [[baseline.text("continued")]])
    await run_default(
        baseline, target, model, stream=stream, input=[], context=context,
        hooks=SiadaRunHooks(processors=[]),
    )
    assert state_sources(model.requests[0]["input"]) == sources
    request_text = "\n".join(CompactionStrategy.checkpoint_text(item) for item in model.requests[0]["input"])
    assert request_text.count(resume_note) == 1
    assert request_text.count("One pending result before resume.") == 1
    assert context.hook_pending_contexts == []
    assert (await target.openai_session.get_history_items())[:len(history_before)] == history_before


def test_compact_empty_session_does_not_initialize_an_agent(baseline, monkeypatch):
    session = baseline.session()
    loader, builder = install_agent(baseline, monkeypatch, session)

    SlashCommands(io=session.siada_config.io).cmd_compact(session, "")

    session.siada_config.io.print_compaction_notice.assert_called_once_with("No conversation history to compact.")
    session.siada_config.io.print_info.assert_not_called()
    session.siada_config.io.print_error.assert_not_called()
    loader.assert_not_awaited()
    builder.assert_not_awaited()


@pytest.mark.asyncio
async def test_compact_short_session_uses_standalone_noop_notices(baseline, monkeypatch):
    session, _, completion = configure_compaction(baseline, monkeypatch)
    history = [{"role": "user", "content": "Short conversation"}]
    await session.openai_session.add_items(history)
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    install_agent(baseline, monkeypatch, session)
    before = session.openai_session.get_context_snapshot_sync()

    SlashCommands(io=session.siada_config.io).cmd_compact(session, "")

    assert session.siada_config.io.print_compaction_notice.call_args_list == [
        call("Compacting context..."),
        call("Nothing to compact (conversation too short or already compact)."),
    ]
    session.siada_config.io.print_info.assert_not_called()
    session.siada_config.io.print_error.assert_not_called()
    completion.assert_not_awaited()
    assert session.openai_session.get_context_snapshot_sync() == before
    assert await session.openai_session.get_history_items() == history


@pytest.mark.asyncio
async def test_compact_agent_initialization_failure_preserves_history_and_can_retry(baseline, monkeypatch):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    await session.openai_session.add_items(history)
    await session.openai_session.migrate_legacy_context(allow_history_only=True)
    loader, builder = install_agent(baseline, monkeypatch, session)
    loader.side_effect = RuntimeError("synthetic agent initialization failure")
    before = session.openai_session.get_context_snapshot_sync()
    commands = SlashCommands(io=session.siada_config.io)

    commands.cmd_compact(session, "")

    session.siada_config.io.print_compaction_notice.assert_called_once_with("Compacting context...")
    session.siada_config.io.print_info.assert_not_called()
    session.siada_config.io.print_error.assert_called_once_with("Compaction failed: synthetic agent initialization failure")
    assert session.openai_session.get_context_snapshot_sync() == before
    assert await session.openai_session.get_history_items() == history
    completion.assert_not_awaited()
    builder.assert_not_awaited()
    loader.side_effect = None
    session.siada_config.io.reset_mock()

    commands.cmd_compact(session, "")

    session.siada_config.io.print_info.assert_not_called()
    assert session.siada_config.io.print_compaction_notice.call_count == 2
    session.siada_config.io.print_error.assert_not_called()
    completion.assert_awaited_once()
