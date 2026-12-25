"""Exercise real scheduling, SQLite, native file editing and HTTP with deterministic agents."""

import asyncio
import json
import logging
import sqlite3
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio

from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.journal import JournalService, CreateNote, Answer, message
from siada.services.proactive.journal_prompts import production_input
from siada.services.proactive.models import ProactiveError, encode
from siada.services.proactive.production import (
    ProductionEngine, TopicStrategy, GoalStrategy, ReviewStrategy, Trigger,
)
from siada.services.proactive.reviews import DailyReviewGenerate
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.topics import TopicService, TopicCreate, TopicLink
from siada.services.proactive.files import durable_write
from tests.services.proactive.legacy_runtime import seed_legacy_runtime, sqlite_fixture
from tests.services.proactive.production_helpers import save_topic, save_review, write_native_file


@pytest_asyncio.fixture
async def engine(tmp_path):
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    journal = JournalService(runtime)
    engine = ProductionEngine(runtime, GoalService(runtime.storage, journal))
    runtime.start()
    try:
        yield engine
    finally:
        await engine.close()
        await journal.close()
        await runtime.close()


def ready(engine, content):
    entry = engine.storage.create("entries", {"content": content, "tags": []})
    mark_finalized(engine.storage, entry)
    return entry


def mark_finalized(store, entry):
    """Seed a completed recording through the real request/run storage boundary."""
    receipt = store.submit(f"fixture-entry-{entry['id']}", "fixture_recording", {}, lambda tx: {},
                           run_kind="recording", scope=f"fixture-entry-{entry['id']}", run_input={
                               "phase": "tags", "needsQuestion": False, "sessionId": None,
                               "sourceIds": [entry["id"]], "sourceContents": [entry["content"]],
                               "messages": [message("user", entry["content"], 1)],
                               "entryMetadata": {key: entry[key] for key in
                                                 ("important", "important_meaning", "occurred_time")},
                           })
    store.claim_run(receipt["runId"])
    store.complete_run(receipt["runId"], 1, {"entry": entry, "sourceIds": [], "snapshotPath": None})


def content(entries):
    return {"type": "user_note", "content": [
        {key: entry[key] for key in ("id", "record_type", "content", "tags")} for entry in entries]}


async def settled(engine, ids):
    async with asyncio.timeout(5):
        while True:
            runs = [engine.run(run_id) if run_id.startswith("production-") else
                    await engine.runtime.call(engine.storage.run, run_id) for run_id in ids]
            if all(r["status"] in {"succeeded", "failed", "interrupted"} for r in runs):
                return runs
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_non_actionable_note_runs_goal_check_before_saving_topic(engine):
    entries = [ready(engine, "先逐段复述阅读笔记。"), ready(engine, "后来用问题串联阅读笔记。")]
    calls = []
    async def agent(task, snapshot, read):
        calls.append(task["strategy"])
        assert {e["id"] for e in snapshot["entries"]} == {e["id"] for e in entries}
        assert await read({"operation": "query", "sql": "SELECT * FROM entries WHERE content LIKE ?",
                           "parameters": ["%问题%"]})
        return await save_topic(read, entries) if task["strategy"] == "TopicStrategy" else {}
    engine.agent = agent
    ids = await engine.trigger("record_persisted", content([entries[-1]]))
    runs = await settled(engine, ids)
    assert len(runs) == 2 and all(r["status"] == "succeeded" for r in runs)
    assert calls == ["GoalStrategy", "TopicStrategy"]
    assert engine.storage.list("goals") == []
    assert engine.storage.list("goal_progress") == []
    assert engine.storage.list("reviews") == []
    topic = TopicService(engine.storage).listing()["items"][0]
    assert topic["entryCount"] == 2
    assert TopicService(engine.storage).content(topic["id"])["status"] == "ready"
    assert await engine.trigger("record_persisted", content([entries[-1]])) == ids
    assert len(engine.storage.list("topics")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case, expected_owner", [
    ("missing", "阅读"), ("already_linked", "阅读"), ("other_owner", "原主题"),
    ("ambiguous", None), ("ambiguous_with_link", "阅读"),
])
async def test_topic_run_backfills_only_unambiguous_trigger_source(engine, case, expected_owner, caplog, monkeypatch):
    logger = logging.getLogger("siada.daemon")
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    entry = ready(engine, "用一个问题串起阅读笔记。")
    original_relation = None
    if case == "other_owner":
        original = engine.storage.create("topics", {"name": "原主题"})
        original_relation = engine.storage.relate({
            "application_type": "topic", "application_id": original["id"], "entry_id": entry["id"],
        })

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            sources = [entry] if case in {"already_linked", "ambiguous_with_link"} else []
            await save_topic(database, sources, text=f"# 阅读\n\n[原文](#journal/{entry['id']})")
            if case.startswith("ambiguous"):
                await save_topic(database, [], name="另一个主题")

    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    topic_run = next(run for run in runs if run["input"]["task"]["application_type"] == "topic")
    assert topic_run["status"] == "succeeded"
    item = engine.goals.journal.listing()["items"][0]
    assert [ref["title"] for ref in item["application_references"]] == (
        [expected_owner] if expected_owner else []
    )
    relations = engine.storage.list("application_entry_relations")
    assert len(relations) == (1 if expected_owner else 0)
    if original_relation:
        assert relations == [original_relation]
    assert topic_run["result"]["relationIds"] == (
        [relations[0]["id"]] if expected_owner == "阅读" else []
    )
    assert ("event=topic_source_ambiguous" in caplog.text) == (case == "ambiguous")


@pytest.mark.asyncio
async def test_file_only_topic_update_does_not_succeed_when_source_commit_fails(engine, monkeypatch):
    entry = ready(engine, "用问题整理阅读笔记。")
    topic = engine.storage.create("topics", {"name": "阅读"})
    published = engine.storage.publish_file("topics", topic["id"], "content", "# 旧内容")
    commit = engine.storage._commit

    def fail_relation_commit(db):
        if db.execute("SELECT 1 FROM application_entry_relations").fetchone():
            raise OSError("synthetic relation commit failure")
        commit(db)

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            write_native_file(engine.storage.root, published["content_path"], "# 新内容")

    monkeypatch.setattr(engine.storage, "_commit", fail_relation_commit)
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    topic_run = next(run for run in runs if run["input"]["task"]["application_type"] == "topic")
    assert topic_run["status"] == "failed"
    assert topic_run["input"]["attempts"] == 1
    assert TopicService(engine.storage).content(topic["id"])["content"] == "# 新内容"
    assert engine.goals.journal.detail(entry["id"])["topic"] is None


