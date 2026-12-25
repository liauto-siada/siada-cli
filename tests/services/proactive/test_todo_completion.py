"""Real SQLite completion commands with deterministic model decisions."""

import asyncio
from datetime import datetime, timedelta

import pytest
from unittest.mock import AsyncMock

from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.journal import JournalService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.todo_completion import CompletedRun, TodoCompletionService


@pytest.fixture(autouse=True)
def no_configured_decision_model(monkeypatch):
    from siada.services.proactive import todo_completion as module
    monkeypatch.setattr(module, "get_conf_section", lambda section: {})


def completed_run(**changes):
    return CompletedRun.model_validate({
        "run_id": "run-synthetic", "session_id": "session-synthetic",
        "workspace": "/synthetic/workspace", "user_request": "实现草稿保存功能",
        "final_reply": "已实现草稿保存，验证通过。",
        "evidence": [{"id": "check", "tool": "run_cmd", "arguments": '{"command":"test"}',
                      "result": "Draft save regression: 3 passed", "truncated": False}],
        **changes,
    })


async def setup(tmp_path, agent, *, decision_agent=None):
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    journal = JournalService(runtime)
    goals = GoalService(runtime.storage, journal)
    service = TodoCompletionService(runtime, goals, agent=agent, decision_agent=decision_agent)
    service.start()
    return runtime, goals, service


async def add_todos(runtime, goals, titles=("Save draft", "Review draft"), *,
                    content="Implementation and regression required"):
    def create():
        store = runtime.storage
        goal = store.create("goals", {"title": "Publish article", "content": "Write and verify", "lifecycle": "active"})
        for title in titles:
            goal = store.get("goals", goal["id"])
            store.create("goal_progress", {"parent_id": goal["id"], "progress_type": "todo",
                                          "title": title, "content": content},
                         expected_versions={("goals", goal["id"]): goal["row_version"]})
        return goals.detail(goal["id"])
    return await runtime.call(create)


def proposal(snapshot, *, all_todos=False):
    todos = snapshot["todos"] if all_todos else snapshot["todos"][:1]
    return {"completions": [{"todo_id": todo["id"], "reason": "Draft save behavior and regression passed",
                             "evidence_ids": ["check"]} for todo in todos]}


@pytest.mark.asyncio
@pytest.mark.parametrize("config", [{}, {"enabled": False}, {"enabled": "true"}])
async def test_unconfigured_or_disabled_screening_skips_decision_request(monkeypatch, config):
    from siada.services.proactive import todo_completion as module
    decision = AsyncMock()
    monkeypatch.setattr(module, "get_conf_section", lambda section: config)
    monkeypatch.setattr(module, "decision_completion", decision)
    assert await module.screen_todo_completions({"todos": [{"id": 1}]}) is None
    decision.assert_not_awaited()


