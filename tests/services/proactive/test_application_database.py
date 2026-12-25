"""Direct database policy, native file paths, migration and failure recovery."""

import asyncio
import os
import sqlite3
import threading
from pathlib import Path

import pytest

from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.application_files import recover_application_moves
from siada.services.proactive.business_services.production import ENTRY_PAGE_SIZE
from siada.services.proactive.journal_prompts import GOAL_DESCRIPTION_MAX_CHARS, production_instructions
from siada.services.proactive.models import ProactiveError, encode
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.production_helpers import save_topic, write_native_file
from tests.services.proactive.test_production import GoalStrategy, Trigger, engine, ready, content, settled


@pytest.mark.parametrize("trigger_indices", [[], [0, 54]])
def test_system_background_limits_full_notes_titles_and_recency(engine, trigger_indices):
    store = engine.storage
    entries, topics, goals = [], [], []
    with store.transaction() as db:
        for index in range(56):
            entries.append(store._insert(db, "entries", {
                "content": f"Note {index}\n" + "full text " * 100 + f"\nTail {index}",
                "create_time": "2026-10-21 10:00:00" if index == 0 else "2026-10-20 10:00:00",
            }))
        for index in range(25):
            updated = "2026-10-21 10:00:00" if index == 0 else "2026-10-20 10:00:00"
            topics.append(store._insert(db, "topics", {"name": f"Topic {index}", "updated_at": updated}))
            goals.append(store._insert(db, "goals", {
                "title": f"Goal {index}", "content": "Goal details are not background titles", "updated_at": updated,
            }))
    store.submit("background-pending", "journal_create", {}, run_kind="recording", scope="pending",
                 run_input={"phase": "tags", "sourceIds": [entries[-1]["id"]]})
    trigger_ids = {entries[index]["id"] for index in trigger_indices}
    database = ApplicationDatabase(engine.runtime, {
        "trigger_content": {"content": [{"id": entry_id} for entry_id in sorted(trigger_ids)]},
    }, {})
    description = database.description()
    background = description["recent_background"]
    expected_entries = [entry for entry in [entries[0], *reversed(entries[1:55])]
                        if entry["id"] not in trigger_ids][:50]
    expected_topics = [topics[0], *reversed(topics[6:25])]
    expected_goals = [goals[0], *reversed(goals[6:25])]
    assert len(background["entries"]) == 50
    assert background["entries"] == [{"id": e["id"], "content": e["content"]} for e in expected_entries]
    assert background["topics"] == [{"id": t["id"], "name": t["name"]} for t in expected_topics]
    assert background["goals"] == [{"id": g["id"], "title": g["title"]} for g in expected_goals]
    assert len(description["application_paths"]["topics"]) == 20
    assert len(description["application_paths"]["goals"]) == 20
    assert [row["name"] for row in description["application_paths"]["topics"]] == [
        topic["name"] for topic in expected_topics]
    assert [row["title"] for row in description["application_paths"]["goals"]] == [
        goal["title"] for goal in expected_goals]
    assert all("name" not in row for row in description["application_paths"]["goals"])
    assert "run_status" not in description["vocabulary"]
    assert set(description["vocabulary"]) == {
        "record_type", "review_type", "lifecycle", "progress_type", "status",
        "application_type", "relation_type",
    }
    prompt = production_instructions(description)
    import json
    assert json.loads(prompt.split("\n## Recent background\n", 1)[1].splitlines()[-1]) == background
    assert "Update existing applications of the current type first" in prompt
    assert "Goal details are not background titles" not in prompt
    goal_path = description["application_paths"]["goals"][0]
    assert goal_path["overview_plan_path"] is None
    assert not Path(goal_path["file_paths"]["overview_plan_path"]).exists()
    # A new task refreshes context instead of retaining the preceding task's snapshot.
    latest = store.create("entries", {"content": "Just finalized", "create_time": "2026-10-22 10:00:00"})
    assert database.description()["recent_background"]["entries"][0] == {
        "id": latest["id"], "content": latest["content"]}


