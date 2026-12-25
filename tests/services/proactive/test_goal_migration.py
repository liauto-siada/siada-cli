"""Real SQLite upgrades and direct todo deletion, with synthetic historical data."""

import sqlite3

import pytest

from siada.services.proactive.db import database
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.test_storage import hierarchy, parents
from tests.services.proactive.legacy_runtime import remove_interactive_columns, sqlite_fixture


def test_v22_retains_todos_versions_and_sequence(tmp_path):
    path = tmp_path / "legacy.db"
    db = database.initialize(path)
    with db:
        db.execute("PRAGMA foreign_keys=OFF")
        db.execute("DROP TABLE goals")
        db.execute("""CREATE TABLE goals (
            id INTEGER PRIMARY KEY AUTOINCREMENT, title TEXT, category TEXT, content TEXT,
            lifecycle TEXT CHECK(lifecycle IN ('pending','active','paused','completed')),
            overview_plan_path TEXT, detailed_plan_path TEXT, row_version INTEGER,
            created_at TEXT, updated_at TEXT)""")
        db.executemany("INSERT INTO goals VALUES (?, 'Goal', NULL, '', ?, NULL, NULL, 5, 'old', 'old')",
                       [(1, "paused"), (2, "active"), (3, "completed"), (4, "pending")])
        db.execute("CREATE INDEX goals_lifecycle ON goals(lifecycle,updated_at,id)")
        db.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='goals'")
        db.execute("""INSERT INTO goal_progress(progress_type,parent_id,title,content,created_at,updated_at)
                      VALUES ('todo',1,'Task','','old','old')""")
        db.execute("PRAGMA user_version=21")
    db.execute("PRAGMA foreign_keys=ON")
    db.set_authorizer(lambda op, name, value, *_: sqlite3.SQLITE_DENY
                      if op == sqlite3.SQLITE_PRAGMA and name == "user_version" and value == "22"
                      else sqlite3.SQLITE_OK)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized"):
        database._retire_goal_pause(db)
    db.set_authorizer(None)
    assert db.execute("PRAGMA user_version").fetchone()[0] == 21
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("SELECT lifecycle FROM goals WHERE id=1").fetchone()[0] == "paused"
    db.close()
    for _ in range(2):
        db = database.initialize(path)
        try:
            assert db.execute("PRAGMA foreign_key_check").fetchall() == []
            assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
            assert db.execute("SELECT parent_id FROM goal_progress").fetchone()[0] == 1
            assert db.execute("SELECT seq FROM sqlite_sequence WHERE name='goals'").fetchone()[0] == 99
            assert [tuple(row) for row in db.execute(
                "SELECT lifecycle,row_version,updated_at FROM goals INDEXED BY goals_lifecycle ORDER BY id"
            )] == [("active", 6, "old"), ("active", 5, "old"), ("completed", 5, "old"), ("pending", 5, "old")]
            with pytest.raises(sqlite3.IntegrityError):
                db.execute("UPDATE goals SET lifecycle='paused' WHERE id=1")
        finally:
            db.close()