@pytest.mark.asyncio
async def test_screening_uses_native_questions_and_recall_threshold(monkeypatch):
    from siada.services.proactive import todo_completion as module
    from siada.services.proactive.journal_prompts import JOURNAL_TASK_PREFIX
    snapshot = {"run": completed_run().model_dump(), "todos": [{"id": 1}, {"id": 2}, {"id": 3}]}
    decision = AsyncMock(return_value={
        "todo_1": {"noul": 0.299}, "todo_2": {"noul": 0.3}, "todo_3": {"noul": 0.9},
    })
    monkeypatch.setattr(module, "get_conf_section", lambda section: {"enabled": True})
    monkeypatch.setattr(module, "decision_completion", decision)
    assert await module.screen_todo_completions(snapshot) == [2, 3]
    state, questions = decision.call_args.args
    assert state == snapshot
    assert list(questions) == ["todo_1", "todo_2", "todo_3"]
    for todo_id, question in zip((1, 2, 3), questions.values()):
        assert question["type"] == "noul"
        assert question["instructions"].startswith(JOURNAL_TASK_PREFIX)
        assert question["instructions"].count(JOURNAL_TASK_PREFIX) == 1
        assert f"todo {todo_id}" in question["instructions"]
        assert set(question["criteria"]) == {"true", "false"}


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_screening_empty_skips_general_model_and_unavailable_falls_back(tmp_path, monkeypatch, available):
    from siada.services.proactive import todo_completion as module
    monkeypatch.setattr(module, "get_conf_section", lambda section: {"enabled": True})
    async def decide(snapshot, questions):
        return {key: {"noul": 0.0} for key in questions} if available else None
    decision = AsyncMock(side_effect=decide)
    monkeypatch.setattr(module, "decision_completion", decision)
    general = AsyncMock(side_effect=lambda snapshot, work_dir: proposal(snapshot))
    runtime, goals, service = await setup(tmp_path, general)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        decision.assert_awaited_once()
        assert general.await_count == (0 if available else 1)
        assert service.status("run-synthetic")["status"] == "completed"
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert saved["todos"][0]["status"] == ("todo" if available else "done")
        assert await runtime.call(runtime.storage.list, "entries") == []
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_general_model_independently_rejects_false_positive_screening(tmp_path):
    async def screen(snapshot):
        return [todo["id"] for todo in snapshot["todos"][:2]]
    snapshots = []
    async def general(snapshot, work_dir):
        snapshots.append(snapshot)
        return proposal(snapshot)
    runtime, goals, service = await setup(tmp_path, general, decision_agent=screen)
    try:
        detail = await add_todos(runtime, goals, titles=["Done", "Incomplete", "Unrelated"])
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert len(snapshots) == 1
        assert [todo["title"] for todo in snapshots[0]["todos"]] == ["Done", "Incomplete"]
        assert set(snapshots[0]) == {"run", "todos"}
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert [todo["status"] for todo in saved["todos"]] == ["done", "todo", "todo"]
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_general_output_cannot_complete_screened_out_todo(tmp_path):
    rejected_id = None
    async def screen(snapshot):
        nonlocal rejected_id
        rejected_id = snapshot["todos"][1]["id"]
        return [snapshot["todos"][0]["id"]]
    async def general(snapshot, work_dir):
        return {"completions": [{"todo_id": rejected_id, "reason": "Invented match", "evidence_ids": ["check"]}]}
    runtime, goals, service = await setup(tmp_path, general, decision_agent=screen)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-synthetic")["status"] == "failed"
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == detail
        assert await runtime.call(runtime.storage.list, "entries") == []
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_empty_first_screening_batch_does_not_skip_later_batch(tmp_path):
    batches = []
    async def screen(snapshot):
        batches.append(len(snapshot["todos"]))
        return [] if len(batches) == 1 else [snapshot["todos"][0]["id"]]
    general = AsyncMock(side_effect=lambda snapshot, work_dir: proposal(snapshot))
    runtime, goals, service = await setup(tmp_path, general, decision_agent=screen)
    try:
        detail = await add_todos(runtime, goals, titles=[f"Todo {i}" for i in range(101)])
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 10)
        assert batches == [100, 1]
        general.assert_awaited_once()
        assert service.status("run-synthetic")["completed_ids"] == [detail["todos"][-1]["id"]]
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_only_unfinished_todos_updated_in_last_14_days_reach_model(tmp_path, monkeypatch):
    from siada.services.proactive import todo_completion as module
    current_time = datetime(2026, 11, 19, 15, 30, 0)
    class FixedClock(datetime):
        @classmethod
        def now(cls):
            return current_time
    monkeypatch.setattr(module, "datetime", FixedClock)
    snapshots = []
    async def judge(snapshot, work_dir):
        snapshots.append(snapshot)
        return proposal(snapshot, all_todos=True)
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals, titles=[
            "Just updated", "At cutoff", "Before cutoff", "Future timestamp", "Recent but done",
        ])
        todos = detail["todos"]
        timestamps = [
            current_time,
            current_time - timedelta(days=14),
            current_time - timedelta(days=14, seconds=1),
            current_time + timedelta(seconds=1),
            current_time - timedelta(days=1),
        ]
        def set_dates():
            with runtime.storage.transaction() as db:
                for todo, timestamp in zip(todos, timestamps):
                    db.write("UPDATE goal_progress SET updated_at=? WHERE id=?",
                             (timestamp.strftime("%Y-%m-%d %H:%M:%S"), todo["id"]))
                db.write("UPDATE goal_progress SET status='done',completed_at=? WHERE id=?",
                           (timestamps[-1].strftime("%Y-%m-%d %H:%M:%S"), todos[-1]["id"]))
                # An old goal must not exclude recently updated child todos.
                db.write("UPDATE goals SET updated_at=? WHERE id=?",
                           ((current_time - timedelta(days=60)).strftime("%Y-%m-%d %H:%M:%S"),
                            detail["goal"]["id"]))
        await runtime.call(set_dates)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert len(snapshots) == 1
        expected_ids = [todo["id"] for todo in todos[:2]]
        assert [todo["id"] for todo in snapshots[0]["todos"]] == expected_ids
        assert service.status("run-synthetic")["completed_ids"] == expected_ids
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert [todo["status"] for todo in saved["todos"]] == ["done", "done", "todo", "todo", "done"]
        assert all(not todo["relations"] for todo in saved["todos"][2:])
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_old_todos_skip_model_call(tmp_path):
    async def judge(snapshot, work_dir):
        pytest.fail("Old todos must not trigger a model request")
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        def make_old():
            with runtime.storage.transaction() as db:
                db.write("UPDATE goal_progress SET updated_at=?",
                           ((datetime.now() - timedelta(days=15)).strftime("%Y-%m-%d %H:%M:%S"),))
        await runtime.call(make_old)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-synthetic")["status"] == "completed"
        assert service.status("run-synthetic")["completed_ids"] == []
        assert await runtime.call(runtime.storage.list, "entries") == []
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert all(todo["status"] == "todo" for todo in saved["todos"])
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_completes_multiple_todos_without_creating_entries_and_is_idempotent(tmp_path):
    snapshots = []
    async def judge(snapshot, work_dir):
        snapshots.append(snapshot)
        return proposal(snapshot, all_todos=True)
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        run = completed_run()
        assert service.submit(run)["status"] == "queued"
        await asyncio.wait_for(service._queue.join(), 5)
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert saved["goal"]["lifecycle"] == "completed"
        assert [todo["status"] for todo in saved["todos"]] == ["done", "done"]
        assert all(todo["completed_at"] for todo in saved["todos"])
        for todo in saved["todos"]:
            assert todo["relations"] == []
        assert snapshots[0]["todos"][0]["goal_title"] == "Publish article"
        assert snapshots[0]["todos"][0]["content"] == "Implementation and regression required"
        assert service.submit(run)["completed_ids"] == [todo["id"] for todo in saved["todos"]]
        assert len(snapshots) == 1
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == saved
        assert await runtime.call(runtime.storage.list, "entries") == []
        # A new worker process replay also cannot duplicate an already completed item.
        replay = TodoCompletionService(runtime, goals, agent=judge)
        replay.start()
        try:
            replay.submit(run)
            await asyncio.wait_for(replay._queue.join(), 5)
            assert len(snapshots) == 1
            assert await runtime.call(runtime.storage.list, "entries") == []
            assert await runtime.call(goals.detail, detail["goal"]["id"]) == saved
        finally:
            await replay.close()
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_all_candidates_are_checked_across_batches_and_own_versions_advance(tmp_path):
    batches = []
    async def judge(snapshot, work_dir):
        batches.append([todo["id"] for todo in snapshot["todos"]])
        return proposal(snapshot, all_todos=True)
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals, titles=[f"Todo {i}" for i in range(101)])
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 10)
        assert [len(batch) for batch in batches] == [100, 1]
        assert service.status("run-synthetic")["completed_ids"] == [todo["id"] for todo in detail["todos"]]
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert saved["goal"]["lifecycle"] == "completed"
        assert all(todo["status"] == "done" for todo in saved["todos"])
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_commit_failure_rolls_back_status_then_worker_continues(tmp_path):
    async def judge(snapshot, work_dir):
        return proposal(snapshot)
    runtime, goals, service = await setup(tmp_path, judge)
    original = runtime.storage._commit
    try:
        detail = await add_todos(runtime, goals)
        def fail(db):
            if db.execute("SELECT count(*) FROM goal_progress WHERE status='done'").fetchone()[0]:
                raise OSError("synthetic commit failure")
            original(db)
        runtime.storage._commit = fail
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-synthetic")["status"] == "failed"
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == detail
        assert await runtime.call(runtime.storage.list, "entries") == []
        runtime.storage._commit = original
        service.submit(completed_run(run_id="run-next"))
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-next")["completed_ids"] == [detail["todos"][0]["id"]]
    finally:
        runtime.storage._commit = original
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["Delivered paragraph.", "文" * 16000])
async def test_final_text_deliverable_completes_without_creating_entries(tmp_path, reply):
    async def judge(snapshot, work_dir):
        assert snapshot["run"]["evidence"] == []
        return {"completions": [{"todo_id": snapshot["todos"][0]["id"],
                                 "reason": "Requested paragraph was delivered in the final reply",
                                 "evidence_ids": ["final_reply"]}]}
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals, titles=["Write a paragraph"],
                                 content="Deliver a paragraph in the final reply")
        service.submit(completed_run(user_request="Write a paragraph", final_reply=reply,
                                     evidence=[]))
        await asyncio.wait_for(service._queue.join(), 5)
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        assert saved["todos"][0]["status"] == "done"
        assert saved["todos"][0]["completed_at"]
        assert saved["goal"]["lifecycle"] == "completed"
        assert saved["todos"][0]["relations"] == []
        assert await runtime.call(runtime.storage.list, "entries") == []
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("reply", ["方案建议：增加保存接口", "部分实现，回归失败", "今天查看了其他项目"])
async def test_insufficient_or_unrelated_decision_leaves_state_unchanged(tmp_path, reply):
    async def judge(snapshot, work_dir):
        assert snapshot["run"]["final_reply"] == reply
        return {"completions": []}
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run(final_reply=reply))
        await asyncio.wait_for(service._queue.join(), 5)
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == detail
        assert await runtime.call(runtime.storage.list, "entries") == []
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", ["todo", "goal", "delete", "complete"])
async def test_concurrent_edit_is_not_overwritten(tmp_path, edit):
    runtime = None
    async def judge(snapshot, work_dir):
        todo = snapshot["todos"][0]
        if edit == "todo":
            await runtime.call(runtime.storage.update, "goal_progress", todo["id"], {"title": "New requirement"},
                               expected_row_version=todo["row_version"],
                               expected_versions={("goals", todo["parent_id"]): todo["goal_version"]})
        elif edit == "goal":
            await runtime.call(runtime.storage.update, "goals", todo["parent_id"], {"title": "New goal"},
                               expected_row_version=todo["goal_version"])
        elif edit == "delete":
            await runtime.call(runtime.storage.delete, "goal_progress", todo["id"],
                               expected_row_version=todo["row_version"],
                               expected_versions={("goals", todo["parent_id"]): todo["goal_version"]})
        else:
            await runtime.call(runtime.storage.update, "goal_progress", todo["id"], {"status": "done"},
                               expected_row_version=todo["row_version"],
                               expected_versions={("goals", todo["parent_id"]): todo["goal_version"]})
        return proposal(snapshot)
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-synthetic")["completed_ids"] == []
        assert await runtime.call(runtime.storage.list, "entries") == []
        saved = await runtime.call(goals.detail, detail["goal"]["id"])
        if edit == "todo":
            assert saved["todos"][0]["title"] == "New requirement"
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["unknown_todo", "unknown_evidence", "duplicate", "blank_reason"])
async def test_invalid_model_output_cannot_write(tmp_path, invalid):
    async def judge(snapshot, work_dir):
        result = proposal(snapshot)
        if invalid == "unknown_todo":
            result["completions"][0]["todo_id"] = 999
        elif invalid == "unknown_evidence":
            result["completions"][0]["evidence_ids"] = ["invented"]
        elif invalid == "duplicate":
            result["completions"] *= 2
        else:
            result["completions"][0]["reason"] = " "
        return result
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run())
        await asyncio.wait_for(service._queue.join(), 5)
        assert service.status("run-synthetic")["status"] == "failed"
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == detail
        assert await runtime.call(runtime.storage.list, "entries") == []
    finally:
        await service.close()
        await runtime.close()


@pytest.mark.asyncio
async def test_background_queue_does_not_wait_for_model_and_shutdown_cancels(tmp_path):
    entered, release = asyncio.Event(), asyncio.Event()
    async def judge(snapshot, work_dir):
        entered.set()
        await release.wait()
        return proposal(snapshot)
    runtime, goals, service = await setup(tmp_path, judge)
    try:
        detail = await add_todos(runtime, goals)
        service.submit(completed_run())
        await asyncio.wait_for(entered.wait(), 5)
        with pytest.raises(ProactiveError, match="同一运行"):
            service.submit(completed_run(final_reply="Different reply"))
        assert service.status("run-synthetic")["status"] == "running"
        await service.close()
        assert service.status("run-synthetic")["status"] == "interrupted"
        assert await runtime.call(goals.detail, detail["goal"]["id"]) == detail
        with pytest.raises(ProactiveError):
            service.submit(completed_run(run_id="run-new"))
    finally:
        release.set()
        await service.close()
        await runtime.close()