@pytest.mark.asyncio
async def test_unfinished_entry_not_admitted_even_with_nonempty_tags(engine):
    entry = engine.storage.create("entries", {"content": "尚未完成", "tags": ["阅读"]})
    engine.storage.submit("unfinished-tags", "journal_create", {}, run_kind="recording", scope="unfinished",
                          run_input={"phase": "tags", "sourceIds": [entry["id"]]})
    with pytest.raises(ProactiveError, match="尚未完成"):
        await engine.trigger("record_persisted", content([entry]))
    assert engine.snapshot()["entries"] == []


@pytest.mark.asyncio
async def test_resave_supersedes_queued_production_for_old_body(engine):
    blocker = ready(engine, "先处理这一条")
    original = ready(engine, "随手记原文")
    started, release = asyncio.Event(), asyncio.Event()
    processed = []

    async def agent(task, snapshot, read):
        note = task["trigger_content"]["content"][0]
        if note["id"] == blocker["id"]:
            started.set()
            await release.wait()
        else:
            processed.append(note["content"])
        return {}

    engine.agent = agent
    blocker_ids = await engine.trigger("record_persisted", content([blocker]))
    await asyncio.wait_for(started.wait(), timeout=3)
    stale_ids = await engine.trigger("record_persisted", content([original]))
    revised = "# 随手记新正文"
    result = await engine.goals.journal.resave(original["id"], {"content": revised})
    assert result["production_status"] == "accepted"
    fresh_ids = [run_id for run_id in engine._runs if run_id not in {*stale_ids, *blocker_ids}]
    release.set()
    stale = await settled(engine, stale_ids)
    fresh = await settled(engine, fresh_ids)
    assert stale[0]["error"] == "stale_source"
    assert all(run["status"] == "succeeded" for run in fresh)
    assert processed == [revised, revised]


@pytest.mark.asyncio
async def test_history_beyond_one_page_is_located_by_id_and_all_topic_members_are_saved(engine):
    entries = [ready(engine, f"相同开头的阅读记录{i}") for i in range(201)]
    async def agent(task, snapshot, read):
        if task["strategy"] != "TopicStrategy":
            return {}
        assert entries[0]["id"] in {e["id"] for e in snapshot["entries"]}
        page = await read({"operation": "query", "sql": "SELECT * FROM entries ORDER BY id DESC LIMIT 200 OFFSET 200"})
        assert page["rows"][0]["id"] == entries[0]["id"]
        return await save_topic(read, entries, "长期阅读", "# 长期阅读\n\n串联全部当前记录。")
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entries[0]])))
    assert all(r["status"] == "succeeded" for r in runs)
    assert TopicService(engine.storage).listing()["items"][0]["entryCount"] == 201


@pytest.mark.parametrize("reason,kind", [
    ("unknown", "user_note"), ("scheduled", "user_note"),
    ("topic_changed", "user_note"), ("record_persisted", "unknown"),
])
def test_unknown_trigger_rejected(reason, kind):
    with pytest.raises(ProactiveError):
        Trigger(trigger_reason=reason, trigger_content={"type": kind, "content": []}).checked()


@pytest.mark.asyncio
async def test_manual_topic_and_record_http_operations_do_not_dispatch_agent(tmp_path):
    from siada.agent_hub.proactive.web.app import create_app
    from siada.agent_hub.proactive.web.resources import locate_public_directory
    from siada.agent_hub.proactive.web.services import ProactiveWebServices
    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    agent = AsyncMock(side_effect=AssertionError("Manual changes must not call an agent"))
    service.production.agent = agent
    store = service.runtime.storage
    try:
        with store.transaction() as db:
            entry = store._insert(db, "entries", {"content": "User note"})
            db.write("UPDATE entries SET application_generation_status='completed' WHERE id=?", (entry["id"],))
        service.start()
        a = await service.runtime.call(store.create, "topics", {"name": "Original"})
        b = await service.runtime.call(store.create, "topics", {"name": "Retained"})
        published = await service.runtime.call(store.publish_file, "topics", a["id"], "content", "# Existing content")
        app = create_app(locate_public_directory(), 80, lambda: {}, service.configure_routes)
        assert "/api/topics/{topic_id}/merge" not in {getattr(route, "path", "") for route in app.routes}
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost",
            headers={"Origin": "http://localhost"},
        ) as client:
            renamed = await client.patch(f"/api/topics/{a['id']}", json={
                "name": "Renamed", "expected_name": a["name"], "expected_updated_at": published["updated_at"]})
            assert renamed.status_code == 200
            assert Path(renamed.json()["content_path"]).name == "Renamed.md"
            assert not Path(published["content_path"]).exists()
            snapshot = (await client.get(f"/api/topics/{a['id']}/content")).json()
            saved = await client.put(f"/api/topics/{a['id']}/content", json={
                "name": "Manually edited", "content": "# User title\n\nUser-written body.",
                "expected_name": snapshot["topic"]["name"],
                "expected_updated_at": snapshot["topic"]["updated_at"],
                "expected_content_hash": snapshot["contentHash"],
            })
            assert saved.status_code == 200
            assert saved.json()["topic"]["name"] == "Manually edited"
            assert saved.json()["content"] == "# User title\n\nUser-written body."
            assert Path(saved.json()["topic"]["content_path"]).name == "Manually edited.md"
            assert not Path(renamed.json()["content_path"]).exists()
            assert (await client.post(f"/api/entries/{entry['id']}/topic-link", json={
                "expected_topic_id": None, "topic_id": a["id"]})).status_code == 200
            assert (await client.post(f"/api/entries/{entry['id']}/topic-link", json={
                "expected_topic_id": a["id"], "topic_id": b["id"]})).status_code == 200
            assert (await client.request("DELETE", f"/api/entries/{entry['id']}/topic-link", json={
                "expected_topic_id": b["id"], "topic_id": None})).status_code == 200
            assert store.related_entries("topic", b["id"]) == []
            assert (await client.post(f"/api/entries/{entry['id']}/topic-link", json={
                "expected_topic_id": None, "topic_id": a["id"]})).status_code == 200
            assert (await client.post(f"/api/topics/{a['id']}/merge", json={"retained_id": b["id"]})).status_code == 503
            assert store.related_entries("topic", a["id"])[0]["id"] == entry["id"]
            assert store.get("topics", b["id"])["name"] == b["name"]
            assert (await client.patch(f"/api/entries/{entry['id']}", json={
                "content": "Edited by the user", "tags": ["edited"]})).status_code == 200
            assert (await client.request("DELETE", f"/api/entries/{entry['id']}", json={})).status_code == 200
            assert store.related_entries("topic", a["id"]) == []
            assert (await client.request("DELETE", f"/api/topics/{b['id']}", json={})).status_code == 200
        assert service.production._runs == {}
        agent.assert_not_awaited()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_registration_rejects_duplicates_and_unknown_triggers(engine):
    with pytest.raises(ValueError):
        engine.register(TopicStrategy())
    class Bad(TopicStrategy):
        trigger_reasons = ("scheduled",)
    with pytest.raises(ValueError):
        engine.register(Bad())
    class AutomaticReview(ReviewStrategy):
        trigger_reasons = ("record_persisted",)
    with pytest.raises(ValueError, match="manual submission"):
        engine.register(AutomaticReview())
    assert len(engine.strategies) == 3


