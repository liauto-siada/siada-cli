"""Legacy review conversion preserves data, allocation history and failure atomicity."""

import json
import sqlite3

import pytest

from siada.services.proactive.db.database import initialize, SCHEMA_VERSION
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.legacy_runtime import sqlite_fixture
from tests.services.proactive.test_reviews import ready


def legacy_database(store, *, unknown=False):
    entry = ready(store)
    blocks = [
        {"id": "text", "type": "text", "heading": "认识", "text": "我的理解"},
        {"id": "quote", "type": "quote", "heading": "原话", "text": entry["content"],
         "sourceId": str(entry["id"])},
        {"id": "list", "type": "list", "heading": "细节", "items": ["A", "B"]},
        {"id": "compare", "type": "comparison", "heading": "对照", "beforeLabel": "之前",
         "before": "第一次", "afterLabel": "现在", "after": "第二次"},
        {"id": "time", "type": "timeline", "heading": "经过", "items": [{"label": "上午", "text": "尝试"}]},
        {"id": "table", "type": "table", "heading": "反馈", "columns": ["项目", "结果"], "rows": [["A", "有效"]]},
    ]
    if unknown:
        blocks[0]["type"] = "unsupported"
    card = {"schemaVersion": 1, "title": "保留的经历", "summary": "人工校正",
            "sourceIds": [str(entry["id"])], "blocks": blocks}
    with sqlite_fixture(store) as db:
        db.execute("DROP TABLE reviews")
        db.execute("""CREATE TABLE reviews (
            id INTEGER PRIMARY KEY AUTOINCREMENT, review_type TEXT NOT NULL,
            start_date TEXT NOT NULL,end_date TEXT NOT NULL,
            content TEXT NOT NULL CHECK(json_valid(content) AND json_type(content)='array'),
            source_review_ids TEXT NOT NULL DEFAULT '[]',
            has_interactive_page INTEGER NOT NULL DEFAULT 0,interactive_page_url TEXT,
            create_time TEXT NOT NULL, UNIQUE(review_type,start_date))""")
        db.execute("CREATE INDEX reviews_created ON reviews(create_time,id)")
        db.execute("""INSERT INTO reviews(id,review_type,start_date,end_date,content,create_time)
                      VALUES (5,'daily','2026-10-20','2026-10-20',?,'2026-10-21 10:00:00')""",
                   (json.dumps([card]),))
        db.execute("UPDATE sqlite_sequence SET seq=99 WHERE name='reviews'")
        db.execute("""INSERT INTO application_entry_relations(
            application_type,application_id,entry_id,created_at,updated_at) VALUES ('review',5,?,'now','now')""",
                   (entry["id"],))
        db.execute("PRAGMA user_version=13")
    return card


def test_populated_v13_upgrade_preserves_all_text_and_ids(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    legacy_database(store)
    store.initialize()
    store.initialize()
    review = store.get("reviews", 5)
    for text in ("保留的经历", "人工校正", "我的理解", "一次生活中的尝试", "第一次", "第二次", "上午", "有效"):
        assert text in review["content"]
    with store.transaction() as db:
        assert db.scalar("PRAGMA user_version") == SCHEMA_VERSION
        assert db.scalar("SELECT application_id FROM application_entry_relations") == 5
        assert db.write("""INSERT INTO reviews(review_type,start_date,end_date,content,create_time)
            VALUES ('daily','2026-10-21','2026-10-21','正文','now') RETURNING id""", returning="id")["id"] == 100


def test_unknown_legacy_type_rolls_back_content_schema_and_version(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    card = legacy_database(store, unknown=True)
    with pytest.raises(ProactiveError, match="未知"):
        store.initialize()
    with sqlite3.connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
        assert json.loads(db.execute("SELECT content FROM reviews").fetchone()[0]) == [card]
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='reviews_markdown'").fetchone()


def test_ddl_failure_rolls_back_and_retry_succeeds(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    legacy_database(store)
    connect = sqlite3.connect
    def fail(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_DROP_TABLE else sqlite3.SQLITE_OK)
        return db
    monkeypatch.setattr("siada.services.proactive.db.database.sqlite3.connect", fail)
    with pytest.raises(sqlite3.DatabaseError):
        initialize(store.path)
    monkeypatch.setattr("siada.services.proactive.db.database.sqlite3.connect", connect)
    with connect(store.path) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 13
    store.initialize()
    assert isinstance(store.get("reviews", 5)["content"], str)