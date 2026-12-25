"""Background launch identity and resume notices survive context replacement."""

import asyncio
import copy
import json
import threading
from unittest.mock import MagicMock

import pytest
from agents import Agent, RunConfig

from siada.agent_hub.hooks.siada_run_hooks import SiadaRunHooks
from siada.services import background_task_state as tasks
from siada.services import compaction_recovery as recovery
from siada.services.session_runtime_state import empty_state, load_state, save_context, validate_state
from siada.services.session_storage import SessionStorageError
from siada.services.siada_runner import SiadaRunner
from siada.support.slash_commands import SlashCommands
from siada.tools.agent import subagent_async
from siada.tools.agent.run_subtask import run_subtask
from siada.tools.coder.run_cmd import run_cmd
from tests.session.baseline.test_compaction_runtime_recovery import configure_compaction, state_sources
from tests.session.baseline.test_default_context_cutover import run_default
from tests.session.baseline.test_state_resume import load_and_restore


def test_old_runtime_schema_defaults_without_migration():
    state = empty_state("synthetic")
    del state["background_tasks"]
    del state["resume_event"]
    original = copy.deepcopy(state)
    validated = validate_state(state, "synthetic")
    assert validated["background_tasks"] == {}
    assert validated["resume_event"] is None
    assert state == original


@pytest.mark.parametrize("field,value", [("background_tasks", []), ("background_tasks", {"id": {}}), ("resume_event", {"id": "only"})])
def test_invalid_recovery_state_is_rejected(field, value):
    state = empty_state("synthetic")
    state[field] = value
    with pytest.raises(SessionStorageError):
        validate_state(state, "synthetic")


@pytest.mark.asyncio
async def test_launch_record_is_committed_before_child_execution(baseline):
    session = baseline.session()
    context = baseline.context(session)
    gate = asyncio.Event()
    observed = []

    async def child():
        observed.append(load_state(session.openai_session.session_folder, session.session_id)["background_tasks"])
        await gate.wait()
        return "done"

    task_id = subagent_async.register_background_subtask(context, child, instruction="Inspect synthetic module")
    task = subagent_async._SESSION_TASKS[session.session_id][task_id]
    try:
        await subagent_async.wait_for_background_launch(session.session_id, task_id)
        assert observed and task_id in observed[0]
        record = context.background_tasks[task_id]
        assert record["launch_message"] == tasks.launch_message(task_id)
        assert record["result_status"] == "pending"
        assert record["title"] == "Inspect synthetic module"
    finally:
        gate.set()
        await task
    state = load_state(session.openai_session.session_folder, session.session_id)
    assert state["background_tasks"][task_id]["result_status"] == "completed"
    assert state["background_tasks"][task_id]["notification_status"] == "pending"
    assert len(state["pending_notifications"]) == 1
    assert len(context.hook_pending_contexts) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_parallel_launches_notify_next_model_request_after_sleep(baseline, monkeypatch, stream):
    session = baseline.session()
    context = baseline.context(session)
    loop = asyncio.get_running_loop()
    sleeping = asyncio.Event()
    both_started = asyncio.Event()
    both_delivered = threading.Event()
    started = set()

    async def child(instruction, *args, **kwargs):
        started.add(instruction)
        if started == {"A", "B"}:
            both_started.set()
        await both_started.wait()
        await sleeping.wait()
        return f"Finished {instruction}"

    def wake():
        if len(context.hook_pending_contexts) == 2:
            both_delivered.set()

    # Hold the shell call open until both completions arrive, without racing a timer.
    def sleep_command(command, **kwargs):
        assert command == "sleep 1"
        records = load_state(session.openai_session.session_folder, session.session_id)["background_tasks"]
        assert len(records) == 2
        for record in records.values():
            path = session.openai_session.session_folder / "managed_agents" / f"{record['agent_id']}.json"
            meta = json.loads(path.read_text())["meta"]
            assert (meta["turnId"], meta["status"], meta["title"]) == (1, "running", record["title"])
        loop.call_soon_threadsafe(sleeping.set)
        assert both_delivered.wait(5)
        return 0, ""

    monkeypatch.setattr("siada.tools.agent.run_subtask._run_subtask_turn", child)
    monkeypatch.setattr("siada.tools.agent.run_subtask.build_sub_agent_run_config", lambda *a, **kw: RunConfig())
    monkeypatch.setattr("siada.tools.coder.run_cmd.run_cmd_impl", sleep_command)
    model = baseline.model(session, [
        [baseline.call(label, "run_subtask", {"instruction": label}) for label in ("A", "B")],
        [baseline.call("pause", "run_cmd", {"command": "sleep 1"})],
        [baseline.text("Integrated both summaries")],
    ])
    subagent_async.register_session_wakeup(session.session_id, wake)
    try:
        async with asyncio.timeout(10):
            await run_default(baseline, session, model, stream=stream, context=context,
                              tools=[run_subtask, run_cmd], hooks=SiadaRunHooks(processors=[]))
    finally:
        both_started.set()
        sleeping.set()
        subagent_async.unregister_session_wakeup(session.session_id)
        await subagent_async.shutdown_session_background_subtasks(session.session_id)

    assert started == {"A", "B"}
    receipts = [item["output"] for item in model.requests[1]["input"]
                if item.get("type") == "function_call_output"]
    assert len({json.loads(receipt)["agent_id"] for receipt in receipts}) == 2
    state = load_state(session.openai_session.session_folder, session.session_id)
    records = list(state["background_tasks"].values())
    assert {r["launch_message"] for r in records} == set(receipts)
    for item in model.requests[1]["input"]:
        if item.get("type") == "function_call_output":
            receipt = json.loads(item["output"])
            record = state["background_tasks"][receipt["task_id"]]
            assert record["agent_id"] == receipt["agent_id"]
            assert record["title"] == item["call_id"]
            assert record["notification_text"].endswith(f"Finished {item['call_id']}")
    assert {r["notification_text"].splitlines()[-1] for r in records} == {"Finished A", "Finished B"}
    for record in records:
        note = {"role": "system", "content": record["notification_text"]}
        assert note not in model.requests[1]["input"]
        assert model.requests[2]["input"].count(note) == 1
        assert record["notification_status"] == "delivered"