def test_snapshot_offsets_and_limits_count_only_finalized_matches(engine):
    storage = engine.storage
    with storage.transaction() as db:
        ids = [
            storage._insert(db, "entries", {
                "content": f"Literal match {index}", "create_time": "2026-12-09 12:00:00",
            })["id"]
            for index in range(ENTRY_PAGE_SIZE + 5)
        ]
    pending = ids[-3:]
    storage.submit("snapshot-pending", "journal_create", {}, run_kind="recording", scope="pending",
                   run_input={"phase": "tags", "sourceIds": pending})

    snapshot = engine.snapshot(search="Literal", offset=2)
    assert [entry["id"] for entry in snapshot["entries"]] == list(reversed(ids[:-5]))
    assert len(snapshot["entries"]) == ENTRY_PAGE_SIZE
    assert engine.snapshot(entry_id=pending[0])["entries"] == []


@pytest.mark.asyncio
async def test_review_write_reports_invalid_source_link_and_can_be_repaired(engine):
    from siada.services.proactive.reviews import ReviewService
    from tests.services.proactive.test_reviews import ready as review_ready, prose

    entry = review_ready(engine.storage, text="Original words")
    snapshot = ReviewService(engine.storage).prepare([entry["id"]])[0]
    database = ApplicationDatabase(engine.runtime, {"application_type": "review"}, snapshot)
    valid = prose(entry)
    request = {"operation": "insert", "table": "reviews",
               "values": {key: snapshot[key] for key in ("review_type", "start_date", "end_date")}
               | {"content": valid + "\n\n[不可用来源](#journal/999)"},
               "source_entry_ids": [entry["id"]]}
    with pytest.raises(ProactiveError) as failure:
        await database(request)
    assert failure.value.code == "unknown_source"
    assert engine.storage.list("reviews") == []
    request["values"]["content"] = valid
    saved = await database(request)
    assert saved["row"]["id"] == 1
    assert database.result["reviewIds"] == [1]


@pytest.mark.asyncio
async def test_database_policy_and_parameterized_query(engine):
    entry = ready(engine, "A 'quoted' note")
    database = ApplicationDatabase(engine.runtime, {}, engine.snapshot())
    for operation in ("insert", "update", "delete"):
        with pytest.raises(ProactiveError, match="cannot"):
            await database({"operation": operation, "table": "entries", "id": entry["id"],
                            "values": {"content": "overwritten"}})
    for sql in ("UPDATE entries SET content='changed'", "DELETE FROM entries",
                "ATTACH DATABASE ':memory:' AS other", "PRAGMA user_version=0",
                "CREATE TABLE extra(id)", "SELECT load_extension('invalid')"):
        with pytest.raises(ProactiveError):
            await database({"operation": "query", "sql": sql})
    result = await database({"operation": "query", "sql": "SELECT * FROM entries WHERE content=?",
                             "parameters": [entry["content"]]})
    assert result["rows"][0]["content"] == entry["content"]
    tagged = engine.storage.create("entries", {"content": "Tagged", "tags": ["reading"]})
    result = await database({"operation": "query", "sql": (
        "SELECT e.* FROM entries e, json_each(e.tags) tag WHERE tag.value=?"),
        "parameters": ["reading"]})
    assert result["rows"][0]["id"] == tagged["id"]
    assert engine.storage.get("entries", entry["id"]) == entry
    for field in ("id", "row_version", "created_at"):
        with pytest.raises(ProactiveError):
            await database({"operation": "insert", "table": "goals",
                            "values": {"title": "Test", field: 1}})


@pytest.mark.asyncio
async def test_cancelled_database_call_retains_committed_receipt(engine, monkeypatch):
    database = ApplicationDatabase(engine.runtime, {}, {})
    admitted, release = threading.Event(), threading.Event()
    original = engine.storage._commit
    def pause(db):
        if db.execute("SELECT 1 FROM topics WHERE name='Admitted'").fetchone():
            admitted.set()
            assert release.wait(3)
        original(db)
    monkeypatch.setattr(engine.storage, "_commit", pause)
    call = asyncio.create_task(database({"operation": "insert", "table": "topics", "values": {"name": "Admitted"}}))
    assert await asyncio.to_thread(admitted.wait, 2)
    call.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert engine.storage.list("topics")[0]["name"] == "Admitted"
    assert database.result["topicIds"] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["insert", "update"])
