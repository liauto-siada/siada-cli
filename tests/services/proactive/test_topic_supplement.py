"""Topic feedback uses real scheduling, SQLite and native file updates."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from siada.services.proactive.models import ProactiveError
from siada.services.proactive.interactive_pages import InteractivePages
from siada.services.proactive.business_services.topics import TopicService, TopicSupplement
from tests.services.proactive.test_production import content, engine, ready, settled
from tests.services.proactive.production_helpers import write_native_file


def supplement(current, text="澄清结论"):
    return TopicSupplement(content=text, expected_updated_at=current["topic"]["updated_at"],
                           expected_content_hash=current["contentHash"])


@pytest.mark.asyncio
@pytest.mark.parametrize("change_content", [False, True])
async def test_original_feedback_reaches_page_agents_even_without_topic_changes(engine, change_content):
    store = engine.storage
    topic = store.create("topics", {"name": "阅读"})
    store.publish_file("topics", topic["id"], "content", "# 阅读\n\n原有结论")
    current = TopicService(store).content(topic["id"])
    feedback = "  增加展开按钮。\n" + ("同时澄清主题结论。\n" if change_content else "")
    started, release = asyncio.Event(), asyncio.Event()
    engine.memory_agent = AsyncMock(return_value="No relevant history.")

    async def topic_agent(task, snapshot, database):
        assert task["trigger_content"]["feedback"] == feedback
        assert "Page presentation and interaction requirements do not belong" in task["instructions"]
        if change_content:
            write_native_file(store.root, current["topic"]["content_path"], "# 阅读\n\n澄清后的结论")
        started.set()
        await release.wait()

    async def page_code(workspace, data):
        write_native_file(store.root, workspace / "index.html",
                          "<html><head></head><body><button>展开</button></body></html>")

    decision = AsyncMock(return_value={"should_update": True, "reason": "Requested interaction."})
    generator = AsyncMock(side_effect=page_code)
    manager = InteractivePages(engine.runtime, decision=decision, generator=generator)
    await engine.runtime.call(manager.initialize)
    await manager.refresh()
    old_version = manager.state[f"topic:{topic['id']}"]["version"]
    decision.reset_mock()
    generator.reset_mock()
    engine.agent = topic_agent
    manager.start()
    try:
        receipt = await engine.submit_topic_supplement(topic["id"], supplement(current, feedback))
        await asyncio.wait_for(started.wait(), 3)
        await manager.refresh()
        decision.assert_not_awaited()
        release.set()
        runs = await settled(engine, [receipt["run_id"]])
        assert runs[0]["status"] == "succeeded", runs
        async with asyncio.timeout(3):
            while manager.state[f"topic:{topic['id']}"]["version"] == old_version:
                await asyncio.sleep(0.01)
            while manager.state[f"topic:{topic['id']}"].get("supplements"):
                await asyncio.sleep(0.01)
        decision.assert_awaited_once()
        generator.assert_awaited_once()
        expected = [{"run_id": receipt["run_id"], "content": feedback}]
        for data in (decision.await_args.args[0], generator.await_args.args[1]):
            assert data["trigger_reason"] == "topic_supplement"
            assert data["supplements"] == expected
        saved = TopicService(store).content(topic["id"])["content"]
        assert saved == ("# 阅读\n\n澄清后的结论" if change_content else current["content"])
        assert generator.await_args.args[1]["application"]["content"] == saved
        assert "previous_html" in generator.await_args.args[1]
        if change_content:
            assert generator.await_args.args[1]["previous_application"]["content"] == current["content"]
        assert not store._page_supplements
        await manager.refresh()
        decision.assert_awaited_once()
    finally:
        release.set()
        await manager.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("trigger", ["record", "supplement"])
@pytest.mark.parametrize("changed", [True, False])
@pytest.mark.parametrize("register_path", [True, False])
async def test_native_topic_content_update_advances_recent_order(
    engine, monkeypatch, trigger, changed, register_path,
):
    from siada.services.proactive import storage as storage_module

    store = engine.storage
    monkeypatch.setattr(storage_module, "now", lambda: "2026-01-01 10:00:00")
    entry = ready(engine, "Synthetic source")
    topic = store.create("topics", {"name": "Original"})
    path = store.root / "topics/Original.md"
    write_native_file(store.root, path, "# Original")
    store.update("topics", topic["id"], {"content_path": str(path)})
    monkeypatch.setattr(storage_module, "now", lambda: "2026-01-02 10:00:00")
    other = store.create("topics", {"name": "Another"})
    other = store.update("topics", other["id"], {"name": "More recent"})
    topics = TopicService(store)
    before = topics.detail(topic["id"])
    assert topics.listing()["items"][0]["id"] == other["id"]
    monkeypatch.setattr(storage_module, "now", lambda: "2026-01-03 10:00:00")
    engine.memory_agent = AsyncMock(return_value="No relevant history.")

    async def agent(task, snapshot, database):
        if task["application_type"] != "topic":
            return
        write_native_file(store.root, path, "# Changed" if changed else "# Original")
        if register_path:
            await database({"operation": "update", "table": "topics", "id": topic["id"],
                            "values": {"content_path": str(path)}})

    engine.agent = agent
    if trigger == "supplement":
        receipt = await engine.submit_topic_supplement(topic["id"], supplement(topics.content(topic["id"])))
        ids = [receipt["run_id"]]
    else:
        ids = await engine.trigger("record_persisted", content([entry]))
    runs = await settled(engine, ids)
    assert all(run["status"] == "succeeded" for run in runs), runs
    saved = topics.detail(topic["id"])
    assert [source["id"] for source in saved["entries"]] == (
        [entry["id"]] if trigger == "record" and changed else []
    )
    assert saved["updated_at"] == ("2026-01-03 10:00:00" if changed else before["updated_at"])
    assert saved["content_path"] == before["content_path"]
    assert saved["create_time"] == before["create_time"]
    assert topics.listing()["items"][0]["id"] == (topic["id"] if changed else other["id"])
    assert topics.detail(other["id"])["updated_at"] == "2026-01-02 10:00:00"
    assert topics.content(topic["id"])["content"] == ("# Changed" if changed else "# Original")


@pytest.mark.asyncio
async def test_topic_update_time_commit_failure_is_not_reported_as_success(engine, monkeypatch):
    from siada.services.proactive import storage as storage_module

    store = engine.storage
    topic = store.create("topics", {"name": "Original"})
    monkeypatch.setattr(storage_module, "now", lambda: "2026-01-01 10:00:00")
    store.publish_file("topics", topic["id"], "content", "# Original")
    topics = TopicService(store)
    current = topics.content(topic["id"])
    monkeypatch.setattr(storage_module, "now", lambda: "2026-01-02 10:00:00")
    original_commit = store._commit

    def fail_timestamp_commit(db):
        row = db.execute("SELECT updated_at FROM topics WHERE id=?", (topic["id"],)).fetchone()
        if row["updated_at"] == "2026-01-02 10:00:00":
            raise RuntimeError("Synthetic timestamp commit failure")
        original_commit(db)

    monkeypatch.setattr(store, "_commit", fail_timestamp_commit)
    engine.memory_agent = AsyncMock(return_value="No relevant history.")

    async def agent(task, snapshot, database):
        path = current["topic"]["content_path"]
        write_native_file(store.root, path, "# Changed")
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"content_path": path}})

    engine.agent = agent
    receipt = await engine.submit_topic_supplement(topic["id"], supplement(current))
    runs = await settled(engine, [receipt["run_id"]])
    assert runs[0]["status"] == "failed", runs
    assert topics.detail(topic["id"])["updated_at"] == current["topic"]["updated_at"]
    assert topics.content(topic["id"])["content"] == "# Changed"
    assert not store._page_supplements


@pytest.mark.asyncio
async def test_feedback_updates_only_current_topic_without_recording(engine):
    store = engine.storage
    entry = ready(engine, "已有阅读记录")
    topic = store.create("topics", {"name": "阅读"})
    other = store.create("topics", {"name": "另一个主题"})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    store.publish_file("topics", topic["id"], "content", "原有结论")
    topics = TopicService(store)
    before = {table: store.list(table) for table in ("entries", "goals", "reviews", "application_entry_relations")}
    engine.memory_agent = AsyncMock(return_value="No relevant history.")
    engine.goals.journal.create = AsyncMock(side_effect=AssertionError("Feedback is not a note"))
    calls = []

    async def agent(task, snapshot, database):
        calls.append(task)
        assert task["trigger_content"] == {"type": "topic_feedback", "content": [], "feedback": "澄清结论"}
        assert [t["id"] for t in snapshot["topics"]] == [topic["id"]]
        assert snapshot["entries"] == [entry]
        with pytest.raises(ProactiveError, match="只能更新当前主题"):
            await database({"operation": "update", "table": "topics", "id": other["id"],
                            "values": {"name": "误改"}})
        with pytest.raises(ProactiveError, match="只能更新当前主题"):
            await database({"operation": "insert", "table": "goals", "values": {}})
        current = await database({"operation": "get", "table": "topics", "id": topic["id"]})
        path = current["file_paths"]["content_path"]
        write_native_file(store.root, path, "# 阅读\n\n澄清后的结论。")
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"content_path": path}})

    engine.agent = agent
    receipt = await engine.submit_topic_supplement(topic["id"], supplement(topics.content(topic["id"])))
    runs = await settled(engine, [receipt["run_id"]])
    assert runs[0]["status"] == "succeeded", runs
    assert len(calls) == 1
    assert topics.content(topic["id"])["content"] == "# 阅读\n\n澄清后的结论。"
    for table, rows in before.items():
        assert store.list(table) == rows
    assert topics.detail(topic["id"])["entryCount"] == 1
    engine.goals.journal.create.assert_not_called()


@pytest.mark.asyncio
async def test_conflict_empty_feedback_and_queued_submissions(engine):
    topic = engine.storage.create("topics", {"name": "阅读"})
    topics = TopicService(engine.storage)
    current = topics.content(topic["id"])
    engine.storage.publish_file("topics", topic["id"], "content", "最新内容")
    with pytest.raises(ProactiveError, match="主题已更新"):
        await engine.submit_topic_supplement(topic["id"], supplement(current))
    current = topics.content(topic["id"])
    with pytest.raises(ProactiveError, match="不能为空"):
        await engine.submit_topic_supplement(topic["id"], supplement(current, "   "))
    started, release = asyncio.Event(), asyncio.Event()
    engine.memory_agent = AsyncMock(return_value="No relevant history.")

    calls = []

    async def agent(task, snapshot, database):
        calls.append(task["trigger_content"]["feedback"])
        row = await database({"operation": "get", "table": "topics", "id": topic["id"]})
        path = row["file_paths"]["content_path"]
        text = engine.storage.read_file("topics", topic["id"], "content")
        write_native_file(engine.storage.root, path, text + "\n" + calls[-1])
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"content_path": path}})
        started.set()
        await release.wait()

    engine.agent = agent
    receipt = await engine.submit_topic_supplement(topic["id"], supplement(current))
    await asyncio.wait_for(started.wait(), 3)
    assert topics.content(topic["id"])["contentHash"] != current["contentHash"]
    queued = await engine.submit_topic_supplement(topic["id"], supplement(current, "第二条意见"))
    assert [item["status"] for item in engine.topic_supplement_runs(topic["id"])] == ["running", "queued"]
    release.set()
    runs = await settled(engine, [receipt["run_id"], queued["run_id"]])
    assert all(run["status"] == "succeeded" for run in runs)
    assert calls == ["澄清结论", "第二条意见"]
    assert topics.content(topic["id"])["content"] == "最新内容\n澄清结论\n第二条意见"


@pytest.mark.asyncio
async def test_failed_supplement_does_not_block_later_queued_feedback(engine):
    topic = engine.storage.create("topics", {"name": "阅读"})
    engine.storage.publish_file("topics", topic["id"], "content", "原文")
    current = TopicService(engine.storage).content(topic["id"])
    engine.memory_agent = AsyncMock(return_value="No history.")
    started, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def agent(task, snapshot, database):
        feedback = task["trigger_content"]["feedback"]
        calls.append(feedback)
        if feedback == "第一条":
            started.set()
            await release.wait()
            raise ProactiveError("topic_conflict", "Synthetic conflict", 409)
        row = await database({"operation": "get", "table": "topics", "id": topic["id"]})
        path = row["file_paths"]["content_path"]
        write_native_file(engine.storage.root, path, "原文\n第二条已应用")
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"content_path": path}})

    engine.agent = agent
    first = await engine.submit_topic_supplement(topic["id"], supplement(current, "第一条"))
    await asyncio.wait_for(started.wait(), 3)
    second = await engine.submit_topic_supplement(topic["id"], supplement(current, "第二条"))
    release.set()
    runs = await settled(engine, [first["run_id"], second["run_id"]])
    assert [run["status"] for run in runs] == ["failed", "succeeded"]
    assert calls == ["第一条", "第二条"]
    assert TopicService(engine.storage).content(topic["id"])["content"] == "原文\n第二条已应用"