@pytest.mark.asyncio
async def test_records_and_their_strategies_execute_sequentially(engine):
    entries = [ready(engine, "第一个想法"), ready(engine, "第二个想法")]
    active = {}
    maximum = {}
    concurrent = []
    release = asyncio.Event()
    async def agent(task, snapshot, read):
        kind = task["strategy"]
        active[kind] = active.get(kind, 0) + 1
        maximum[kind] = max(maximum.get(kind, 0), active[kind])
        concurrent.append(sum(active.values()))
        await release.wait()
        active[kind] -= 1
        return {}
    engine.agent = agent
    ids = []
    for entry in entries:
        ids.extend(await engine.trigger("record_persisted", content([entry])))
    async with asyncio.timeout(2):
        while not concurrent:
            await asyncio.sleep(0.01)
    assert concurrent == [1]
    release.set()
    assert all(r["status"] == "succeeded" for r in await settled(engine, ids))
    assert maximum == {"TopicStrategy": 1, "GoalStrategy": 1}
    assert all(value == 1 for value in concurrent)


@pytest.mark.asyncio
@pytest.mark.parametrize("has_occurrence_time", [True, False])
async def test_journal_completion_leaves_daily_review_for_manual_generation(engine, has_occurrence_time):
    day = date.today().isoformat()
    unrelated = engine.storage.create("entries", {"content": "另一天尚未生成的记录", "occurred_time": "2025-01-01 12:00:00"})
    mark_finalized(engine.storage, unrelated)
    instructions, source_sets = [], []
    async def model(phase, messages, current_time):
        return {"needsQuestion": False} if phase == "deciding" else {"occurred_time": None}
    async def agent(task, snapshot, read):
        if task["strategy"] != "ReviewStrategy":
            return {}
        instructions.append(task["instructions"])
        assert snapshot["review_type"] == "daily"
        assert snapshot["start_date"] == snapshot["end_date"] == day
        assert task["review_type"] == "daily"
        assert task["start_date"] == task["end_date"] == day
        assert set(task["allowed_entry_ids"]) == {e["id"] for e in snapshot["entries"]}
        current_review = json.loads(task["instructions"].split("\n## Current daily review\n", 1)[1])
        assert current_review == ({key: snapshot["current"][key] for key in
                                   ("id", "review_type", "start_date", "end_date", "content")}
                                  if snapshot["current"] else None)
        source_sets.append({e["id"] for e in snapshot["entries"]})
        return await save_review(read, snapshot, "\n\n".join(e["content"] for e in snapshot["entries"]))
    journal = engine.goals.journal
    journal.model, engine.agent = model, agent
    first_id = None
    previous_reviews = []
    for index in range(2):
        previous_run_ids = set(engine._runs)
        receipt = await journal.create(CreateNote(requestId=f"direct-day-{index}", content=f"当天记录{index}",
            occurred_time=day + " 10:00:00" if has_occurrence_time else None,
            important=True, important_meaning="重要意义"))
        await settled(engine, [receipt["runId"]])
        async with asyncio.timeout(5):
            while not (engine._runs.keys() - previous_run_ids):
                await asyncio.sleep(0.01)
        runs = await settled(engine, engine._runs.keys() - previous_run_ids)
        assert {run["input"]["task"]["application_type"] for run in runs} == {"topic", "goal"}
        assert all(run["status"] == "succeeded" for run in runs)
        assert len(instructions) == index
        assert engine.storage.list("reviews") == previous_reviews
        await engine.generate_review(DailyReviewGenerate(date=day))
        reviews = engine.storage.list("reviews")
        assert len(reviews) == 1 and reviews[0]["review_type"] == "daily"
        if first_id is None:
            first_id = reviews[0]["id"]
        assert reviews[0]["id"] == first_id
        previous_reviews = reviews
    assert "Create a new daily review" in instructions[0]
    assert "Update the existing daily review" in instructions[1]
    assert len(source_sets[0]) == 1 and len(source_sets[1]) == 2
    assert unrelated["id"] not in source_sets[1]
    assert engine.reviews.detail(first_id)["statistics"]["entries"] == 2
    with engine.storage.transaction(write=False) as db:
        assert not db.scalar("SELECT 1 FROM sqlite_master WHERE name IN ('runs','requests')")


@pytest.mark.asyncio
async def test_review_task_queries_allowed_history_and_keeps_periods_separate(engine):
    from siada.services.proactive.journal_prompts import production_input
    from tests.services.proactive.test_reviews import ready as review_ready, saved, prose

    forbidden = review_ready(engine.storage, text="Outside allowed sources", day="2024-10-20")
    older = review_ready(engine.storage, text="Earlier note for this review", day="2025-10-20")
    previous = saved(engine.storage, older, day="2025-10-20")
    for index in range(55):
        review_ready(engine.storage, text=f"Recent background {index}", day="2026-10-20")
    triggers = [
        review_ready(engine.storage, text="Late note for first day", day="2025-10-20"),
        review_ready(engine.storage, text="Late note for second day", day="2025-10-21"),
    ]
    calls = []

    async def agent(task, snapshot, database):
        if task["strategy"] != "ReviewStrategy":
            return {}
        calls.append(task)
        assert database.snapshot is snapshot
        payload = json.loads(production_input(task).split("\n\n## Task data\n", 1)[1])
        assert set(payload) == {"task"}
        trigger_ids = {note["id"] for note in payload["task"]["trigger_content"]["content"]}
        expected_trigger = triggers[0] if task["start_date"] == "2025-10-20" else triggers[1]
        assert trigger_ids == set(task["allowed_entry_ids"])
        assert expected_trigger["id"] in trigger_ids
        background = task["storage"]["recent_background"]["entries"]
        assert len(background) == 50
        assert not trigger_ids & {entry["id"] for entry in background}
        assert older["id"] not in {entry["id"] for entry in background}
        assert task["start_date"] == task["end_date"]
        queried = await database({
            "operation": "query",
            "sql": "SELECT * FROM entries WHERE id IN (SELECT value FROM json_each(?)) ORDER BY id",
            "parameters": [json.dumps(task["allowed_entry_ids"])],
        })
        assert {row["id"] for row in queried["rows"]} == set(task["allowed_entry_ids"])
        current = json.loads(task["instructions"].split("\n## Current daily review\n", 1)[1])
        request = {
            "operation": "update" if current else "insert", "table": "reviews",
            "values": {"content": "\n\n".join(prose(entry) for entry in queried["rows"])},
            "source_entry_ids": [entry["id"] for entry in queried["rows"]],
        }
        if current:
            assert current["id"] == previous["id"]
            assert current["content"] == snapshot["current"]["content"]
            request["id"] = current["id"]
        else:
            request["values"].update({key: task[key] for key in ("review_type", "start_date", "end_date")})
        invalid = {**request, "values": {**request["values"], "content": prose(forbidden)},
                   "source_entry_ids": [forbidden["id"]]}
        with pytest.raises(ProactiveError, match="本周期允许"):
            await database(invalid)
        return await database(request)

    engine.agent = agent
    for day in ("2025-10-20", "2025-10-21"):
        await engine.generate_review(DailyReviewGenerate(date=day))
    assert [task["start_date"] for task in calls] == ["2025-10-20", "2025-10-21"]
    reviews = engine.storage.list("reviews")
    assert len(reviews) == 2
    assert {source["id"] for source in engine.reviews.detail(previous["id"])["sources"]} == {
        older["id"], triggers[0]["id"],
    }


