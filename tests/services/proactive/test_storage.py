"""Real temporary SQLite/files; all fault injection occurs at publication boundaries."""

import copy
import json
import os
import sqlite3
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest

from siada.services.proactive.models import ProactiveError, source_id
from siada.services.proactive.db.database import SCHEMA_VERSION
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.legacy_runtime import seed_legacy_runtime, sqlite_fixture


@pytest.fixture
def store(tmp_path):
    storage = ProactiveStorage(tmp_path / "live")
    storage.initialize()
    return storage


def hierarchy(store):
    goal = store.create("goals", {"title": "Learn a new skill"})
    todo = store.create("goal_progress", {
        "progress_type": "todo", "parent_id": goal["id"], "title": "Try it",
    }, expected_versions=parents(store, goal["id"]))
    return goal["id"], todo["id"]


def parents(store, goal_id):
    goal = store.get("goals", goal_id)
    return {("goals", goal["id"]): goal["row_version"]}


def card(entry_id):
    return f"# An experience\n\nA first attempt\n\n[Original words](#journal/{entry_id})"


def review_values(entry_id):
    return {"review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20", "content": card(entry_id)}


def test_initialization_schema_identity_and_reconnect(store):
    entry = store.create("entries", {"content": "first attempt"})
    assert entry["id"] == 1 and entry["occurred_time"] is None
    assert entry["tags"] == [] and entry["recording_session_path"] is None
    assert store.create("topics", {"name": " Reading "})["id"] == 1
    store.delete("entries", entry["id"])
    assert store.create("entries", {"content": "second attempt"})["id"] == 2
    reconnected = ProactiveStorage(store.root.parent)
    reconnected.initialize()
    assert reconnected.get("entries", 2)["content"] == "second attempt"
    with store.transaction(write=False) as db:
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert db.scalar("PRAGMA foreign_keys") == 1
        assert db.scalar("PRAGMA journal_mode") == "wal"
        names = {row["name"] for row in db.all("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"entries", "topics", "reviews", "goals", "goal_progress", "application_entry_relations"} <= names
        assert {"captured_notes", "markdown_imports"} <= names
        assert not {"requests", "runs", "production_entries"} & names
        assert "storage_metadata" not in names
        assert len(names - {"sqlite_sequence"}) == 11


def test_v18_upgrade_adds_markdown_imports(store):
    entry = store.create("entries", {"content": "Existing note"})
    with sqlite_fixture(store) as db:
        db.execute("DROP TABLE markdown_imports")
        db.execute("PRAGMA user_version=18")
    store.initialize()
    with store.transaction(write=False) as db:
        assert db.scalar("SELECT count(*) FROM markdown_imports") == 0
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
    assert store.get("entries", entry["id"]) == entry


def test_v19_rebuild_preserves_image_metadata_relations_and_deleted_ids(store):
    from siada.services.proactive.db.database import _entries_schema

    entry = store.create("entries", {"content": "original"})
    with store.transaction() as db:
        db.write("INSERT INTO markdown_imports VALUES (?, 'original', '{}')", (entry['id'],))
        db.write("INSERT INTO captured_notes(entry_id,request_id,kind) VALUES (?, 'capture', 'text')", (entry['id'],))
    # Reconstruct the previous constraint, not just the version marker.
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("CREATE TEMP TABLE previous AS SELECT * FROM entries")
        db.execute("DROP TABLE entries")
        db.execute(_entries_schema().replace('BETWEEN 1 AND 100000', 'BETWEEN 1 AND 10000'))
        db.execute("INSERT INTO entries SELECT * FROM previous")
        db.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='entries'")
        db.execute("CREATE INDEX entries_created ON entries(create_time,id)")
        db.execute("PRAGMA user_version=19")
        db.commit()
    store.initialize()
    assert store.get('entries', entry['id']) == entry
    assert store.create('entries', {'content': '字' * 100_000})['id'] == 100
    with store.transaction(write=False) as db:
        assert db.all('PRAGMA foreign_key_check') == []
        assert db.scalar('SELECT original FROM markdown_imports') == 'original'
        assert db.scalar('SELECT kind FROM captured_notes') == 'text'
        assert db.scalar("SELECT 1 FROM sqlite_schema WHERE name='entries_created'")


def test_v20_upgrade_retains_history_and_defaults_new_notes_to_pending(store):
    older = store.create("entries", {"content": "Saved before application status tracking"})
    with sqlite_fixture(store) as db:
        db.execute("DROP INDEX idx_entries_generation")
        db.execute("ALTER TABLE entries DROP COLUMN application_generation_available_at")
        db.execute("ALTER TABLE entries DROP COLUMN application_generation_status")
        db.execute("PRAGMA user_version=20")
    store.initialize()
    assert store.get("entries", older["id"]) == older
    note = store.create("entries", {"content": "Saved after the upgrade"})
    store.initialize()
    with store.transaction(write=False) as db:
        for entry_id, expected in ((older["id"], "completed"), (note["id"], "pending")):
            assert db.scalar("SELECT application_generation_status FROM entries WHERE id=?", (entry_id,)) == expected


def test_v16_upgrade_keeps_existing_entries_and_adds_capture_storage(store):
    note = store.create("entries", {"content": "Existing note"})
    with sqlite_fixture(store) as db:
        db.execute("DROP TABLE captured_notes")
        db.execute("PRAGMA user_version=16")

    reconnected = ProactiveStorage(store.root.parent)
    reconnected.initialize()
    reconnected.initialize()
    assert reconnected.get("entries", note["id"]) == note
    with reconnected.transaction(write=False) as db:
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert db.scalar("SELECT count(*) FROM captured_notes") == 0


@pytest.mark.parametrize("legacy_schema", ["desktop", "recording_images"])
def test_v17_upgrade_combines_journal_schemas(store, legacy_schema):
    note = store.create("entries", {"content": "Existing note"})
    image_url = "/api/recording-images/00000000-0000-4000-8000-000000000001/1.png"
    with sqlite_fixture(store) as db:
        if legacy_schema == "desktop":
            db.execute("ALTER TABLE entries DROP COLUMN images")
            db.execute(
                "INSERT INTO captured_notes(entry_id,request_id,kind,name,media_type,data) VALUES (?,?,?,?,?,?)",
                (note["id"], "capture", "file", "note.txt", "application/octet-stream", b"attachment"),
            )
        else:
            db.execute("DROP TABLE captured_notes")
            db.execute("UPDATE entries SET images=? WHERE id=?", (json.dumps([image_url]), note["id"]))
        db.execute("PRAGMA user_version=17")

    reconnected = ProactiveStorage(store.root.parent)
    reconnected.initialize()
    reconnected.initialize()
    assert reconnected.get("entries", note["id"]) == {
        **note, "images": [] if legacy_schema == "desktop" else [image_url],
    }
    with sqlite_fixture(reconnected, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        attachments = db.execute("SELECT entry_id,data FROM captured_notes").fetchall()
        assert [tuple(row) for row in attachments] == (
            [(note["id"], b"attachment")] if legacy_schema == "desktop" else []
        )


def test_delete_topic_removes_markdown_only_after_database_commit(store, monkeypatch):
    topic_id = store.create("topics", {"name": "Reading"})["id"]
    saved = store.publish_file("topics", topic_id, "content", "Saved topic Markdown.")
    content_path = Path(saved["content_path"])
    note = store.create("entries", {"content": "Original note"})
    relation = store.relate({"application_type": "topic", "application_id": topic_id, "entry_id": note["id"]})

    def fail_commit(_db):
        assert not content_path.exists()
        raise sqlite3.OperationalError("injected commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_commit", fail_commit)
        with pytest.raises(sqlite3.OperationalError, match="injected commit failure"):
            store.delete("topics", topic_id)

    assert store.read_file("topics", topic_id, "content") == "Saved topic Markdown."
    assert store.get("application_entry_relations", relation["id"]) == relation

    store.delete("topics", topic_id)

    assert not content_path.exists()
    assert not list((store.root / "tmp").glob("application-move-*"))
    assert store.list("topics") == []
    assert store.list("application_entry_relations") == []
    assert store.get("entries", note["id"]) == note


def test_new_database_creates_current_schema_without_migrations(tmp_path, monkeypatch):
    from siada.services.proactive.db import database

    def unexpected_migration(*args):
        pytest.fail("New databases must not run historical migrations")

    for name in ("_migrate_v1", "_single_relations", "_export_legacy_recordings", "_direct_todos"):
        monkeypatch.setattr(database, name, unexpected_migration)
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    goal_id, todo_id = hierarchy(storage)
    with storage.transaction(write=False) as db:
        schemas = {row["name"]: row["sql"] for row in db.all(
            "SELECT name,sql FROM sqlite_master WHERE sql IS NOT NULL")}
        assert all("milestone" not in sql.lower() for sql in schemas.values())
        assert not {"direct_todos", "direct_relations", "flattened_todos"} & schemas.keys()
        assert db.all("PRAGMA foreign_key_check") == []
    storage.initialize()
    assert storage.get("goal_progress", todo_id)["parent_id"] == goal_id


def test_new_database_creation_failure_rolls_back_and_can_retry(tmp_path, monkeypatch):
    from siada.services.proactive.db import database

    path = tmp_path / "schema.sqlite3"
    connect = sqlite3.connect

    def fail_version_update(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, name, value, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_PRAGMA and name == "user_version"
                          and value == str(SCHEMA_VERSION) else sqlite3.SQLITE_OK)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(database.sqlite3, "connect", fail_version_update)
        with pytest.raises(sqlite3.DatabaseError):
            database.initialize(path)
    with connect(path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 0
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == []
    db = database.initialize(path)
    try:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        db.close()


def test_v9_metadata_removal_rolls_back_and_preserves_business(store, tmp_path, monkeypatch):
    entry = store.create("entries", {"content": "first attempt", "occurred_time": "2026-10-20 12:00:00"})
    topic = store.create("topics", {"name": "Topic"})
    store.publish_file("topics", topic["id"], "content", "# Topic")
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    goal_id, _ = hierarchy(store)
    goal = store.get("goals", goal_id)
    store.publish_file("goals", goal_id, "overview", "# Plan", expected_row_version=goal["row_version"])
    store.save_review(review_values(entry["id"]), [entry["id"]])
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", "first attempt", 1)
    snapshot = store.snapshot_recording(session_id)
    store.create("entries", {"content": "organized", "record_type": "organized", "recording_session_path": str(snapshot)})
    with sqlite_fixture(store) as db:
        names = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        rows = {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names}
        schema = db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
        db.execute("CREATE TABLE storage_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO storage_metadata VALUES ('root',?)", (str(tmp_path / "unused-root"),))
        db.execute("PRAGMA user_version=9")
    connect = sqlite3.connect
    def fail_version_update(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, name, value, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_PRAGMA and name == "user_version" and value == "10"
                          else sqlite3.SQLITE_OK)
        return db
    with monkeypatch.context() as patch:
        patch.setattr("siada.services.proactive.db.database.sqlite3.connect", fail_version_update)
        with pytest.raises(sqlite3.DatabaseError):
            store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 9
        assert db.execute("SELECT value FROM storage_metadata WHERE key='root'").fetchone()[0] == str(tmp_path / "unused-root")
        assert {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names} == rows
    # This fixture already has the latest progress layout; isolate the v9 removal.
    # Populated historical progress upgrades are exercised in test_goal_migration.
    monkeypatch.setattr("siada.services.proactive.db.database._direct_todos",
                        lambda db: db.execute(f"PRAGMA user_version={SCHEMA_VERSION}"))
    store.initialize()
    store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert db.execute("SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall() == schema
        assert {name: db.execute(f"SELECT * FROM {name} ORDER BY rowid").fetchall() for name in names} == rows
    assert store.read_file("topics", topic["id"], "content") == "# Topic"
    assert store.read_file("goals", goal_id, "overview") == "# Plan"
    assert store.read_recording(snapshot)[0]["content"] == "first attempt"


def test_recovery_rejects_outside_target_and_keeps_publication(store, tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("# Outside")
    write_id = str(uuid.uuid4())
    directory = store.files.directory(f"tmp/{write_id}")
    (directory / "previous").write_text("# Previous")
    with store.transaction() as db:
        db.write("INSERT INTO file_publications VALUES (?,?,1)", (write_id, str(outside)))
    with pytest.raises(ProactiveError) as error:
        store.initialize()
    assert error.value.code == "invalid_file_path"
    assert outside.read_text() == "# Outside"
    assert (directory / "previous").read_text() == "# Previous"
    with store.transaction(write=False) as db:
        assert db.scalar("SELECT 1 FROM file_publications WHERE write_id=?", (write_id,))


def test_runtime_table_migration_preserves_recording_sources_and_rolls_back_on_export_error(store, monkeypatch):
    raw = store.create("entries", {"content": "迁移保留的原话", "occurred_time": "2026-10-20 12:00:00"})
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", raw["content"], 1)
    snapshot = store.snapshot_recording(session_id)
    organized = store.create("entries", {"record_type": "organized", "content": "整理后的内容",
        "recording_session_path": str(snapshot), "occurred_time": "2026-10-20 12:00:00"})
    receipt = store.submit("legacy-recording", "journal_organize", {}, run_kind="recording", scope=session_id,
        run_input={"phase": "summary", "sessionId": session_id, "messages": store.read_recording(snapshot),
                   "sourceIds": [raw["id"]], "sourceContents": [raw["content"]]})
    store.claim_run(receipt["runId"])
    store.complete_run(receipt["runId"], 1, {"entry": organized, "sourceIds": [raw["id"]]})
    waiting_session = str(uuid.uuid4())
    store.submit("legacy-waiting", "journal_create", {}, run_kind="recording", scope=waiting_session,
                 run_input={"sessionId": waiting_session, "messages": [{
                     "sequence": 1, "role": "user", "content": "已接纳但尚未写入文件的文字",
                     "created_at": "2026-10-20 12:00:00"}]})
    seed_legacy_runtime(store, pre_interactive=True, pre_summary=True)
    original = type(store.files).save_sources
    def fail(*args):
        raise OSError("synthetic source export failure")
    monkeypatch.setattr(type(store.files), "save_sources", fail)
    reconnected = ProactiveStorage(store.root.parent)
    with pytest.raises(OSError):
        reconnected.initialize()
    with store.transaction(write=False) as db:
        assert db.scalar("PRAGMA user_version") == 6
        assert db.scalar("SELECT 1 FROM runs WHERE run_id=?", (receipt["runId"],))
        assert db.scalar("SELECT count(*) FROM entries") == 2
    monkeypatch.setattr(type(store.files), "save_sources", original)
    reconnected.initialize()
    reconnected.initialize()
    assert reconnected.files.read_sources(snapshot) == [raw["id"]]
    assert reconnected.read_recording(snapshot)[0]["content"] == raw["content"]
    assert reconnected.read_recording(reconnected.files.session_path(waiting_session))[0]["content"] == "已接纳但尚未写入文件的文字"
    from siada.services.proactive.reviews import ReviewService
    with reconnected.transaction(write=False) as db:
        assert ReviewService(reconnected).expand(db, organized["id"]) == {raw["id"], organized["id"]}
        assert not db.scalar("SELECT 1 FROM sqlite_master WHERE name IN ('requests','runs')")
    assert reconnected.run_records() == []
    with pytest.raises(ProactiveError):
        reconnected.request("legacy-recording")


@pytest.mark.parametrize("values", [
    {"content": ""}, {"content": "x", "record_type": "unknown"},
    {"content": "x", "tags": [" "]}, {"content": "x", "tags": [1]},
    {"content": "x", "occurred_time": "2026-02-30 10:00:00"},
    {"content": "x", "occurred_time": "2026-2-01 10:00:00"},
    {"content": "x", "create_time": ""}, {"content": "x", "important": 2},
    {"content": "x", "important_meaning": "x" * 10001}, {"content": "x", "extra": 1},
    {"content": "x", "record_type": "organized"},
    {"content": "x", "recording_session_path": "/outside.jsonl"},
])
def test_invalid_entry_does_not_write(store, values):
    with pytest.raises(ProactiveError):
        store.create("entries", values)
    assert store.list("entries") == []


@pytest.mark.parametrize("value", ["01", "0", "+1", "-1", "1.0", " 1", "１", str(2**63), 1])
def test_source_id_boundary(value):
    with pytest.raises(ProactiveError):
        source_id(value)


def test_tags_meaning_and_current_row(store):
    entry = store.create("entries", {"content": "original", "tags": [" a ", "a", "b"], "important": True, "important_meaning": "Keep this"})
    assert entry["tags"] == ["a", "b"]
    changed = store.update("entries", entry["id"], {"important": False, "content": "edited"})
    assert changed["important_meaning"] == "Keep this"
    assert changed["create_time"] == entry["create_time"]
    assert changed["record_type"] == "raw"
    with pytest.raises(ProactiveError):
        store.update("entries", entry["id"], {"create_time": "2026-01-01 00:00:00"})


def test_invalid_parents_and_missing_parent_versions(store):
    goal_id, todo_id = hierarchy(store)
    with pytest.raises(ProactiveError):
        store.create("goal_progress", {"progress_type": "todo", "parent_id": 999, "title": "Invalid"}, expected_versions=parents(store, goal_id))
    with pytest.raises(ProactiveError):
        store.create("goal_progress", {"progress_type": "milestone", "parent_id": goal_id, "title": "Stale"})
    with pytest.raises(ProactiveError):
        store.update("goal_progress", todo_id, {"status": "done"},
                     expected_row_version=store.get("goal_progress", todo_id)["row_version"])
    with pytest.raises(ProactiveError):
        store.create("goals", {"title": "Already done", "lifecycle": "completed"})


def test_move_delete_hierarchy_cleans_relations_and_recomputes(store):
    goal_id, todo_id = hierarchy(store)
    goal2, other_todo = hierarchy(store)
    todo = store.get("goal_progress", todo_id)
    store.update("goal_progress", todo_id, {"parent_id": goal2}, expected_row_version=todo["row_version"],
                 expected_versions={**parents(store, goal_id), **parents(store, goal2)})
    assert not store.goal_detail(goal_id)["todos"]
    assert len(store.goal_detail(goal2)["todos"]) == 2
    entry = store.create("entries", {"content": "first attempt"})
    store.relate({"application_type": "todo", "application_id": todo_id, "entry_id": entry["id"]},
                 expected_versions={**parents(store, goal2), ("goal_progress", todo_id): store.get("goal_progress", todo_id)["row_version"]})
    store.delete("goal_progress", todo_id, expected_row_version=store.get("goal_progress", todo_id)["row_version"],
                 expected_versions=parents(store, goal2))
    assert [t["id"] for t in store.goal_detail(goal2)["todos"]] == [other_todo]
    assert [(r["application_type"], r["application_id"]) for r in store.list("application_entry_relations")] == [("goal", goal2)]
    with pytest.raises(ProactiveError):
        store.get("goal_progress", todo_id)
    store.delete("goals", goal2, expected_row_version=store.get("goals", goal2)["row_version"])
    assert store.get("entries", entry["id"])
    with store.transaction(write=False) as db:
        assert db.scalar("SELECT count(*) FROM goal_progress WHERE parent_id=?", (goal2,)) == 0


def test_typed_relations_dedup_and_deletion(store):
    entry = store.create("entries", {"content": "first attempt"})
    topic = store.create("topics", {"name": "One"})
    other = store.create("topics", {"name": "Two"})
    relation = {"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]}
    saved = store.relate(relation)
    assert store.relate(relation) == saved
    with pytest.raises(ProactiveError):
        store.relate({**relation, "relation_type": "evidence"})
    goal_id, _ = hierarchy(store)
    with pytest.raises(ProactiveError):
        store.relate({"application_type": "todo", "application_id": 999, "entry_id": entry["id"]}, expected_versions=parents(store, goal_id))
    with pytest.raises(ProactiveError):
        store.relate({**relation, "application_id": other["id"]})
    assert len(store.related_entries("topic", topic["id"])) == 1
    assert len(store.list("application_entry_relations")) == 1
    store.delete("entries", entry["id"])
    assert store.related_entries("topic", topic["id"]) == []


@pytest.mark.parametrize("content", ["", "  ", "\x00", "[bad](#journal/01)", "[bad](#journal/999)", []])
def test_review_prose_and_sources_reject_bad_content(store, content):
    entry = store.create("entries", {"content": "first attempt", "occurred_time": "2026-10-20 12:00:00"})
    values = review_values(entry["id"])
    values["content"] = content
    with pytest.raises(ProactiveError):
        store.save_review(values, [entry["id"]])
    assert store.list("reviews") == []


def test_review_period_sources_identity_and_source_deletion(store):
    entry = store.create("entries", {"content": "first attempt", "occurred_time": "2026-10-20 12:00:00"})
    values = review_values(entry["id"])
    review = store.save_review(values, [entry["id"], entry["id"]])
    assert len(store.list("application_entry_relations")) == 1
    values["content"] = "Changed understanding"
    revised = store.save_review(values, [entry["id"]])
    assert revised["id"] == review["id"] and revised["create_time"] == review["create_time"]
    with pytest.raises(ProactiveError):
        store.save_review({**values, "end_date": "2026-10-21"}, [entry["id"]])
    future = store.create("entries", {"content": "first attempt", "occurred_time": "2026-10-21 12:00:00"})
    with pytest.raises(ProactiveError):
        store.save_review(review_values(future["id"]), [future["id"]])
    store.delete("entries", entry["id"])
    assert store.list("reviews")[0] == revised
    assert store.list("application_entry_relations") == []


def test_jsonl_idempotency_tail_snapshot_and_corruption(store):
    session_id = str(uuid.uuid4())
    first = store.append_recording(session_id, "user", "first attempt", 1)
    assert store.append_recording(session_id, "user", "first attempt", 1) == first
    with pytest.raises(ProactiveError):
        store.append_recording(session_id, "user", "different", 1)
    snapshot = store.snapshot_recording(session_id)
    assert store.cleanup_files() == []  # publisher still owns this uncommitted file
    entry = store.create("entries", {"content": "organized result", "record_type": "organized", "recording_session_path": str(snapshot)})
    store.append_recording(session_id, "assistant", "What happened next?", 2)
    path = store.files.session_path(session_id)
    with path.open("ab") as stream:
        stream.write(b'{"sequence":')
    assert len(store.read_recording(path)) == 2
    store.append_recording(session_id, "user", "More details", 3)
    assert len(store.read_recording(path)) == 3
    assert len(store.read_recording(snapshot)) == 1
    store.cleanup_files()
    store.delete("entries", entry["id"])
    assert str(snapshot) in store.cleanup_files()
    with path.open("wb") as stream:
        stream.write(b'{"bad":true}\n')
    with pytest.raises(ProactiveError, match="corrupt"):
        store.read_recording(path)
    assert path.read_bytes() == b'{"bad":true}\n'


def test_file_paths_reject_wrong_owner_and_symlink(store, tmp_path):
    topic = store.create("topics", {"name": "Topic"})
    outside = tmp_path / "outside.md"
    outside.write_text("private")
    (store.root / "topics" / "Topic.md").symlink_to(outside)
    with pytest.raises(ProactiveError):
        store.publish_file("topics", topic["id"], "content", "Text")
    with pytest.raises(ProactiveError):
        store.update("topics", topic["id"], {"content_path": str(outside)})
    with pytest.raises(ProactiveError):
        store.create("entries", {"content": "organized", "record_type": "organized", "recording_session_path": "relative.jsonl"})
    assert outside.read_text() == "private"


def test_fixed_file_failure_restores_previous_and_version(store, monkeypatch):
    goal = store.create("goals", {"title": "Goal"})
    first = store.publish_file("goals", goal["id"], "overview", "# Old plan", expected_row_version=goal["row_version"])
    original_commit = store._commit
    def fail_publication(db):
        if db.execute("SELECT overview_plan_path,row_version FROM goals WHERE id=?", (goal["id"],)).fetchone()["row_version"] == first["row_version"] + 1:
            raise sqlite3.OperationalError("injected commit failure")
        original_commit(db)
    monkeypatch.setattr(store, "_commit", fail_publication)
    with pytest.raises(sqlite3.OperationalError):
        store.publish_file("goals", goal["id"], "overview", "# New plan", expected_row_version=first["row_version"])
    assert store.read_file("goals", goal["id"], "overview") == "# Old plan"
    assert store.get("goals", goal["id"]) == first
    with store.transaction(write=False) as db:
        assert db.scalar("SELECT count(*) FROM file_publications") == 0


def test_first_file_replace_failure_leaves_no_reference(store, monkeypatch):
    topic = store.create("topics", {"name": "Topic"})
    original_replace = os.replace
    def fail_replace(source, target):
        if target.name == "Topic.md":
            raise OSError("injected publication failure")
        original_replace(source, target)
    monkeypatch.setattr("siada.services.proactive.storage.os.replace", fail_replace)
    with pytest.raises(OSError):
        store.publish_file("topics", topic["id"], "content", "# Topic")
    assert store.get("topics", topic["id"])["content_path"] is None
    assert not (store.root / "topics" / "Topic.md").exists()


def test_crash_journal_recovery_and_backup_preserve_fixed_paths(store, tmp_path):
    from tests.services.proactive.legacy_runtime import remove_interactive_columns
    topic = store.create("topics", {"name": "Topic"})
    saved = store.publish_file("topics", topic["id"], "content", "# Old")
    target = store.root / "topics" / "Topic.md"
    write_id = str(uuid.uuid4())
    directory = store.files.directory(f"tmp/{write_id}")
    (directory / "previous").write_text("# Old")
    with sqlite_fixture(store) as db:
        remove_interactive_columns(db, pre_summary=True)
        db.execute("INSERT INTO file_publications VALUES (?,?,1)", (write_id, str(target)))
        db.execute("CREATE TABLE storage_metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        db.execute("INSERT INTO storage_metadata VALUES ('root',?)", (str(store.root),))
        db.execute("PRAGMA user_version=9")
    target.write_text("# Uncommitted replacement")
    store.initialize()
    assert store.read_file("topics", topic["id"], "content") == "# Old"
    assert store.get("topics", topic["id"]) == saved
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", "first attempt", 1)
    snapshot = store.snapshot_recording(session_id)
    entry = store.create("entries", {"content": "organized", "record_type": "organized", "recording_session_path": str(snapshot)})
    backup = store.backup(tmp_path / "backup")
    with sqlite3.connect(backup / "proactive.sqlite3") as db:
        assert db.execute("SELECT content_path FROM topics WHERE id=?", (topic["id"],)).fetchone()[0] == str(target)
        assert db.execute("SELECT recording_session_path FROM entries WHERE id=?", (entry["id"],)).fetchone()[0] == str(snapshot)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='storage_metadata'").fetchone()
        assert db.execute("SELECT count(*) FROM file_publications").fetchone()[0] == 0
    assert (backup / target.relative_to(store.root)).read_text() == "# Old"
    assert (backup / snapshot.relative_to(store.root)).read_bytes() == snapshot.read_bytes()
    assert (backup / store.files.session_path(session_id).relative_to(store.root)).is_file()
    assert list((backup / "tmp").iterdir()) == []
    store.initialize()
    assert store.read_file("topics", topic["id"], "content") == "# Old"
    assert store.get("entries", entry["id"])["recording_session_path"] == str(snapshot)


def test_atomic_receipt_run_result_and_concurrent_retries(store, monkeypatch):
    def create(transaction):
        return transaction.create("entries", {"content": "first attempt"})
    with ThreadPoolExecutor(max_workers=4) as executor:
        receipts = list(executor.map(
            lambda _: store.submit("same-id", "create", {"content": "first attempt"}, create, run_kind="tags", scope="entry"),
            range(8),
        ))
    assert all(receipt == receipts[0] for receipt in receipts)
    assert len(store.list("entries")) == 1 and len(store.queued_runs()) == 1
    with pytest.raises(ProactiveError):
        store.submit("same-id", "create", {"content": "different"}, create)
    run_id = receipts[0]["runId"]
    store.claim_run(run_id)
    def publish(transaction):
        return transaction.create("topics", {"name": "Generated"})
    original_commit = store._commit
    def fail_completed(db):
        if db.execute("SELECT 1 FROM topics WHERE name='Generated'").fetchone():
            raise sqlite3.OperationalError("injected commit failure")
        original_commit(db)
    monkeypatch.setattr(store, "_commit", fail_completed)
    with pytest.raises(sqlite3.OperationalError):
        store.complete_run(run_id, 1, {}, publish)
    assert store.list("topics") == [] and store.run(run_id)["status"] == "running"
    monkeypatch.setattr(store, "_commit", original_commit)
    result = store.complete_run(run_id, 1, {}, publish)
    assert store.complete_run(run_id, 1, {}, publish) == result
    assert len(store.list("topics")) == 1
    store.recover_runs()
    assert store.queued_runs() == []


def test_receipt_commit_failure_rolls_back_input_and_registration(store, monkeypatch):
    def fail(db):
        raise sqlite3.OperationalError("commit failed")
    monkeypatch.setattr(store, "_commit", fail)
    with pytest.raises(sqlite3.OperationalError):
        store.submit("failed", "create", {}, lambda transaction: transaction.create("entries", {"content": "text"}), run_kind="test", scope="entry")
    monkeypatch.undo()
    assert store.list("entries") == [] and store.queued_runs() == []
    with pytest.raises(ProactiveError):
        store.request("failed")


def test_recovery_marks_started_and_waiting_runs_interrupted(store):
    queued = store.submit("queued", "test", {}, run_kind="test", scope="one")
    running = store.submit("running", "test", {}, run_kind="test", scope="two")
    waiting = store.submit("waiting", "test", {}, run_kind="test", scope="three")
    store.claim_run(running["runId"])
    store.claim_run(waiting["runId"])
    store.require_input(waiting["runId"], 1, {"interactionId": "question", "prompt": "Continue?", "options": ["yes", "no"]})
    recovered = store.recover_runs()
    assert [run["run_id"] for run in recovered] == [queued["runId"]]
    assert store.run(running["runId"])["status"] == "interrupted"
    assert store.run(waiting["runId"])["status"] == "interrupted"
    assert store.run(waiting["runId"])["interaction"]["interactionId"] == "question"
    with pytest.raises(ProactiveError):
        store.complete_run(running["runId"], 1, {})


def test_future_schema_and_sql_constraints(store):
    with store.transaction() as db:
        with pytest.raises(sqlite3.IntegrityError):
            db.write("INSERT INTO entries(record_type,content,create_time,tags) VALUES ('raw','text','2026-10-20 00:00:00','{}')")
        with pytest.raises(sqlite3.IntegrityError):
            db.write("INSERT INTO application_entry_relations(application_type,application_id,entry_id,created_at,updated_at) VALUES ('topic',1,999,'now','now')")
        db.write("PRAGMA user_version=999")
    with pytest.raises(ProactiveError, match="newer"):
        ProactiveStorage(store.root.parent).initialize()


def test_reader_rechecks_canonical_prose_sources(store):
    entry = store.create("entries", {"content": "first attempt", "create_time": "2026-10-20 12:00:00"})
    review = store.save_review(review_values(entry["id"]), [entry["id"]])
    bad = "[bad](#journal/01)"
    with store.transaction() as db:
        db.write("UPDATE reviews SET content=? WHERE id=?", (bad, review["id"]))
    with pytest.raises(ProactiveError):
        store.get("reviews", review["id"])
    with pytest.raises(ProactiveError):
        store.list("reviews")


def test_complete_and_evidence_commit_together_through_shared_commands(store):
    goal_id, todo_id = hierarchy(store)
    todo = store.get("goal_progress", todo_id)
    expected = parents(store, goal_id)
    def complete(transaction):
        updated = transaction.update("goal_progress", todo_id, {"status": "done"},
                                     expected_row_version=todo["row_version"], expected_versions=expected)
        entry = transaction.create("entries", {"content": "Result from the attempt"})
        versions = {
            ("goals", goal_id): transaction.get("goals", goal_id)["row_version"],
            ("goal_progress", todo_id): updated["row_version"],
        }
        relation = transaction.relate({
            "application_type": "todo", "application_id": todo_id,
            "entry_id": entry["id"], "relation_type": "evidence",
        }, expected_versions=versions)
        return {"entry": entry, "relation": relation}
    receipt = store.submit("complete-with-evidence", "complete", {}, complete)
    assert store.submit("complete-with-evidence", "complete", {}, complete) == receipt
    assert store.get("goals", goal_id)["lifecycle"] == "completed"
    assert len(store.related_entries("todo", todo_id)) == 1
    # Editing cannot convert the original row into an organized result.
    with pytest.raises(ProactiveError):
        store.update("entries", receipt["entry"]["id"], {"record_type": "organized"})


def test_cleanup_cannot_delete_file_during_publication(store, monkeypatch):
    topic = store.create("topics", {"name": "Topic"})
    store.publish_file("topics", topic["id"], "content", "# Previous")
    replacement_started = threading.Event()
    release_publication = threading.Event()
    cleanup_started = threading.Event()
    original_commit = store._commit
    def paused_commit(db):
        row = db.execute("SELECT updated_at FROM topics WHERE id=?", (topic["id"],)).fetchone()
        if row and db.execute("SELECT count(*) FROM file_publications").fetchone()[0] == 0:
            target = store.root / "topics" / "Topic.md"
            if target.read_text() == "# Replacement" and not release_publication.is_set():
                replacement_started.set()
                assert release_publication.wait(3)
        original_commit(db)
    monkeypatch.setattr(store, "_commit", paused_commit)
    def cleanup():
        cleanup_started.set()
        return store.cleanup_files()
    with ThreadPoolExecutor(max_workers=2) as executor:
        writer = executor.submit(store.publish_file, "topics", topic["id"], "content", "# Replacement")
        assert replacement_started.wait(3)
        cleaner = executor.submit(cleanup)
        assert cleanup_started.wait(3)
        try:
            assert not cleaner.done()
        finally:
            release_publication.set()
        assert writer.result(3)["content_path"]
        assert cleaner.result(3) == []
    assert store.read_file("topics", topic["id"], "content") == "# Replacement"


def test_unpublished_snapshot_commit_failure_keeps_old_reference(store, monkeypatch):
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", "first attempt", 1)
    first = store.snapshot_recording(session_id)
    entry = store.create("entries", {"record_type": "organized", "content": "First", "recording_session_path": str(first)})
    store.append_recording(session_id, "user", "More detail", 2)
    second = store.snapshot_recording(session_id)
    original_commit = store._commit
    def fail_insert(db):
        if db.execute("SELECT count(*) FROM entries").fetchone()[0] > 1:
            raise sqlite3.OperationalError("injected snapshot commit failure")
        original_commit(db)
    monkeypatch.setattr(store, "_commit", fail_insert)
    with pytest.raises(sqlite3.OperationalError):
        store.create("entries", {"record_type": "organized", "content": "Second", "recording_session_path": str(second)})
    assert store.get("entries", entry["id"])["recording_session_path"] == str(first)
    assert len(store.read_recording(first)) == 1
    store.release_snapshot(second)
    assert str(second) in store.cleanup_files()
    assert first.exists()


def test_text_recording_preserves_snapshot_and_rejects_new_structured_messages(store):
    entry = store.create("entries", {"content": "first attempt"})
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", "first attempt", 1)
    store.append_recording(session_id, "assistant", card(entry["id"]), 2)
    snapshot = store.snapshot_recording(session_id)
    assert store.read_recording(snapshot)[1]["content"] == card(entry["id"])
    bad = {"title": "Retired structured message"}
    with pytest.raises(ProactiveError):
        store.append_recording(session_id, "assistant", bad, 3)
    assert len(store.read_recording(snapshot)) == 2