@pytest.mark.asyncio
async def test_failed_launch_never_executes_child(baseline, monkeypatch):
    session = baseline.session()
    context = baseline.context(session)
    actions = []

    def fail(*args):
        raise SessionStorageError("synthetic launch storage failure")

    async def child():
        actions.append("executed")
        return "done"

    monkeypatch.setattr(tasks, "write_json", fail)
    task_id = subagent_async.register_background_subtask(context, child)
    task = subagent_async._SESSION_TASKS[session.session_id][task_id]
    with pytest.raises(SessionStorageError, match="launch storage"):
        await subagent_async.wait_for_background_launch(session.session_id, task_id)
    await task
    assert actions == []
    assert context.background_tasks == {}
    assert load_state(session.openai_session.session_folder, session.session_id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["completed", "failed", "cancelled"])
async def test_terminal_record_survives_live_task_cleanup(baseline, status):
    session = baseline.session()
    context = baseline.context(session)
    gate = asyncio.Event()

    async def child():
        await gate.wait()
        if status == "failed":
            raise RuntimeError("synthetic failure")
        return "done"

    task_id = subagent_async.register_background_subtask(context, child)
    task = subagent_async._SESSION_TASKS[session.session_id][task_id]
    await subagent_async.wait_for_background_launch(session.session_id, task_id)
    if status == "cancelled":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        gate.set()
        await task
    await asyncio.sleep(0)
    assert not subagent_async.has_pending_background_subtasks(session.session_id)
    state = load_state(session.openai_session.session_folder, session.session_id)
    assert state["background_tasks"][task_id]["result_status"] == status
    assert state["background_tasks"][task_id]["notification_status"] == "pending"
    assert any(task_id in note for note in state["pending_notifications"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("manual", [False, True])
@pytest.mark.parametrize("agent_id", [None, "sa_test"])
async def test_launch_message_is_rebuilt_without_raw_history(baseline, monkeypatch, stream, manual, agent_id):
    session, history, completion = configure_compaction(baseline, monkeypatch)
    store = session.openai_session
    await store.add_items(history)
    await store.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(session)
    tasks.record_launch(context, "synthetic-task", "Observe background work", agent_id)
    assert "synthetic-task" not in str(history)
    if manual:
        monkeypatch.setattr(SiadaRunner, "find_session_context", lambda _: context)
        monkeypatch.setattr(SiadaRunner, "_agent_cache", {session.siada_config.agent_name: Agent(name="cached", instructions="# Test")})
        io = MagicMock()
        SlashCommands(io=io).cmd_compact(session, "")
        assert not io.print_error.called
        session.siada_config.auto_compact = False
    model = baseline.model(session, [[baseline.text("continue")]])
    await run_default(baseline, session, model, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    source = state_sources(model.requests[0]["input"])["background_tasks"]
    record = source["content"]["items"][0]
    assert record["task_id"] == "synthetic-task"
    assert record.get("agent_id") == agent_id
    assert record["launch_message"] == tasks.launch_message("synthetic-task", agent_id)
    assert record["execution_state"] == "unverified"
    completion.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_resume_notice_and_old_launch_reach_first_request_and_next_compaction(baseline, monkeypatch, stream):
    original, history, _ = configure_compaction(baseline, monkeypatch)
    await original.openai_session.add_items(history)
    await original.openai_session.migrate_legacy_context(allow_history_only=True)
    old_context = baseline.context(original)
    tasks.record_launch(old_context, "prior-task", "Inspect prior work")
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    fresh.siada_config.llm_config = original.siada_config.llm_config
    notice = fresh.state.pending_session_resume_note
    context = baseline.context(fresh)
    await SiadaRunner._prepare_context_for_run(context, fresh)
    assert fresh.state.pending_session_resume_note is None
    assert "not recreate background sub-agents" in notice
    assert not subagent_async.has_pending_background_subtasks(fresh.session_id)
    model = baseline.model(fresh, [[baseline.text("resumed")]])
    await run_default(baseline, fresh, model, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    assert model.requests[0]["input"].count({"role": "system", "content": notice}) == 1
    sources = state_sources(model.requests[0]["input"])
    assert sources["session_resume"]["content"]["id"] == context.resume_event["id"]
    assert sources["background_tasks"]["content"]["items"][0]["execution_state"] == "not_restored_by_resume"
    assert context.hook_pending_contexts == []
    # Rebuilding after the notice's raw message is gone still retains the resume event.
    snapshot = recovery.append_runtime_snapshot([], context, instructions="# Test")
    assert "Session resume notice" not in str(snapshot)
    assert state_sources(snapshot)["session_resume"]["content"]["id"] == context.resume_event["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_resume_notice_failed_admission_retains_queue_and_blocks_model(baseline, monkeypatch, stream):
    original = baseline.session("original")
    await original.openai_session.migrate_legacy_context(allow_history_only=True)
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    context = baseline.context(fresh)
    await SiadaRunner._prepare_context_for_run(context, fresh)
    notice = context.hook_pending_contexts[0]
    store = fresh.openai_session
    append = store.append_context_items_sync

    def fail(items, **kwargs):
        if any(item.get("content") == notice for item in items):
            raise SessionStorageError("synthetic notice admission failure")
        return append(items, **kwargs)

    model = baseline.model(fresh, [[baseline.text("should not execute")]])
    monkeypatch.setattr(store, "append_context_items_sync", fail)
    with pytest.raises(SessionStorageError, match="notice admission"):
        await run_default(baseline, fresh, model, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    assert model.requests == []
    assert context.hook_pending_contexts == [notice]
    assert notice in load_state(store.session_folder, fresh.session_id)["pending_notifications"]
    monkeypatch.setattr(store, "append_context_items_sync", append)
    await run_default(baseline, fresh, model, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    assert context.hook_pending_contexts == []
    assert (await store.get_items()).count({"role": "system", "content": notice}) == 1


@pytest.mark.asyncio
async def test_old_context_cannot_overwrite_new_resume_event(baseline):
    original = baseline.session("original")
    context = baseline.context(original)
    tasks.record_launch(context, "old-task", "Old work")
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    with pytest.raises(SessionStorageError, match="earlier session resume"):
        save_context(context)
    with pytest.raises(SessionStorageError, match="earlier session resume"):
        tasks.record_result(context, "old-task", "completed", "old completion")
    state = load_state(fresh.openai_session.session_folder, fresh.session_id)
    assert state["background_tasks"]["old-task"]["result_status"] == "pending"


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_model_failure_after_resume_admission_does_not_duplicate_notice(baseline, stream):
    original = baseline.session("original")
    await original.openai_session.migrate_legacy_context(allow_history_only=True)
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    context = baseline.context(fresh)
    notice = fresh.state.pending_session_resume_note
    failed = baseline.model(fresh, [RuntimeError("synthetic model failure")])
    with pytest.raises(RuntimeError, match="model failure"):
        await run_default(baseline, fresh, failed, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    assert context.hook_pending_contexts == []
    model = baseline.model(fresh, [[baseline.text("retry")]])
    await run_default(baseline, fresh, model, stream=stream, input=[], context=context, hooks=SiadaRunHooks(processors=[]))
    assert model.requests[0]["input"].count({"role": "system", "content": notice}) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_result_outbox_survives_save_before_live_notification_and_delivery(baseline, stream):
    original = baseline.session("original")
    await original.openai_session.migrate_legacy_context(allow_history_only=True)
    context = baseline.context(original)
    tasks.record_launch(context, "outbox-task", "Observe work")
    note = "[Background sub-agent task outbox-task completed]\nsynthetic result"
    tasks.record_result(context, "outbox-task", "completed", note)
    assert context.hook_pending_contexts == []
    save_context(context)
    saved = load_state(original.openai_session.session_folder, original.session_id)
    assert saved["pending_notifications"] == [note]
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    restored = baseline.context(fresh)
    await SiadaRunner._prepare_context_for_run(restored, fresh)
    model = baseline.model(fresh, [[baseline.text("received")], [baseline.text("next")]])
    await run_default(baseline, fresh, model, stream=stream, input=[], context=restored, hooks=SiadaRunHooks(processors=[]))
    saved = load_state(fresh.openai_session.session_folder, fresh.session_id)
    assert saved["background_tasks"]["outbox-task"]["notification_status"] == "delivered"
    assert saved["pending_notifications"] == []
    assert restored.hook_pending_contexts == []
    assert "background_tasks" not in state_sources(recovery.append_runtime_snapshot([], restored, instructions="# Test"))
    # A producer delayed until after admission cannot resurrect its queue entry.
    from siada.services.session_runtime_state import stage_notification

    stage_notification(restored, note)
    assert restored.hook_pending_contexts == []
    await run_default(baseline, fresh, model, stream=stream, input=[], context=restored, hooks=SiadaRunHooks(processors=[]))
    assert model.requests[1]["input"].count({"role": "system", "content": note}) == 1


@pytest.mark.asyncio
async def test_cancel_before_launch_releases_owner_without_executing_child(baseline):
    session = baseline.session()
    context = baseline.context(session)
    actions = []
    releases = []

    async def child():
        actions.append("execute")
        return "done"

    task_id = subagent_async.register_background_subtask(context, child, on_launch_failure=lambda: releases.append("release"))
    task = subagent_async._SESSION_TASKS[session.session_id][task_id]
    ready = subagent_async._SESSION_LAUNCHES[session.session_id][task_id]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0)
    assert isinstance(ready.result(), asyncio.CancelledError)
    assert releases == ["release"]
    assert actions == []


@pytest.mark.asyncio
async def test_cancel_during_launch_write_waits_for_storage_and_records_cancellation(baseline, monkeypatch):
    import threading

    session = baseline.session()
    context = baseline.context(session)
    writing = threading.Event()
    release = threading.Event()
    actions = []
    write_json = tasks.write_json

    def blocked_write(*args):
        writing.set()
        assert release.wait(timeout=5)
        return write_json(*args)

    async def child():
        actions.append("execute")
        return "done"

    monkeypatch.setattr(tasks, "write_json", blocked_write)
    task_id = subagent_async.register_background_subtask(context, child)
    task = subagent_async._SESSION_TASKS[session.session_id][task_id]
    ready = subagent_async._SESSION_LAUNCHES[session.session_id][task_id]
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        task.cancel()
        release.set()
        await task
        assert isinstance(ready.result(), asyncio.CancelledError)
        assert actions == []
        saved = load_state(session.openai_session.session_folder, session.session_id)
        assert saved["background_tasks"][task_id]["result_status"] == "cancelled"
    finally:
        release.set()
        await subagent_async.shutdown_session_background_subtasks(session.session_id, timeout=2)


@pytest.mark.asyncio
async def test_resume_staging_failure_retains_notice_for_retry(baseline, monkeypatch):
    import siada.services.session_runtime_state as runtime

    original = baseline.session("original")
    fresh = baseline.session("fresh")
    load_and_restore(original, fresh)
    context = baseline.context(fresh)
    note = fresh.state.pending_session_resume_note
    save = runtime.save_context

    def fail(*args):
        raise SessionStorageError("synthetic resume staging failure")

    monkeypatch.setattr(runtime, "save_context", fail)
    with pytest.raises(SessionStorageError, match="resume staging"):
        await SiadaRunner._prepare_context_for_run(context, fresh)
    assert fresh.state.pending_session_resume_note == note
    assert context.hook_pending_contexts == [note]
    monkeypatch.setattr(runtime, "save_context", save)
    await SiadaRunner._prepare_context_for_run(context, fresh)
    assert context.hook_pending_contexts == [note]
    assert fresh.state.pending_session_resume_note is None