@pytest.mark.asyncio
async def test_unknown_occurrence_time_generates_daily_review_for_recording_date(engine):
    entry = ready(engine, "没有发生时间的记录")
    called = []
    async def agent(task, snapshot, read):
        called.append(task["strategy"])
        if task["strategy"] == "ReviewStrategy":
            assert snapshot["start_date"] == snapshot["end_date"] == entry["create_time"][:10]
            return await save_review(read, snapshot, entry["content"])
        return {}
    engine.agent = agent
    review = await engine.generate_review(DailyReviewGenerate(date=entry["create_time"][:10]))
    assert called == ["ReviewStrategy"]
    assert review["sources"] == [entry]
    assert review["statistics"]["entries"] == 1


def test_v5_upgrade_removes_production_transport_and_preserves_business(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    entry = store.create("entries", {"content": "保留的已完成记录"})
    mark_finalized(store, entry)
    topic = store.create("topics", {"name": "保留的主题"})
    store.publish_file("topics", topic["id"], "content", "# 保留的内容")
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    legacy = store.submit("legacy-production", "production", {}, lambda tx: {}, run_kind="production",
                          scope="legacy", run_input={"task": {}})
    seed_legacy_runtime(store, version=5, pre_interactive=True, pre_summary=True)
    with sqlite_fixture(store) as db:
        db.execute("CREATE TABLE production_entries (entry_id INTEGER PRIMARY KEY REFERENCES entries(id))")
        db.execute("INSERT INTO production_entries VALUES (?)", (entry["id"],))
        db.execute("CREATE TABLE storage_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO storage_metadata VALUES ('production-clock','2026-11-01T00:00:00')")
        db.execute("PRAGMA user_version=5")
    store.initialize()
    store.initialize()
    assert store.get("entries", entry["id"]) == entry
    assert store.read_file("topics", topic["id"], "content") == "# 保留的内容"
    assert store.related_entries("topic", topic["id"]) == [entry]
    with store.transaction(write=False) as db:
        assert not db.scalar("SELECT 1 FROM sqlite_master WHERE name='production_entries'")
        assert not db.scalar("SELECT 1 FROM sqlite_master WHERE name='storage_metadata'")
        assert not db.scalar("SELECT 1 FROM sqlite_master WHERE name IN ('runs','requests')")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edit", "delete"])
async def test_late_generation_rejects_changed_or_deleted_sources(engine, change):
    entry = ready(engine, "生成时的原文")
    started, release = asyncio.Event(), asyncio.Event()
    async def agent(task, snapshot, read):
        if task["strategy"] == "TopicStrategy":
            started.set()
            await release.wait()
            return await read({"operation": "insert", "table": "application_entry_relations", "values": {
                "application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"],
            }})
        return {}
    engine.agent = agent
    topic = engine.storage.create("topics", {"name": "阅读"})
    ids = await engine.trigger("record_persisted", content([entry]))
    await started.wait()
    if change == "edit":
        engine.storage.update("entries", entry["id"], {"content": "用户的新原文"})
    else:
        engine.storage.delete("entries", entry["id"])
    release.set()
    runs = await settled(engine, ids)
    assert next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")["status"] == "failed"
    assert engine.storage.related_entries("topic", topic["id"]) == []
    assert not list(engine.storage.root.glob("topics/*.md"))


@pytest.mark.asyncio
async def test_retired_observation_table_is_rejected_without_business_writes(engine):
    entry = ready(engine, "一次阅读尝试。")
    async def agent(task, snapshot, read):
        if task["strategy"] == "TopicStrategy":
            return await read({"operation": "insert", "table": "insights", "values": {}})
        return {}
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")["status"] == "failed"
    assert engine.storage.list("topics") == []
    assert engine.storage.get("entries", entry["id"]) == entry


@pytest.mark.asyncio
async def test_organized_notes_produce_topics_with_raw_and_organized_sources(engine):
    raw = ready(engine, "之前只逐句抄写。")
    journal = engine.goals.journal
    async def model(stage, messages, current_time):
        if stage == "question" and len(messages) > 1:
            stage = "summary"
        return {
            "deciding": {"needsQuestion": len(messages) == 1},
            "question": {"question": "这次改变了什么？"},
            "summary": {"content": "这次用自己的话复述，理解更清楚。",
                        "occurred_time": None},
        }[stage]
    journal.model = model
    async def agent(task, snapshot, read):
        return await save_topic(read, snapshot["entries"]) if task["strategy"] == "TopicStrategy" else {}
    engine.agent = agent
    receipt = await journal.create(CreateNote(requestId="organized-production", content="试了一种新的阅读方式"))
    async with asyncio.timeout(3):
        while (run := await engine.runtime.call(engine.storage.run, receipt["runId"]))["status"] != "input_required":
            await asyncio.sleep(0.01)
    assert engine.storage.list("topics") == []
    await journal.command(receipt["runId"], Answer(requestId="organized-answer",
        inputSequence=run["input_sequence"], interactionId=run["interaction"]["interactionId"],
        answer="用自己的话复述，感觉更容易理解。"), "answer")
    async with asyncio.timeout(4):
        while (not engine._runs or any(r["status"] in {"queued", "running"} for r in engine._runs.values())):
            await asyncio.sleep(0.01)
    topic = TopicService(engine.storage).listing()["items"][0]
    sources = engine.storage.related_entries("topic", topic["id"])
    assert {source["record_type"] for source in sources} == {"raw", "organized"}
    assert raw["id"] in {s["id"] for s in sources}
    assert TopicService(engine.storage).listing()["items"][0]["entryCount"] == 2


