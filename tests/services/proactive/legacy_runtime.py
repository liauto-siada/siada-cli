"""Synthetic pre-removal runtime tables for migration regression."""

import sqlite3
from contextlib import closing, contextmanager

from siada.services.proactive.models import encode


@contextmanager
def sqlite_fixture(store, *, write=True):
    """Set up or inspect a historical schema in a real SQLite transaction."""
    with closing(sqlite3.connect(store.path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        with db:
            db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield db


def remove_interactive_columns(db, *, pre_summary=False):
    """Make a populated current database match the pre-v12 topic/review layout."""
    for table in ("topics", "reviews"):
        for column in ("has_interactive_page", "interactive_page_url"):
            if column in {row[1] for row in db.execute(f"PRAGMA table_info({table})")}:
                db.execute(f"ALTER TABLE {table} DROP COLUMN {column}")
    if pre_summary:
        db.execute("ALTER TABLE reviews DROP COLUMN source_review_ids")


def seed_legacy_runtime(store, version=6, *, pre_interactive=False, pre_summary=False):
    """Mirror process-local fixtures into the old schema before testing its removal."""
    with sqlite_fixture(store) as db:
        if pre_interactive:
            remove_interactive_columns(db, pre_summary=pre_summary)
        db.execute("""
            CREATE TABLE requests (
                request_id TEXT PRIMARY KEY, operation TEXT NOT NULL, payload TEXT NOT NULL,
                result TEXT NOT NULL, created_at TEXT NOT NULL
            )
        """)
        db.execute("""
            CREATE TABLE runs (
                run_id TEXT PRIMARY KEY, request_id TEXT REFERENCES requests(request_id),
                kind TEXT, scope TEXT, status TEXT, input TEXT, input_sequence INTEGER,
                interaction TEXT, result TEXT, error TEXT, created_at TEXT, updated_at TEXT
            )
        """)
        for run in store.run_records():
            receipt = store.request_record(run["request_id"])
            db.execute("INSERT INTO requests VALUES (?,?,?,?,?)", (
                run["request_id"], receipt["operation"], receipt["payload"],
                encode(receipt["result"]), receipt["created_at"],
            ))
            db.execute("INSERT INTO runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", tuple(
                encode(run[key]) if key in {"input", "interaction", "result"} and run[key] is not None else run[key]
                for key in ("run_id", "request_id", "kind", "scope", "status", "input", "input_sequence",
                            "interaction", "result", "error", "created_at", "updated_at")
            ))
        db.execute(f"PRAGMA user_version={version}")


def seed_legacy_review_tables(store):
    """Install the four retired tables exactly as a version-seven fixture."""
    with sqlite_fixture(store) as db:
        db.execute("""CREATE TABLE topic_choices (
            entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
            topic_id INTEGER REFERENCES topics(id) ON DELETE SET NULL)""")
        db.execute("""CREATE TABLE review_choices (
            entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
            review_id INTEGER REFERENCES reviews(id) ON DELETE SET NULL)""")
        db.execute("""CREATE TABLE review_state (
            review_id INTEGER PRIMARY KEY REFERENCES reviews(id) ON DELETE CASCADE,
            row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>0),
            card_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(card_ids)),
            statuses TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(statuses)),
            statistics TEXT NOT NULL DEFAULT '{}' CHECK(json_valid(statistics)),
            input_hash TEXT,
            personal_entry_id INTEGER REFERENCES entries(id) ON DELETE SET NULL)""")
        db.execute("""CREATE TABLE review_notes (
            id INTEGER PRIMARY KEY AUTOINCREMENT, request_id TEXT NOT NULL UNIQUE,
            content TEXT NOT NULL CHECK(length(trim(content)) BETWEEN 1 AND 2000),
            source_review_id INTEGER NOT NULL,
            source_type TEXT NOT NULL CHECK(source_type IN ('daily','weekly','monthly')),
            source_start TEXT NOT NULL, card_id TEXT NOT NULL, block_id TEXT NOT NULL,
            target_start TEXT NOT NULL, row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>0),
            created_at TEXT NOT NULL)""")
        db.execute("CREATE INDEX review_notes_target ON review_notes(source_type,target_start,id)")
        db.execute("CREATE INDEX review_notes_source ON review_notes(source_type,source_start,id)")


def seed_legacy_observation_tables(store):
    """Install the retired observation schema for version-eight migration tests."""
    with sqlite_fixture(store) as db:
        db.execute("""CREATE TABLE insights (
            id INTEGER PRIMARY KEY AUTOINCREMENT, source_key TEXT NOT NULL UNIQUE,
            content TEXT NOT NULL CHECK(json_valid(content) AND json_type(content)='object'),
            status TEXT NOT NULL DEFAULT 'generated' CHECK(status IN ('generated','confirmed','corrected')),
            row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>0),
            create_time TEXT NOT NULL, updated_at TEXT NOT NULL)""")
        db.execute("""CREATE TABLE insight_sources (
            insight_id INTEGER NOT NULL REFERENCES insights(id) ON DELETE CASCADE,
            entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
            PRIMARY KEY(insight_id,entry_id))""")
        db.execute("CREATE INDEX insight_sources_entry ON insight_sources(entry_id,insight_id)")
        db.execute("""CREATE TRIGGER invalidate_insight_delete BEFORE DELETE ON entries BEGIN
            DELETE FROM insights WHERE id IN (SELECT insight_id FROM insight_sources WHERE entry_id=OLD.id); END""")
        db.execute("""CREATE TRIGGER invalidate_insight_edit AFTER UPDATE OF content ON entries
            WHEN NEW.content<>OLD.content BEGIN
            DELETE FROM insights WHERE id IN (SELECT insight_id FROM insight_sources WHERE entry_id=OLD.id); END""")