def legacy_store(tmp_path, monkeypatch, version=10):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    with sqlite_fixture(store) as db:
        remove_interactive_columns(db, pre_summary=True)
        # Historical fixtures own their schema; new databases never bootstrap it.
        for trigger in db.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger' "
            "AND tbl_name IN ('goal_progress','application_entry_relations')"
        ).fetchall():
            db.execute(f'DROP TRIGGER "{trigger[0]}"')
        db.execute("DROP TABLE application_entry_relations")
        db.execute("DROP TABLE goal_progress")
        db.execute("""
            CREATE TABLE goal_progress (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                progress_type TEXT NOT NULL CHECK(progress_type IN ('milestone','todo')),
                parent_id INTEGER NOT NULL CHECK(parent_id>0),
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
                content TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'todo' CHECK(status IN ('todo','done')),
                scheduled_date TEXT,
                estimated_hours REAL CHECK(estimated_hours>0),
                completed_at TEXT,
                position INTEGER NOT NULL DEFAULT 0 CHECK(position>=0),
                row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>=1),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK((status='todo' AND completed_at IS NULL) OR (status='done' AND completed_at IS NOT NULL)),
                CHECK(progress_type='todo' OR (scheduled_date IS NULL AND estimated_hours IS NULL))
            )
        """)
        db.execute("""
            CREATE TABLE application_entry_relations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                application_type TEXT NOT NULL CHECK(application_type IN ('topic','review','goal','milestone','todo')),
                application_id INTEGER NOT NULL CHECK(application_id>0),
                entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                relation_type TEXT NOT NULL DEFAULT 'source' CHECK(relation_type IN ('source','evidence')),
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                CHECK(relation_type='source' OR application_type IN ('goal','milestone','todo')),
                UNIQUE(application_type,application_id,entry_id,relation_type)
            )
        """)
        for statement in (
            "CREATE INDEX progress_parent ON goal_progress(progress_type,parent_id,position,id)",
            "CREATE INDEX todos_scheduled ON goal_progress(status,scheduled_date,position) WHERE progress_type='todo'",
            "CREATE INDEX todos_completed ON goal_progress(completed_at,id) WHERE progress_type='todo'",
            "CREATE INDEX relations_entry ON application_entry_relations(entry_id,application_type,application_id)",
            "CREATE INDEX relations_application ON application_entry_relations(application_type,application_id,relation_type,entry_id)",
        ):
            db.execute(statement)
        database._single_relations(db)
        for i in (1, 2, 3):
            db.execute("""INSERT INTO goals (id,title,content,lifecycle,created_at,updated_at)
                VALUES (?,?,'','pending','2026-01-01 12:00:00','2026-01-01 12:00:00')""", (i, f"Goal {i}"))
        for object_id, kind, parent, position, status in (
            (10, "milestone", 1, 1, "todo"), (20, "milestone", 1, 0, "todo"),
            (30, "milestone", 2, 0, "todo"), (40, "milestone", 3, 0, "todo"),
            (11, "todo", 10, 1, "done"), (12, "todo", 10, 0, "todo"),
            (21, "todo", 20, 0, "done"), (31, "todo", 30, 0, "todo"),
        ):
            db.execute("""INSERT INTO goal_progress
                (id,progress_type,parent_id,title,content,status,completed_at,position,scheduled_date,estimated_hours,created_at,updated_at)
                VALUES (?,?,?,?,'Saved content',?,?,?,?,?,'2026-01-01 12:00:00','2026-01-01 12:00:00')""",
                (object_id, kind, parent, f"Item {object_id}", status,
                 "2026-01-02 12:00:00" if status == "done" else None,
                 position, "2026-01-02" if kind == "todo" else None, 0.25 if kind == "todo" else None))
        db.execute("UPDATE sqlite_sequence SET seq=100 WHERE name='goal_progress'")
        db.execute("INSERT INTO entries(record_type,content,tags,create_time) VALUES ('raw','Original result','[]','2026-01-01 12:00:00')")
        for kind, object_id, purpose in (("goal", 1, "source"), ("todo", 11, "evidence"), ("milestone", 20, "evidence")):
            db.execute("""INSERT INTO application_entry_relations
                (application_type,application_id,entry_id,relation_type,created_at,updated_at)
                VALUES (?,?,1,?,'2026-01-01 12:00:00','2026-01-01 12:00:00')""", (kind, object_id, purpose))
        db.execute("UPDATE sqlite_sequence SET seq=100 WHERE name='application_entry_relations'")
        if version in (1, 2):
            for trigger in db.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall():
                db.execute(f'DROP TRIGGER "{trigger[0]}"')
            for name in ("single_topic_relation", "single_review_relation"):
                db.execute(f"DROP INDEX {name}")
            if version == 1:
                db.execute("ALTER TABLE goal_progress ADD COLUMN deleted_at TEXT")
                db.execute("UPDATE goal_progress SET deleted_at='2026-01-03 12:00:00' WHERE id=30")
        db.execute(f"PRAGMA user_version={version}")
    return store


@pytest.mark.parametrize("version", [1, 10])
def test_upgrade_flattens_orders_preserves_evidence_and_sequences(tmp_path, monkeypatch, version):
    store = legacy_store(tmp_path, monkeypatch, version)
    before = store.list("entries")
    store.initialize()
    detail = store.goal_detail(1)
    assert [todo["id"] for todo in detail["todos"]] == [21, 12, 11]
    assert [todo["position"] for todo in detail["todos"]] == [0, 1, 2]
    assert all(todo["parent_id"] == 1 and todo["row_version"] == 2 for todo in detail["todos"])
    done = detail["todos"][-1]
    assert done["status"] == "done" and done["completed_at"] == "2026-01-02 12:00:00"
    assert done["scheduled_date"] == "2026-01-02" and done["estimated_hours"] == 0.25
    assert done["content"] == "Saved content"
    assert store.list("entries") == before
    assert store.related_entries("todo", 11)[0]["id"] == 1
    assert any(r["application_type"] == "goal" and r["application_id"] == 1 and r["relation_type"] == "evidence"
               for r in store.list("application_entry_relations"))
    assert next(r for r in store.list("application_entry_relations") if r["application_type"] == "goal"
                and r["relation_type"] == "evidence")["id"] > 100
    assert store.get("goals", 1)["lifecycle"] == "active"
    assert [todo["id"] for todo in store.goal_detail(3)["todos"]] == [40]
    assert store.goal_detail(3)["todos"][0]["title"] == "Item 40"
    assert store.get("goals", 3)["lifecycle"] == "pending"
    if version == 1:
        assert store.goal_detail(2)["todos"] == []
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == database.SCHEMA_VERSION
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        assert not db.execute("SELECT 1 FROM goal_progress WHERE progress_type<>'todo'").fetchone()
    snapshot = store.list("goal_progress")
    store.initialize()
    assert store.list("goal_progress") == snapshot
    created = store.create("goal_progress", {"progress_type": "todo", "parent_id": 1, "title": "Another"},
                           expected_versions=parents(store, 1))
    assert created["id"] > 100