async def test_generated_goal_description_rejects_overflow_and_accepts_rewrite(engine, operation):
    limit = GOAL_DESCRIPTION_MAX_CHARS
    exact = "保留目标意图与背景".ljust(limit - 1, "字") + "。"
    too_long = exact + " "
    entry = ready(engine, "为记事本完善自动生成的目标说明。" * 30)
    trigger = Trigger(trigger_reason="record_persisted", trigger_content=content([entry])).checked()
    task = GoalStrategy().build_task(trigger)
    assert f"at most {limit} characters, including spaces" in task["instructions"]
    database = ApplicationDatabase(engine.runtime, task, {"entries": [entry]})
    store = engine.storage
    request = {"operation": operation, "table": "goals", "values": {"content": too_long}}
    if operation == "insert":
        request["values"]["title"] = "完善目标说明"
        request["initial_todo"] = {"title": "验证生成结果", "content": too_long}
        request["source_entry_ids"] = [entry["id"]]
    else:
        goal = store.create("goals", {"title": "完善目标说明", "content": too_long})
        request["id"] = goal["id"]
        renamed = await database({**request, "values": {"title": "压缩目标说明"},
                                   "expected_row_version": goal["row_version"]})
        assert renamed["row"]["content"] == too_long
        request["expected_row_version"] = renamed["row"]["row_version"]

    before = store.list("goals")
    with pytest.raises(ProactiveError, match=f"Rewrite it in at most {limit} characters") as failure:
        await database(request)
    assert failure.value.code == "goal_description_too_long"
    assert store.list("goals") == before
    assert store.list("goal_progress") == []

    request["values"]["content"] = exact
    saved = await database(request)
    assert saved["row"]["content"] == exact
    assert store.get("goals", saved["row"]["id"])["content"] == exact
    if operation == "insert":
        assert saved["initial_todo"]["content"] == too_long


@pytest.mark.asyncio
async def test_generated_partial_progress_activates_pending_goal(engine):
    database = ApplicationDatabase(engine.runtime, {}, {})
    async def insert(table, values):
        return (await database({"operation": "insert", "table": table, "values": values}))["row"]
    goal = await insert("goals", {"title": "Practice"})
    await insert("goal_progress", {
        "progress_type": "todo", "parent_id": goal["id"], "title": "Remaining work",
    })
    assert engine.storage.get("goals", goal["id"])["lifecycle"] == "pending"
    await insert("goal_progress", {
        "progress_type": "todo", "parent_id": goal["id"], "title": "Already done",
        "status": "done",
    })
    assert engine.storage.get("goals", goal["id"])["lifecycle"] == "active"


@pytest.mark.asyncio
async def test_direct_goal_progress_updates_all_business_fields_and_recomputes(engine):
    database = ApplicationDatabase(engine.runtime, {}, {})
    goal = (await database({"operation": "insert", "table": "goals", "values": {"title": "Read"}}))["row"]
    todo = (await database({"operation": "insert", "table": "goal_progress", "values": {
        "progress_type": "todo", "parent_id": goal["id"], "title": "Try"}}))["row"]
    changes = {"title": "Try once", "content": "With a short example", "status": "done",
               "scheduled_date": "2026-11-06", "estimated_hours": 0.25, "position": 2,
               "completed_at": "2026-11-06 10:00:00"}
    updated = (await database({"operation": "update", "table": "goal_progress", "id": todo["id"],
                              "expected_row_version": todo["row_version"], "values": changes}))["row"]
    assert all(updated[k] == v for k, v in changes.items())
    assert engine.storage.get("goals", goal["id"])["lifecycle"] == "completed"
    with pytest.raises(ProactiveError, match="edited"):
        await database({"operation": "update", "table": "goal_progress", "id": todo["id"],
                        "expected_row_version": todo["row_version"], "values": {"content": "stale"}})
    await database({"operation": "update", "table": "goal_progress", "id": todo["id"],
                    "values": {"status": "todo"}})
    assert engine.storage.get("goal_progress", todo["id"])["status"] == "todo"
    assert engine.storage.get("goals", goal["id"])["lifecycle"] == "active"
    with pytest.raises(ProactiveError):
        await database({"operation": "update", "table": "goals", "id": goal["id"],
                        "values": {"lifecycle": "paused"}})