@pytest.mark.asyncio
async def test_new_goal_plans_actions_and_existing_user_choices(engine):
    journal = engine.goals.journal

    async def model(phase, messages, current_time):
        return {"needsQuestion": False} if phase == "deciding" else {"occurred_time": None}

    async def agent(task, snapshot, read):
        assert task["strategy"] == "GoalStrategy"
        entry = task["trigger_content"]["content"][0]
        saved = await read({"operation": "insert", "table": "goals", "values": {
            "title": "阅读工具", "content": "先做最小可用工具"},
            "initial_todo": {"title": "试用一个流程"}, "source_entry_ids": [entry["id"]]})
        goal = saved["row"]
        assert saved["initial_todo"]["parent_id"] == goal["id"]
        for column, text in (("overview_plan_path", f"# 概要\n[起点](#journal/{entry['id']})"),
                             ("detailed_plan_path", "# 详细\n先验证阅读流程，再决定排期。")):
            write_native_file(read.storage.root, saved["file_paths"][column], text)
            await read({"operation": "update", "table": "goals", "id": goal["id"],
                        "values": {column: saved["file_paths"][column]}})
    journal.model, engine.agent = model, agent
    receipt = await journal.create(CreateNote(
        requestId="actionable-production", content="想做一个阅读工具，先拿一本书验证阅读流程。"))
    await settled(engine, [receipt["runId"]])
    async with asyncio.timeout(5):
        while not engine._runs:
            await asyncio.sleep(0.01)
    runs = await settled(engine, list(engine._runs))
    assert all(r["status"] == "succeeded" for r in runs)
    assert runs[1]["result"] == {}
    goal = engine.storage.list("goals")[0]
    assert engine.storage.read_file("goals", goal["id"], "overview").startswith("# 概要")
    assert engine.storage.read_file("goals", goal["id"], "detailed").startswith("# 详细")
    detail = engine.storage.goal_detail(goal["id"])
    assert detail["todos"][0]["status"] == "todo"
    todo = detail["todos"][0]
    engine.storage.update("goal_progress", todo["id"], {
        "scheduled_date": "2026-11-06", "status": "done"},
        expected_row_version=todo["row_version"],
        expected_versions={("goals", goal["id"]): engine.storage.get("goals", goal["id"])["row_version"]})
    detail = engine.storage.goal_detail(goal["id"])
    assert detail["goal"]["lifecycle"] == "completed"
    another = ready(engine, "增加一个验证场景。")
    async def existing(task, snapshot, read):
        if task["strategy"] == "ReviewStrategy":
            return {"cards": []}
        if task["strategy"] == "GoalStrategy":
            await read({"operation": "update", "table": "goals", "id": goal["id"],
                        "values": {"title": "新的阅读工具", "content": "整合新增场景"}})
            new_todo = (await read({"operation": "insert", "table": "goal_progress", "values": {
                "progress_type": "todo", "parent_id": goal["id"], "title": "验证新增场景"}}))["row"]
            await read({"operation": "insert", "table": "application_entry_relations", "values": {
                "application_type": "todo", "application_id": new_todo["id"], "entry_id": another["id"]}})
    engine.agent = existing
    assert all(run["status"] == "succeeded" for run in await settled(
        engine, await engine.trigger("record_persisted", content([another]))))
    assert engine.storage.get("goals", goal["id"])["title"] == "新的阅读工具"
    assert engine.storage.read_file("goals", goal["id"], "overview").startswith("# 概要")
    assert {todo["title"]: todo["status"] for todo in engine.storage.goal_detail(goal["id"])["todos"]} == {
        "试用一个流程": "done", "验证新增场景": "todo"}


@pytest.mark.asyncio
@pytest.mark.parametrize("write_count, explicit_link, expected", [
    (1, False, "succeeded"), (1, True, "succeeded"), (2, False, "failed"),
])
async def test_goal_run_backfills_a_single_todo_and_its_goal(engine, write_count, explicit_link, expected):
    entry = ready(engine, "明天验证阅读工具。")
    goal = engine.storage.create("goals", {"title": "阅读工具"})

    async def agent(task, snapshot, database):
        if task["application_type"] == "goal":
            for index in range(write_count):
                todo = (await database({"operation": "insert", "table": "goal_progress", "values": {
                    "parent_id": goal["id"], "progress_type": "todo", "title": f"验证场景 {index}",
                }}))["row"]
                if explicit_link:
                    await database({"operation": "insert", "table": "application_entry_relations", "values": {
                        "application_type": "todo", "application_id": todo["id"], "entry_id": entry["id"],
                    }})

    engine.agent = agent
    goal_run, topic_run = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert goal_run["status"] == expected
    relations = engine.storage.list("application_entry_relations")
    if expected == "succeeded":
        assert {(row["application_type"], row["application_id"], row["entry_id"]) for row in relations} == {
            ("goal", goal["id"], entry["id"]), ("todo", goal_run["result"]["progressIds"][0], entry["id"]),
        }
        assert topic_run["status"] == "succeeded" and topic_run["result"] == {}
    else:
        assert goal_run["error"] == "missing_todo_source"
        assert relations == []


@pytest.mark.asyncio
async def test_additional_todo_inherits_source_of_new_goal_from_single_note(engine):
    entry = ready(engine, "验证本地和云端两套存储。")

    async def agent(task, snapshot, database):
        if task["application_type"] != "goal":
            return
        goal = await database({
            "operation": "insert", "table": "goals", "values": {"title": "验收两套存储"},
            "initial_todo": {"title": "验证本地存储"}, "source_entry_ids": [entry["id"]],
        })
        await database({"operation": "insert", "table": "goal_progress", "values": {
            "parent_id": goal["row"]["id"], "progress_type": "todo", "title": "验证云端存储",
        }})

    engine.agent = agent
    goal_run, topic_run = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert goal_run["status"] == topic_run["status"] == "succeeded"
    assert {row["application_id"] for row in engine.storage.list("application_entry_relations")
            if row["application_type"] == "todo" and row["entry_id"] == entry["id"]} == set(
                goal_run["result"]["progressIds"])