@pytest.mark.parametrize("version,denied_action", [(1, sqlite3.SQLITE_DROP_INDEX), (10, sqlite3.SQLITE_ALTER_TABLE)])
def test_upgrade_failure_rolls_back_and_can_retry(tmp_path, monkeypatch, version, denied_action):
    store = legacy_store(tmp_path, monkeypatch, version)
    with sqlite_fixture(store, write=False) as db:
        before = {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY id")]
                  for table in ("goals", "goal_progress", "application_entry_relations")}
        schema = [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")]
    connect = sqlite3.connect
    def denied(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY if action == denied_action else sqlite3.SQLITE_OK)
        return db
    with monkeypatch.context() as patch:
        patch.setattr(database.sqlite3, "connect", denied)
        with pytest.raises(sqlite3.DatabaseError):
            store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == version
        assert [tuple(r) for r in db.execute("SELECT name,sql FROM sqlite_master ORDER BY name")] == schema
        assert {table: [tuple(r) for r in db.execute(f"SELECT * FROM {table} ORDER BY id")] for table in before} == before
    store.initialize()
    assert len(store.goal_detail(1)["todos"]) == 3


def test_delete_todo_preserves_evidence_record_and_other_goal(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    goal_id, todo_id = hierarchy(store)
    other_goal, other_todo = hierarchy(store)
    entry = store.create("entries", {"content": "Result"})
    store.relate({"application_type": "todo", "application_id": todo_id, "entry_id": entry["id"], "relation_type": "evidence"},
                 expected_versions={**parents(store, goal_id), ("goal_progress", todo_id): store.get("goal_progress", todo_id)["row_version"]})
    todo = store.get("goal_progress", todo_id)
    store.update("goal_progress", todo_id, {"status": "done"}, expected_row_version=todo["row_version"],
                 expected_versions=parents(store, goal_id))
    before = store.goal_detail(goal_id)
    relations = store.list("application_entry_relations")
    def fail_commit(db):
        raise sqlite3.OperationalError("commit failed")
    with monkeypatch.context() as patch:
        patch.setattr(store, "_commit", fail_commit)
        with pytest.raises(sqlite3.OperationalError):
            store.delete("goal_progress", todo_id, expected_row_version=store.get("goal_progress", todo_id)["row_version"],
                         expected_versions=parents(store, goal_id))
    assert store.goal_detail(goal_id) == before
    assert store.list("application_entry_relations") == relations
    store.delete("goal_progress", todo_id, expected_row_version=store.get("goal_progress", todo_id)["row_version"],
                 expected_versions=parents(store, goal_id))
    assert store.goal_detail(goal_id)["todos"] == []
    assert store.get("goals", goal_id)["lifecycle"] == "active"
    assert store.get("goal_progress", other_todo)["parent_id"] == other_goal
    assert store.get("entries", entry["id"]) == entry
    assert store.related_entries("goal", goal_id) == [entry]
    with pytest.raises(ProactiveError):
        store.get("goal_progress", todo_id)



def test_delete_unfinished_todo_completes_remaining_goal(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    goal_id, todo_id = hierarchy(store)
    other = store.create("goal_progress", {"progress_type": "todo", "parent_id": goal_id, "title": "Remaining"},
                         expected_versions=parents(store, goal_id))
    todo = store.get("goal_progress", todo_id)
    store.update("goal_progress", todo_id, {"status": "done"}, expected_row_version=todo["row_version"],
                 expected_versions=parents(store, goal_id))
    store.delete("goal_progress", other["id"], expected_row_version=other["row_version"],
                 expected_versions=parents(store, goal_id))
    assert store.get("goals", goal_id)["lifecycle"] == "completed"


def test_old_relation_conflicts_remain_retryable(tmp_path, monkeypatch):
    store = legacy_store(tmp_path, monkeypatch, version=2)
    with sqlite_fixture(store) as db:
        db.execute("""INSERT INTO application_entry_relations
            (application_type,application_id,entry_id,relation_type,created_at,updated_at)
            VALUES ('goal',2,1,'source','2026-01-01 12:00:00','2026-01-01 12:00:00')""")
    with pytest.raises(ProactiveError, match="entry IDs"):
        store.initialize()
    with sqlite_fixture(store) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
        assert db.execute("SELECT count(*) FROM application_entry_relations").fetchone()[0] == 4
        db.execute("DELETE FROM application_entry_relations WHERE application_type='goal' AND application_id=2")
    store.initialize()
    assert [todo["id"] for todo in store.goal_detail(1)["todos"]] == [21, 12, 11]


def test_direct_parent_and_evidence_constraints_cannot_be_bypassed(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    goal_id, todo_id = hierarchy(store)
    other_goal, _ = hierarchy(store)
    entry = store.create("entries", {"content": "Evidence"})
    store.relate({"application_type": "todo", "application_id": todo_id, "entry_id": entry["id"]},
                 expected_versions={**parents(store, goal_id),
                                    ("goal_progress", todo_id): store.get("goal_progress", todo_id)["row_version"]})
    for sql, args in (
        ("UPDATE goal_progress SET parent_id=? WHERE id=?", (999, todo_id)),
        ("UPDATE goal_progress SET parent_id=? WHERE id=?", (other_goal, todo_id)),
        ("UPDATE goal_progress SET progress_type='milestone' WHERE id=?", (todo_id,)),
        ("DELETE FROM application_entry_relations WHERE application_type='goal' AND application_id=?", (goal_id,)),
    ):
        with pytest.raises(ProactiveError):
            with store.transaction() as db:
                db.write(sql, args)
    assert store.get("goal_progress", todo_id)["parent_id"] == goal_id
    assert store.related_entries("goal", goal_id) == [entry]


def test_goal_deletion_removes_only_its_todos_and_relations(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    goal_id, todo_id = hierarchy(store)
    other_goal, other_todo = hierarchy(store)
    entry = store.create("entries", {"content": "Retained original"})
    store.relate({"application_type": "todo", "application_id": todo_id, "entry_id": entry["id"]},
                 expected_versions={**parents(store, goal_id),
                                    ("goal_progress", todo_id): store.get("goal_progress", todo_id)["row_version"]})
    store.delete("goals", goal_id, expected_row_version=store.get("goals", goal_id)["row_version"])
    assert store.get("entries", entry["id"]) == entry
    assert store.list("application_entry_relations") == []
    assert store.goal_detail(other_goal)["todos"][0]["id"] == other_todo
    with pytest.raises(ProactiveError):
        store.get("goal_progress", todo_id)


def test_childless_stage_becomes_todo_with_original_relations(tmp_path, monkeypatch):
    store = legacy_store(tmp_path, monkeypatch)
    with sqlite_fixture(store) as db:
        db.execute("INSERT INTO entries(record_type,content,tags,create_time) VALUES ('raw','Future work','[]','2026-01-01 12:00:00')")
        for kind, object_id in (("goal", 3), ("milestone", 40)):
            db.execute("""INSERT INTO application_entry_relations
                (application_type,application_id,entry_id,relation_type,created_at,updated_at)
                VALUES (?,?,2,'source','2026-01-01 12:00:00','2026-01-01 12:00:00')""", (kind, object_id))
        original = dict(db.execute("SELECT * FROM application_entry_relations WHERE application_type='milestone' AND application_id=40").fetchone())
    store.initialize()
    todo = store.goal_detail(3)["todos"][0]
    assert todo["id"] == 40 and todo["progress_type"] == "todo"
    assert todo["parent_id"] == 3 and todo["content"] == "Saved content"
    assert todo["status"] == "todo" and store.get("goals", 3)["lifecycle"] == "pending"
    assert store.get("application_entry_relations", original["id"]) == {**original, "application_type": "todo"}
    assert store.related_entries("todo", 40)[0]["id"] == 2


def test_unfinished_childless_stages_prevent_false_goal_completion(tmp_path, monkeypatch):
    store = legacy_store(tmp_path, monkeypatch)
    with sqlite_fixture(store) as db:
        db.execute("UPDATE goal_progress SET status='done',completed_at='2026-01-02 12:00:00' WHERE id=12")
        for row_id, position in ((50, 2), (60, 3), (70, 4)):
            db.execute("""INSERT INTO goal_progress
                (id,progress_type,parent_id,title,content,status,position,created_at,updated_at)
                VALUES (?,'milestone',1,?,'Future work','todo',?,'2026-01-01 12:00:00','2026-01-01 12:00:00')""",
                (row_id, f"Future action {row_id}", position))
    store.initialize()
    detail = store.goal_detail(1)
    assert detail["goal"]["lifecycle"] == "active"
    assert [todo["id"] for todo in detail["todos"]] == [21, 12, 11, 50, 60, 70]
    assert [todo["status"] for todo in detail["todos"]] == ["done", "done", "done", "todo", "todo", "todo"]
    assert [todo["position"] for todo in detail["todos"]] == list(range(6))
    store.initialize()
    assert store.goal_detail(1) == detail