@pytest.mark.asyncio
async def test_application_names_and_native_file_updates(engine):
    entry = ready(engine, "A note")
    database = ApplicationDatabase(engine.runtime, {}, engine.snapshot())
    topic = (await save_topic(database, [entry], "阅读笔记"))["row"]
    assert Path(topic["content_path"]) == engine.storage.root / "topics/阅读笔记.md"
    renamed = (await database({"operation": "update", "table": "topics", "id": topic["id"],
                               "values": {"name": "阅读方法"}}))["row"]
    assert Path(renamed["content_path"]).name == "阅读方法.md"
    assert not Path(topic["content_path"]).exists()
    assert engine.storage.related_entries("topic", topic["id"]) == [entry]
    goal = await database({"operation": "insert", "table": "goals", "values": {"title": "Learn"}})
    for column in ("overview_plan_path", "detailed_plan_path"):
        write_native_file(engine.storage.root, goal["file_paths"][column], "# Existing plan")
        await database({"operation": "update", "table": "goals", "id": goal["row"]["id"],
                        "values": {column: goal["file_paths"][column]}})
    changed = await database({"operation": "update", "table": "goals", "id": goal["row"]["id"],
                              "values": {"title": "Learn by doing", "content": "Practice"}})
    assert Path(changed["row"]["overview_plan_path"]).parent.name == "Learn by doing"
    assert not (engine.storage.root / "goals/Learn").exists()
    assert engine.storage.read_file("goals", goal["row"]["id"], "detailed") == "# Existing plan"
    for name in ("../outside", "nested/topic", "nested\\topic", ".", "bad\x00name"):
        with pytest.raises(ProactiveError):
            await database({"operation": "insert", "table": "topics", "values": {"name": name}})
    assert engine.storage.get("entries", entry["id"]) == entry


@pytest.mark.asyncio
async def test_partial_database_write_stops_automatic_retry_and_protects_files(engine):
    entry = ready(engine, "An idea")
    calls = []
    async def agent(task, snapshot, database):
        if task["strategy"] != "TopicStrategy":
            return {}
        calls.append(task)
        response = await database({"operation": "insert", "table": "topics", "values": {"name": "Partial"}})
        write_native_file(engine.storage.root, response["file_paths"]["content_path"], "# Partial")
        assert await engine.runtime.call(engine.storage.cleanup_files) == []
        raise RuntimeError("model failed after a committed write")
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    failed = next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")
    assert failed["status"] == "failed" and len(calls) == 1
    assert failed["result"]["topicIds"] == [1]
    assert (engine.storage.root / "topics/Partial.md").is_file()
    assert engine.storage._production_writers == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("table,field,column,kind,filename", [
    ("topics", "name", "content_path", "content", "content.md"),
    ("goals", "title", "overview_plan_path", "overview", "overview.md"),
    ("goals", "title", "detailed_plan_path", "detailed", "detailed.md"),
])
async def test_native_content_registration_ignores_unreferenced_legacy_files(
        engine, table, field, column, kind, filename):
    database = ApplicationDatabase(engine.runtime, {}, {})
    response = await database({"operation": "insert", "table": table, "values": {field: "Current"}})
    object_id = response["row"]["id"]
    legacy = engine.storage.files.directory(f"{table}/{object_id}") / filename
    legacy.write_text("# Unrelated legacy content", encoding="utf-8")
    target = Path(response["file_paths"][column])
    write_native_file(engine.storage.root, str(target), "# Current content")

    saved = await database({"operation": "update", "table": table, "id": object_id,
                            "values": {column: str(target)}})

    assert saved["row"][column] == str(target)
    assert engine.storage.read_file(table, object_id, kind) == "# Current content"
    assert legacy.read_text(encoding="utf-8") == "# Unrelated legacy content"
    if table == "topics":
        from siada.services.proactive.business_services.topics import TopicService
        detail = TopicService(engine.storage).content(object_id)
        assert detail["status"] == "ready"
        assert detail["content"] == "# Current content"
    engine.storage.initialize()
    assert engine.storage.read_file(table, object_id, kind) == "# Current content"


@pytest.mark.parametrize("table,field,column,filename", [
    ("topics", "name", "content_path", "content.md"),
    ("goals", "title", "overview_plan_path", "overview.md"),
])
def test_unreferenced_legacy_files_are_not_migrated_on_restart_or_rename(
        tmp_path, table, field, column, filename):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    row = store.create(table, {field: "Current"})
    legacy = store.files.directory(f"{table}/{row['id']}") / filename
    legacy.write_text("# Unrelated legacy content", encoding="utf-8")

    store.initialize()
    store.update(table, row["id"], {field: "Renamed"},
                 expected_row_version=store.get(table, row["id"]).get("row_version"))

    assert store.get(table, row["id"])[column] is None
    assert legacy.read_text(encoding="utf-8") == "# Unrelated legacy content"
    assert not (store.root / "topics/Current.md").exists()
    assert not (store.root / "topics/Renamed.md").exists()
    assert not (store.root / "goals/Current").exists()
    assert not (store.root / "goals/Renamed").exists()