@pytest.mark.asyncio
@pytest.mark.parametrize("mixed_batch", [False, True])
async def test_actionable_note_reuses_todo_and_is_excluded_from_topic_generation(engine, mixed_batch):
    actionable = ready(engine, "明天用两本书验证阅读工具的导入功能。")
    reflection = ready(engine, "用问题串联阅读材料后，更容易找到遗漏。")
    goal = engine.storage.create("goals", {"title": "阅读工具"})
    todo = engine.storage.create("goal_progress", {
        "parent_id": goal["id"], "progress_type": "todo", "title": "验证导入功能",
    }, expected_versions={("goals", goal["id"]): goal["row_version"]})
    calls = []

    async def agent(task, snapshot, database):
        kind = task["application_type"]
        calls.append((kind, [note["id"] for note in task["trigger_content"]["content"]]))
        if kind == "goal":
            await database({"operation": "insert", "table": "application_entry_relations", "values": {
                "application_type": "todo", "application_id": todo["id"], "entry_id": actionable["id"],
            }})
        else:
            assert all(entry["id"] != actionable["id"] for entry in task["storage"]["recent_background"]["entries"])
            topic = await save_topic(database, [reflection])
            with pytest.raises(ProactiveError) as error:
                await database({"operation": "insert", "table": "application_entry_relations", "values": {
                    "application_type": "topic", "application_id": topic["row"]["id"], "entry_id": actionable["id"],
                }})
            assert error.value.code == "actionable_topic_source"

    engine.agent = agent
    entries = [actionable, reflection] if mixed_batch else [actionable]
    ids = await engine.trigger("record_persisted", content(entries))
    assert all(run["status"] == "succeeded" for run in await settled(engine, ids))
    expected = [("goal", [entry["id"] for entry in entries])]
    if mixed_batch:
        expected.append(("topic", [reflection["id"]]))
    assert calls == expected
    assert engine.storage.related_entries("goal", goal["id"]) == [actionable]
    assert engine.storage.related_entries("todo", todo["id"]) == [actionable]
    topics = engine.storage.list("topics")
    assert len(topics) == int(mixed_batch)
    if mixed_batch:
        assert engine.storage.related_entries("topic", topics[0]["id"]) == [reflection]
    assert await engine.trigger("record_persisted", content(entries)) == ids


@pytest.mark.asyncio
@pytest.mark.parametrize("linked", [True, False])
async def test_short_edited_note_with_todo_only_revises_its_linked_topic(engine, linked):
    original = ready(engine, "读" * 51)
    revised = "简短更正"
    topic_calls = []

    async def agent(task, snapshot, database):
        note = task["trigger_content"]["content"][0]
        edited = "previous_content" in task["trigger_content"]
        if task["application_type"] == "goal":
            if not edited:
                await database({"operation": "insert", "table": "goals", "values": {"title": "阅读工具"},
                                "initial_todo": {"title": "验证导入功能"}, "source_entry_ids": [note["id"]]})
            return
        topic_calls.append(note["content"])
        if not edited:
            if linked:
                await save_topic(database, [note], text=f"# 阅读\n\n旧结论。[原文](#journal/{note['id']})")
            return
        topic, = snapshot["topics"]
        assert task["target_topic"] == {"id": topic["id"], "name": topic["name"]}
        assert [source["content"] for source in topic["entries"]] == [revised]
        assert "Linked topic revision" in task["instructions"]
        with pytest.raises(ProactiveError) as error:
            await database({"operation": "insert", "table": "topics", "values": {"name": "新主题"}})
        assert error.value.code == "invalid_topic_update"
        current = await database({"operation": "get", "table": "topics", "id": topic["id"]})
        path = current["file_paths"]["content_path"]
        assert "旧结论" in Path(path).read_text()
        write_native_file(engine.storage.root, path,
                          f"# 阅读\n\n{revised}。[原文](#journal/{note['id']})")
        await database({"operation": "update", "table": "topics", "id": topic["id"],
                        "values": {"content_path": path}})

    engine.agent = agent
    initial_ids = await engine.trigger("record_persisted", content([original]))
    assert all(run["status"] == "succeeded" for run in await settled(engine, initial_ids))
    initial_topics = engine.storage.list("topics")

    saved = await engine.goals.journal.resave(original["id"], {"content": revised})
    assert saved["production_status"] == "accepted"
    edit_ids = [run_id for run_id in engine._runs if run_id not in initial_ids]
    assert len(edit_ids) == 2
    assert all(run["status"] == "succeeded" for run in await settled(engine, edit_ids))
    topics = engine.storage.list("topics")
    assert [topic["id"] for topic in topics] == [topic["id"] for topic in initial_topics]
    expected_calls = [original["content"], revised] if linked else [original["content"]]
    assert topic_calls == expected_calls
    if linked:
        topic = TopicService(engine.storage).content(topics[0]["id"])
        assert revised in topic["content"]
        assert "旧结论" not in topic["content"]
        assert topic["sourceIds"] == [str(original["id"])]


@pytest.mark.asyncio
async def test_topic_generation_keeps_long_notes_and_supplies_their_saved_todos(engine):
    short = ready(engine, "读" * 50 + "，" + "word " * 29 + "don't " + "42！" * 10)
    long_han = ready(engine, "读" * 50 + "𠀀。")
    long_words = ready(engine, "读" * 50 + "，" + "word " * 30 + "don't.")
    long_without_todo = ready(engine, "记" * 51)
    entries = [short, long_han, long_words, long_without_todo]
    calls = []

    async def agent(task, snapshot, database):
        kind = task["application_type"]
        notes = task["trigger_content"]["content"]
        calls.append((kind, [note["id"] for note in notes]))
        if kind == "goal":
            if notes[0]["id"] == short["id"]:
                await database({"operation": "insert", "table": "goals", "values": {
                    "title": "阅读工具",
                }, "initial_todo": {
                    "title": "验证导入功能", "content": "用两本书验证导入结果。",
                }, "source_entry_ids": [entry["id"] for entry in (short, long_han, long_words)]})
            return
        if notes[0]["id"] == long_han["id"]:
            rendered = production_input(task)
            model_task = json.loads(rendered.split("\n## Task data\n", 1)[1])["task"]
            assert model_task["trigger_content"]["content"][0]["content"] == long_han["content"]
            assert {(row["entry_id"], row["title"], row["content"]) for row in model_task["source_todos"]} == {
                (entry["id"], "验证导入功能", "用两本书验证导入结果。") for entry in (long_han, long_words)
            }
            await save_topic(database, [long_han, long_words, long_without_todo])
        else:
            assert "source_todos" not in task
            background = task["storage"]["recent_background"]
            assert {entry["id"] for entry in background["entries"]} == {
                entry["id"] for entry in (long_han, long_words, long_without_todo)
            }
            assert {row["entry_id"] for row in background["source_todos"]} == {long_han["id"], long_words["id"]}

    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content(entries)))
    assert all(run["status"] == "succeeded" for run in runs)
    assert calls == [("goal", [entry["id"] for entry in entries]),
                     ("topic", [entry["id"] for entry in entries[1:]])]
    topic = engine.storage.list("topics")[0]
    assert {entry["id"] for entry in engine.storage.related_entries("topic", topic["id"])} == {
        entry["id"] for entry in entries[1:]
    }

    followup = ready(engine, "阅读时发现一个新问题。")
    runs = await settled(engine, await engine.trigger("record_persisted", content([followup])))
    assert all(run["status"] == "succeeded" for run in runs)
    assert calls[-2:] == [("goal", [followup["id"]]), ("topic", [followup["id"]])]


@pytest.mark.asyncio
@pytest.mark.parametrize("with_todo", [False, True])
async def test_incomplete_goal_insert_commits_nothing_and_does_not_route_to_topic(engine, with_todo):
    entry = ready(engine, "试做阅读工具。")

    async def agent(task, snapshot, database):
        assert task["application_type"] == "goal"
        request = {"initial_todo": {}, "source_entry_ids": [entry["id"]]} if with_todo else {}
        await database({"operation": "insert", "table": "goals", "values": {"title": "阅读工具"}, **request})

    engine.agent = agent
    goal, topic = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert goal["status"] == "failed" and goal["result"] is None
    assert topic["error"] == "goal_generation_pending"
    assert topic["result"] is None
    assert engine.storage.list("goals") == []
    assert engine.storage.list("goal_progress") == []
    assert engine.storage.list("topics") == []


@pytest.mark.asyncio
async def test_native_topic_edit_dispatches_current_content_path(engine):
    cloud_sync = pytest.importorskip("siada.internal.services.journal_cloud_sync")
    entry = ready(engine, "用问题串联阅读笔记时，要先定位每段原文的主要观点，再记录观点互相支持的证据。")
    topic = engine.storage.create("topics", {"name": "阅读"})
    engine.storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    saved = engine.storage.publish_file("topics", topic["id"], "content", "# 上次有效内容")
    actual = []

    def receive(changes):
        for change in changes:
            object_type, operation, data = change
            if object_type == "topic" and operation == "update":
                prepared = json.loads(cloud_sync.prepare_change(engine.storage, change))
                actual.append((data["content_path"], prepared["content"]))

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            write_native_file(engine.storage.root, saved["content_path"], "# 新内容")

    engine.storage.observe_write = cloud_sync.JournalChangeCapture(engine.storage, receive).observe_write
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert all(run["status"] == "succeeded" for run in runs)
    assert actual == [(saved["content_path"], "# 新内容")]


@pytest.mark.asyncio
async def test_database_failure_does_not_undo_native_file_edit(engine, monkeypatch):
    entry = ready(engine, "原文")
    topic = engine.storage.create("topics", {"name": "阅读"})
    engine.storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    engine.storage.publish_file("topics", topic["id"], "content", "# 上次有效内容")
    old = engine.storage.get("topics", topic["id"])
    original = engine.storage._commit
    def fail(db):
        if db.execute("SELECT 1 FROM topics WHERE name='新主题'").fetchone():
            raise sqlite3.OperationalError("synthetic commit failure")
        original(db)
    monkeypatch.setattr(engine.storage, "_commit", fail)
    async def agent(task, snapshot, read):
        if task["strategy"] == "TopicStrategy":
            write_native_file(engine.storage.root, old["content_path"], "# 新内容")
            return await read({"operation": "update", "table": "topics", "id": topic["id"],
                               "values": {"name": "新主题"}})
        return {}
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")["status"] == "failed"
    assert engine.storage.get("topics", topic["id"]) == old
    assert engine.storage.read_file("topics", topic["id"], "content") == "# 新内容"
    assert not list(engine.storage.root.glob("tmp/production-*"))


@pytest.mark.asyncio
async def test_failed_task_retries_same_identity_without_duplicate_publication(engine):
    entry = ready(engine, "一次尝试")
    attempts = 0
    async def agent(task, snapshot, read):
        nonlocal attempts
        if task["strategy"] != "TopicStrategy":
            return {"cards": []} if task["strategy"] == "ReviewStrategy" else {}
        attempts += 1
        if attempts == 1:
            raise RuntimeError("synthetic model failure")
        return await save_topic(read, [entry])
    engine.agent = agent
    ids = await engine.trigger("record_persisted", content([entry]))
    assert all(r["status"] == "succeeded" for r in await settled(engine, ids))
    assert len(engine.storage.list("topics")) == 1 and attempts == 2


@pytest.mark.asyncio
async def test_real_journal_handoff_topic_commands_and_removed_observation_routes(tmp_path):
    from siada.agent_hub.proactive.web.app import create_app
    from siada.agent_hub.proactive.web.resources import locate_public_directory
    from siada.agent_hub.proactive.web.services import ProactiveWebServices
    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    async def journal_model(stage, messages, current_time):
        return {"needsQuestion": False} if stage == "deciding" else {"occurred_time": None}
    service.journal.model = journal_model
    async def agent(task, snapshot, read):
        if task["strategy"] == "TopicStrategy":
            entry_id = task["trigger_content"]["content"][0]["id"]
            return await save_topic(read, [], text=f"# 阅读\n\n[原文](#journal/{entry_id})")
        return {}
    service.production.agent = agent
    service.start()
    try:
        receipts = [await service.journal.create(CreateNote(requestId=f"note-{i}", content=f"阅读尝试{i}")) for i in range(2)]
        async with asyncio.timeout(5):
            while not service.topics.listing()["items"] or service.topics.listing()["items"][0]["entryCount"] != 2:
                await asyncio.sleep(0.01)
        app = create_app(locate_public_directory(), 80, lambda: {}, service.configure_routes)
        assert not any(r.path.startswith("/api/insights") for r in app.routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers={"Origin": "http://localhost"}) as client:
            listing = (await client.get("/api/topics")).json()
            topic_id = listing["items"][0]["id"]
            assert (await client.get(f"/api/entries?topic_id={topic_id}")).json()["total"] == 2
            items = (await client.get("/api/entries")).json()["items"]
            assert [[ref["application_id"] for ref in item["application_references"]] for item in items] == [
                [topic_id], [topic_id],
            ]
            topic = (await client.get(f"/api/topics/{topic_id}")).json()
            renamed = await client.patch(f"/api/topics/{topic_id}", json={
                "name": "阅读方法", "expected_name": topic["name"], "expected_updated_at": topic["updated_at"]})
            assert renamed.status_code == 200 and renamed.json()["id"] == topic_id
            for method, path in (("GET", "/api/insights"), ("GET", "/api/insights/1"),
                                 ("PATCH", "/api/insights/1"), ("POST", "/api/insights/1/confirm")):
                assert (await client.request(method, path, json={} if method != "GET" else None)).status_code == 503
            entry_id = receipts[0]["entry"]["id"]
            assert (await client.request("DELETE", f"/api/entries/{entry_id}/topic-link",
                json={"expected_topic_id": topic_id, "topic_id": topic_id})).status_code == 422
            response = await client.request("DELETE", f"/api/entries/{entry_id}/topic-link",
                                           json={"expected_topic_id": topic_id, "topic_id": None})
            assert response.status_code == 200 and response.json()["topic"] is None
            assert (await client.request("DELETE", f"/api/topics/{topic_id}", json={})).status_code == 200
            assert service.runtime.storage.get("entries", entry_id)["content"] == "阅读尝试0"
    finally:
        await service.close()