def test_existing_id_directories_migrate_idempotently_and_keep_relations(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    entry = store.create("entries", {"content": "Kept note"})
    topic = store.create("topics", {"name": "Kept topic"})
    goal = store.create("goals", {"title": "Kept goal"})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    old_topic = store.files.directory(f"topics/{topic['id']}") / "content.md"
    old_goal = store.files.directory(f"goals/{goal['id']}") / "overview.md"
    old_topic.write_text("# Kept topic", encoding="utf-8")
    old_goal.write_text("# Kept plan", encoding="utf-8")
    with store.transaction() as db:
        db.write("UPDATE topics SET content_path=? WHERE id=?", (str(old_topic), topic["id"]))
        db.write("UPDATE goals SET overview_plan_path=? WHERE id=?", (str(old_goal), goal["id"]))
    store.initialize()
    store.initialize()
    assert store.get("entries", entry["id"]) == entry
    assert store.related_entries("topic", topic["id"]) == [entry]
    assert store.read_file("topics", topic["id"], "content") == "# Kept topic"
    assert store.read_file("goals", goal["id"], "overview") == "# Kept plan"
    assert not old_topic.parent.exists() and not old_goal.parent.exists()
    assert Path(store.get("topics", topic["id"])["content_path"]).name == "Kept topic.md"
    assert Path(store.get("goals", goal["id"])["overview_plan_path"]).parent.name == "Kept goal"


def test_rename_commit_failure_restores_name_path_and_body(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    topic = store.create("topics", {"name": "Before"})
    previous = store.publish_file("topics", topic["id"], "content", "# Preserved")
    original = store._commit
    def fail(db):
        if db.execute("SELECT 1 FROM topics WHERE name='After'").fetchone():
            raise sqlite3.OperationalError("injected commit failure")
        original(db)
    monkeypatch.setattr(store, "_commit", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.update("topics", topic["id"], {"name": "After"})
    assert store.get("topics", topic["id"]) == previous
    assert store.read_file("topics", topic["id"], "content") == "# Preserved"
    assert not (store.root / "topics/After.md").exists()
    assert not list(store.root.glob("tmp/application-move-*"))


@pytest.mark.parametrize("committed", [False, True])
def test_crashed_name_move_recovers_from_actual_database_state(tmp_path, committed):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    topic = store.create("topics", {"name": "Before"})
    saved = store.publish_file("topics", topic["id"], "content", "# Preserved")
    source, target = Path(saved["content_path"]), store.root / "topics/After.md"
    directory = store.files.directory("tmp/application-move-crash")
    (directory / "manifest.json").write_text(encode({
        "table": "topics", "id": topic["id"], "expected": {"name": "After", "content_path": str(target)},
        "moves": [{"source": str(source.relative_to(store.root)), "target": str(target.relative_to(store.root))}],
    }), encoding="utf-8")
    os.replace(source, target)
    if committed:
        with store.transaction() as db:
            db.write("UPDATE topics SET name='After',content_path=? WHERE id=?", (str(target), topic["id"]))
    recover_application_moves(store)
    assert store.read_file("topics", topic["id"], "content") == "# Preserved"
    assert target.exists() == committed and source.exists() != committed
    assert not directory.exists()


def test_same_named_goals_have_separate_readable_plan_directories(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    a = store.create("goals", {"title": "Read"})
    b = store.create("goals", {"title": "Read"})
    for goal in (a, b):
        saved = store.publish_file("goals", goal["id"], "overview", f"# Plan {goal['id']}",
                                   expected_row_version=goal["row_version"])
        assert Path(saved["overview_plan_path"]).parent.name.startswith("Read")
    with pytest.raises(ProactiveError, match="owns"):
        store.create("goals", {"title": f"Read ({b['id']})"})
    store.initialize()
    assert store.read_file("goals", a["id"], "overview") != store.read_file("goals", b["id"], "overview")
    path_b = store.get("goals", b["id"])["overview_plan_path"]
    store.delete("goals", a["id"], expected_row_version=store.get("goals", a["id"])["row_version"])
    assert store.read_file("goals", b["id"], "overview") == f"# Plan {b['id']}"
    store.initialize()
    assert store.get("goals", b["id"])["overview_plan_path"] == path_b