@pytest.mark.parametrize("succeeded", [False, True])
def test_restart_recovers_fixed_files_against_durable_run_status(tmp_path, succeeded):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    topic = store.create("topics", {"name": "阅读"})
    store.publish_file("topics", topic["id"], "content", "# 上一次")
    receipt = store.submit("recover-production", "test", {}, lambda tx: {},
                           run_kind="production", scope="production-topic", run_input={"task": {}})
    store.claim_run(receipt["runId"])
    target = store.root / "topics/阅读.md"
    directory = store.files.directory("tmp/production-test-recovery")
    durable_write(directory / "previous-0", target.read_bytes())
    durable_write(directory / "manifest.json", encode({
        "runId": receipt["runId"], "files": [{"target": str(target.relative_to(store.root)),
                                            "previous": "previous-0"}]}).encode())
    target.write_text("# 这一次", encoding="utf-8")
    if succeeded:
        store.complete_run(receipt["runId"], 1, {})
    seed_legacy_runtime(store, pre_interactive=True, pre_summary=True)
    restarted = ProactiveStorage(tmp_path)
    restarted.initialize()
    assert restarted.read_file("topics", topic["id"], "content") == ("# 这一次" if succeeded else "# 上一次")
    assert not directory.exists()
    restarted.initialize()


def downgrade_v3(store):
    from tests.services.proactive.legacy_runtime import remove_interactive_columns
    with sqlite_fixture(store) as db:
        remove_interactive_columns(db, pre_summary=True)
        for row in db.execute("""SELECT name FROM sqlite_master WHERE type='trigger'
            AND name LIKE 'invalidate_%'""").fetchall():
            db.execute(f'DROP TRIGGER "{row[0]}"')
        for table in ("review_notes", "review_choices", "review_state", "insight_sources", "insights", "topic_choices"):
            db.execute(f"DROP TABLE IF EXISTS {table}")
        db.execute("PRAGMA user_version=3")


def test_populated_v3_migration_backfills_only_completed_notices(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    finished = store.create("entries", {"content": "完成标签，标签可以为空"})
    unfinished = store.create("entries", {"content": "未完成标签", "tags": ["已有标签"]})
    mark_finalized(store, finished)
    downgrade_v3(store)
    store.initialize()
    with store.transaction(write=False) as db:
        from siada.services.proactive.db.database import SCHEMA_VERSION
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert len(db.all("SELECT name FROM sqlite_master WHERE type='table' AND name<>'sqlite_sequence'")) == 11
    assert store.get("entries", unfinished["id"]) == unfinished
    assert store.get("entries", finished["id"]) == finished
    store.initialize()


def test_failed_v3_migration_rolls_back_topic_triggers_and_can_retry(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    entry = store.create("entries", {"content": "迁移保留的原文"})
    downgrade_v3(store)
    with sqlite3.connect(store.root / "proactive.sqlite3") as db:
        db.execute("CREATE TRIGGER invalidate_topic_source_edit AFTER UPDATE ON entries BEGIN SELECT 1; END")
    with pytest.raises(sqlite3.OperationalError):
        store.initialize()
    with sqlite3.connect(store.root / "proactive.sqlite3") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='invalidate_topic_source_delete'").fetchone() is None
        db.execute("DROP TRIGGER invalidate_topic_source_edit")
    store.initialize()
    assert store.get("entries", entry["id"]) == entry


def test_v8_removes_observations_atomically_without_changing_remaining_data_or_fields(tmp_path, monkeypatch):
    from tests.services.proactive.legacy_runtime import seed_legacy_observation_tables, remove_interactive_columns
    from siada.services.proactive.db.database import SCHEMA_VERSION
    store = ProactiveStorage(tmp_path)
    store.initialize()
    entry = store.create("entries", {"content": "保留的记录"})
    topic = store.create("topics", {"name": "阅读"})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    seed_legacy_observation_tables(store)
    retired = {"insights", "insight_sources"}
    with sqlite_fixture(store) as db:
        remove_interactive_columns(db, pre_summary=True)
        db.execute("INSERT INTO insights(source_key,content,create_time,updated_at) VALUES (?,?,?,?)",
                   (encode([entry["id"]]), encode({"title": "删除的观察"}), "2026-10-20 12:00:00", "2026-10-20 12:00:00"))
        db.execute("INSERT INTO insight_sources VALUES (1,?)", (entry["id"],))
        names = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='sqlite_sequence'")} - retired
        columns = {name: db.execute(f"PRAGMA table_info({name})").fetchall() for name in names}
        rows = {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names}
        db.execute("PRAGMA user_version=8")
    connect = sqlite3.connect
    def fail_drop(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, name, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_DROP_TABLE and name == "insights" else sqlite3.SQLITE_OK)
        return db
    monkeypatch.setattr("siada.services.proactive.db.database.sqlite3.connect", fail_drop)
    with pytest.raises(sqlite3.DatabaseError):
        store.initialize()
    monkeypatch.setattr("siada.services.proactive.db.database.sqlite3.connect", connect)
    with connect(store.root / "proactive.sqlite3") as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 8
        assert retired <= {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='invalidate_insight_edit'").fetchone()
    store.initialize()
    store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        actual = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name!='sqlite_sequence'")}
        assert actual == names and len(actual) == 11
        assert {name: [tuple(row)[1:] for row in db.execute(f"PRAGMA table_info({name})")
                       if row[1] not in {"has_interactive_page", "interactive_page_url", "source_review_ids"}]
                for name in names} == {name: [tuple(row)[1:] for row in definitions]
                                      for name, definitions in columns.items()}
        assert {name: db.execute(
            f"SELECT {','.join(row[1] for row in columns[name])} FROM {name} ORDER BY rowid").fetchall()
                for name in names} == rows
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND sql LIKE '%insight%'").fetchone()
    store.update("entries", entry["id"], {"content": "修改后仍可保存"})
    store.delete("entries", entry["id"])
    assert store.get("topics", topic["id"])["name"] == "阅读"