"""SQLite schema for application data and recording runtime infrastructure."""

import sqlite3
import json
import os
import uuid
from pathlib import Path

from siada.services.proactive.models import IMPORT_TEXT_LIMIT, VOCABULARY, ProactiveError

# Schema upgrade checklist:
# 1. Update the CREATE TABLE / CREATE INDEX definitions below for new databases,
#    the business models, and the corresponding field definitions in the design.
# 2. Increment SCHEMA_VERSION and add a migration from the previous version.
#    Changing CREATE TABLE alone does not upgrade an existing database.
# 3. Run each migration's DDL, data changes, and user_version update in one
#    transaction. Write its fixed target version, then COMMIT; on failure roll
#    back so the old schema, data, and version remain available for retry.
# 4. Execute every missing migration in order. For example, a database at
#    version 1 must run 1 -> 2 and then 2 -> 3 when the latest version is 3.
#    Re-read user_version after each step; extending the current single elif
#    branch without sequencing the steps would skip upgrades for older users.
# 5. Adding a required column needs a suitable default or a data backfill.
#    Dropping a column intentionally removes its values: retain or transfer
#    needed data first, and update dependent indexes and constraints. A table
#    rebuild must preserve row IDs, relationships, and the AUTOINCREMENT
#    high-water mark so previously committed IDs are never reused.
# 6. Test upgrades with populated old databases, skipped application releases,
#    repeated initialization, and injected failures. Assert preservation of
#    retained data and IDs, correct relations/indexes, and complete rollback.
#    Run: poetry run python -m pytest tests/services/proactive -q
#
# user_version is persistent migration metadata, not a check that the actual
# tables match that version. CREATE TABLE IF NOT EXISTS cannot validate an
# existing table's columns or constraints.
SCHEMA_VERSION = 22

ENTRY_GENERATION_COLUMNS = (
    "application_generation_status TEXT NOT NULL DEFAULT 'pending' "
    "CHECK(application_generation_status IN ('pending','generating','completed'))",
    "application_generation_available_at INTEGER NOT NULL DEFAULT 0 "
    "CHECK(application_generation_available_at>=0)",
)
ENTRY_GENERATION_INDEX = (
    "CREATE INDEX IF NOT EXISTS idx_entries_generation "
    "ON entries(application_generation_status,application_generation_available_at,id)"
)


def _entries_schema(*, generation: bool = True) -> str:
    generation_columns = ",\n    ".join((*ENTRY_GENERATION_COLUMNS, "")) if generation else ""
    return f"""CREATE TABLE entries (
    -- Record identity allocated by SQLite; committed IDs are never reused.
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    -- raw: original user wording; organized: content summarized from a recording session.
    record_type TEXT NOT NULL CHECK(record_type IN ({choices('record_type')})),
    -- Record body: original wording for raw records, summarized text for organized records.
    content TEXT NOT NULL CHECK(length(content) BETWEEN 1 AND {IMPORT_TEXT_LIMIT}),
    -- JSON array of free-text tag strings; no tags are stored as [].
    tags TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(tags) AND json_type(tags)='array'),
    -- Original image references available independently of model processing.
    images TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(images) AND json_type(images)='array'),
    -- Absolute path to the immutable recording-session JSONL snapshot; NULL for raw records.
    recording_session_path TEXT,
    -- Inferred event time in YYYY-MM-DD HH:MM:SS format; NULL when unknown.
    occurred_time TEXT,
    -- User importance flag: 0 = not marked important; 1 = marked important.
    important INTEGER NOT NULL DEFAULT 0 CHECK(important IN (0,1)),
    -- User explanation of why this matters; empty when unset, retained when importance is removed.
    important_meaning TEXT NOT NULL DEFAULT '' CHECK(length(important_meaning)<=10000),
    -- First insertion time supplied by the service in YYYY-MM-DD HH:MM:SS format.
    create_time TEXT NOT NULL,
    {generation_columns}CHECK((record_type='raw' AND recording_session_path IS NULL) OR
          (record_type='organized' AND recording_session_path IS NOT NULL))
)"""


def _retire_goal_pause(db: sqlite3.Connection) -> None:
    """Replace the lifecycle constraint without cascading deletes to child rows."""
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("PRAGMA user_version").fetchone()[0] != 21:
                return
            objects = db.execute("SELECT sql FROM sqlite_schema WHERE tbl_name='goals' "
                                 "AND type IN ('trigger','index') AND sql IS NOT NULL").fetchall()
            sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='goals'").fetchone()
            db.execute("CREATE TEMP TABLE saved_goals AS SELECT * FROM goals")
            db.execute("DROP TABLE goals")
            db.execute("""CREATE TABLE goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
                category TEXT, content TEXT NOT NULL,
                lifecycle TEXT NOT NULL DEFAULT 'pending' CHECK(lifecycle IN ('pending','active','completed')),
                overview_plan_path TEXT, detailed_plan_path TEXT,
                row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>=1),
                created_at TEXT NOT NULL, updated_at TEXT NOT NULL
            )""")
            db.execute("""INSERT INTO goals
                SELECT id,title,category,content,CASE lifecycle WHEN 'paused' THEN 'active' ELSE lifecycle END,
                       overview_plan_path,detailed_plan_path,row_version+(lifecycle='paused'),created_at,updated_at
                FROM saved_goals""")
            db.execute("DROP TABLE saved_goals")
            if sequence:
                db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='goals'", (sequence[0],))
            for (statement,) in objects:
                db.execute(statement)
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Invalid foreign keys after rebuilding goals")
            db.execute("PRAGMA user_version=22")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def _expand_entry_content(db: sqlite3.Connection) -> None:
    """Rebuild the parent table without firing cascades or recycling deleted IDs."""
    db.execute("PRAGMA foreign_keys=OFF")
    try:
        with db:
            db.execute("BEGIN IMMEDIATE")
            objects = db.execute("SELECT sql FROM sqlite_schema WHERE tbl_name='entries' "
                                 "AND type IN ('trigger','index') AND sql IS NOT NULL").fetchall()
            sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='entries'").fetchone()
            db.execute("CREATE TEMP TABLE saved_entries AS SELECT * FROM entries")
            db.execute("DROP TABLE entries")
            saved_columns = {row[1] for row in db.execute("PRAGMA table_info(saved_entries)")}
            db.execute(_entries_schema(generation="application_generation_status" in saved_columns))
            columns = ",".join(row[1] for row in db.execute("PRAGMA table_info(entries)"))
            db.execute(f"INSERT INTO entries ({columns}) SELECT {columns} FROM saved_entries")
            if sequence:
                db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='entries'", (sequence[0],))
            for (statement,) in objects:
                db.execute(statement)
            db.execute("DROP TABLE saved_entries")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("Invalid foreign keys after rebuilding entries")
            db.execute("PRAGMA user_version=20")
    finally:
        db.execute("PRAGMA foreign_keys=ON")


def _markdown_imports(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS markdown_imports (
        entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
        original TEXT NOT NULL,
        image_refs TEXT NOT NULL CHECK(json_valid(image_refs))
    )""")


def _captured_notes(db: sqlite3.Connection) -> None:
    db.execute("""CREATE TABLE IF NOT EXISTS captured_notes (
        entry_id INTEGER PRIMARY KEY REFERENCES entries(id) ON DELETE CASCADE,
        request_id TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL CHECK(kind IN ('text', 'image', 'audio', 'file')),
        name TEXT,
        media_type TEXT,
        data BLOB,
        CHECK((kind = 'text' AND name IS NULL AND media_type IS NULL AND data IS NULL)
           OR (kind <> 'text' AND name IS NOT NULL AND media_type IS NOT NULL AND data IS NOT NULL))
    )""")


def _application_tags(db: sqlite3.Connection) -> None:
    """Install shared labels and polymorphic relationships inside the caller's transaction."""
    db.execute("""CREATE TABLE IF NOT EXISTS tags (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        name TEXT NOT NULL CHECK(length(trim(name))>0),
        create_time TEXT NOT NULL,
        updated_at TEXT NOT NULL
    )""")
    db.execute("""CREATE TABLE IF NOT EXISTS application_tag_relations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
        application_type TEXT NOT NULL CHECK(application_type IN ('topic','goal')),
        application_id INTEGER NOT NULL CHECK(application_id>0),
        create_time TEXT NOT NULL,
        UNIQUE(tag_id,application_type,application_id)
    )""")
    db.execute("""CREATE INDEX IF NOT EXISTS tag_relations_application
        ON application_tag_relations(application_type,application_id,tag_id)""")
    for action in ("INSERT", "UPDATE"):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS tag_target_{action.lower()}
            BEFORE {action} ON application_tag_relations BEGIN
                SELECT RAISE(ABORT,'tag target does not exist') WHERE
                    (NEW.application_type='topic' AND NOT EXISTS
                        (SELECT 1 FROM topics WHERE id=NEW.application_id)) OR
                    (NEW.application_type='goal' AND NOT EXISTS
                        (SELECT 1 FROM goals WHERE id=NEW.application_id));
            END""")
    for kind, table in (("topic", "topics"), ("goal", "goals")):
        db.execute(f"""CREATE TRIGGER IF NOT EXISTS delete_{kind}_tags AFTER DELETE ON {table} BEGIN
            DELETE FROM application_tag_relations
            WHERE application_type='{kind}' AND application_id=OLD.id;
        END""")


def _markdown_reviews(db: sqlite3.Connection) -> None:
    """Rebuild only reviews, preserving identities, relations and allocation history."""
    from siada.services.proactive.review_content import legacy_review_markdown

    db.execute("BEGIN IMMEDIATE")
    try:
        sequence = db.execute("SELECT seq FROM sqlite_sequence WHERE name='reviews'").fetchone()
        db.execute("""CREATE TABLE reviews_markdown (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            review_type TEXT NOT NULL CHECK(review_type IN ('daily','weekly','monthly')),
            start_date TEXT NOT NULL, end_date TEXT NOT NULL,
            content TEXT NOT NULL CHECK(length(trim(content))>0),
            source_review_ids TEXT NOT NULL DEFAULT '[]'
                CHECK(json_valid(source_review_ids) AND json_type(source_review_ids)='array'),
            has_interactive_page INTEGER NOT NULL DEFAULT 0 CHECK(has_interactive_page IN (0,1)),
            interactive_page_url TEXT, create_time TEXT NOT NULL,
            UNIQUE(review_type,start_date))""")
        for row in db.execute("SELECT * FROM reviews").fetchall():
            values = dict(row)
            values["content"] = legacy_review_markdown(json.loads(values["content"]))
            db.execute(f"INSERT INTO reviews_markdown ({','.join(values)}) VALUES ({','.join('?' for _ in values)})",
                       tuple(values.values()))
        db.execute("DROP TABLE reviews")
        db.execute("ALTER TABLE reviews_markdown RENAME TO reviews")
        if sequence:
            db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name='reviews'", (sequence[0],))
        db.execute("CREATE INDEX reviews_created ON reviews(create_time,id)")
        db.execute("PRAGMA user_version=14")
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _export_legacy_recordings(db: sqlite3.Connection, path: Path) -> None:
    """Preserve source identities and admitted messages before dropping runtime tables."""
    from siada.services.proactive.files import ProactiveFiles, durable_write, sync_directory
    from siada.services.proactive.models import encode
    files = ProactiveFiles(path.parent)
    if not db.execute("SELECT 1 FROM sqlite_master WHERE name='runs'").fetchone():
        return
    seen = set()
    for row in db.execute("SELECT * FROM runs WHERE kind='recording' ORDER BY rowid DESC"):
        inputs = json.loads(row["input"])
        session_id = inputs.get("sessionId")
        if session_id and session_id not in seen:
            seen.add(session_id)
            messages = inputs.get("messages", [])
            session = files.session_path(session_id)
            saved = files.read_session(session) if session.exists() else []
            if len(saved) > len(messages) or any(
                a["role"] != b["role"] or a["content"] != b["content"] for a, b in zip(saved, messages)
            ):
                raise ProactiveError("migration_recording_conflict", "Recording files differ from admitted messages.", 409)
            for message in messages[len(saved):]:
                files.append(session_id, message["role"], message["content"], message["sequence"])
        result = json.loads(row["result"]) if row["result"] else {}
        entry_id = result.get("entry", {}).get("id")
        if entry_id is None:
            continue
        entry = db.execute("SELECT recording_session_path FROM entries WHERE id=?", (entry_id,)).fetchone()
        if entry and entry[0]:
            snapshot = Path(entry[0])
            files.save_sources(snapshot, result.get("sourceIds", []))
    for directory in path.parent.glob("tmp/production-*"):
        manifest = directory / "manifest.json"
        if not manifest.exists():
            continue
        files.checked(manifest)
        intent = json.loads(manifest.read_text(encoding="utf-8"))
        if "runId" not in intent:
            continue
        row = db.execute("SELECT status FROM runs WHERE run_id=?", (intent["runId"],)).fetchone()
        intent["committed"] = bool(row and row[0] == "succeeded")
        staged = directory / f"migration-{uuid.uuid4()}"
        durable_write(staged, encode(intent).encode())
        os.replace(staged, manifest)
        sync_directory(directory)


def _single_relations(db: sqlite3.Connection) -> None:
    """Install constraints without discarding conflicting historical relationships."""
    conflicts = db.execute("""
        WITH ownership AS (
            SELECT entry_id,application_type,application_id FROM application_entry_relations
            WHERE application_type IN ('goal','topic','review')
            UNION ALL
            SELECT r.entry_id,'goal',
                   CASE WHEN p.progress_type='milestone' THEN p.parent_id ELSE m.parent_id END
            FROM application_entry_relations r JOIN goal_progress p ON p.id=r.application_id
            LEFT JOIN goal_progress m ON p.progress_type='todo' AND m.id=p.parent_id
            WHERE r.application_type=p.progress_type
        )
        SELECT entry_id, application_type FROM ownership
        GROUP BY entry_id,application_type HAVING count(DISTINCT application_id)>1
    """).fetchall()
    progress_conflicts = db.execute("""
        SELECT r.entry_id,r.application_id FROM application_entry_relations r
        JOIN goal_progress p ON p.id=r.application_id
        LEFT JOIN goal_progress m ON p.progress_type='todo' AND m.id=p.parent_id
        WHERE r.application_type IN ('milestone','todo') AND EXISTS (
            SELECT 1 FROM application_entry_relations g WHERE g.entry_id=r.entry_id
            AND g.application_type='goal'
            AND g.application_id<>CASE WHEN p.progress_type='milestone' THEN p.parent_id ELSE m.parent_id END
        )
    """).fetchall()
    if conflicts or progress_conflicts:
        ids = sorted({row[0] for row in [*conflicts, *progress_conflicts]})
        raise ProactiveError("migration_relation_conflict",
                            f"Resolve historical relation conflicts for entry IDs: {ids}", 409)
    # Backfill the unique owning goal for legacy progress evidence.
    db.execute("""
        INSERT OR IGNORE INTO application_entry_relations
            (application_type,application_id,entry_id,relation_type,created_at,updated_at)
        SELECT 'goal',CASE WHEN p.progress_type='milestone' THEN p.parent_id ELSE m.parent_id END,
               r.entry_id,'source',r.created_at,r.updated_at
        FROM application_entry_relations r JOIN goal_progress p ON p.id=r.application_id
        LEFT JOIN goal_progress m ON p.progress_type='todo' AND m.id=p.parent_id
        WHERE r.application_type=p.progress_type
    """)
    for kind in ("topic", "review"):
        db.execute(f"""CREATE UNIQUE INDEX single_{kind}_relation
                       ON application_entry_relations(entry_id) WHERE application_type='{kind}'""")
    for action in ("INSERT", "UPDATE"):
        db.execute(f"""
            CREATE TRIGGER single_goal_{action.lower()} BEFORE {action} ON application_entry_relations
            WHEN NEW.application_type='goal'
            BEGIN
                SELECT RAISE(ABORT,'goal does not exist') WHERE NOT EXISTS (
                    SELECT 1 FROM goals WHERE id=NEW.application_id
                );
                SELECT RAISE(ABORT,'entry already belongs to another goal') WHERE EXISTS (
                    SELECT 1 FROM application_entry_relations WHERE entry_id=NEW.entry_id
                    AND application_type='goal' AND application_id<>NEW.application_id
                );
            END
        """)
    db.execute("""
        CREATE TRIGGER goal_relation_update BEFORE UPDATE ON application_entry_relations
        WHEN OLD.application_type='goal' AND
             (NEW.application_type<>'goal' OR NEW.application_id<>OLD.application_id OR NEW.entry_id<>OLD.entry_id)
        BEGIN
            SELECT RAISE(ABORT,'remove progress evidence before changing goal') WHERE EXISTS (
                SELECT 1 FROM application_entry_relations WHERE entry_id=OLD.entry_id
                AND application_type IN ('milestone','todo')
            );
        END
    """)
    db.execute("""
        CREATE TRIGGER goal_relation_delete BEFORE DELETE ON application_entry_relations
        WHEN OLD.application_type='goal' AND EXISTS (SELECT 1 FROM entries WHERE id=OLD.entry_id)
        BEGIN
            SELECT RAISE(ABORT,'remove progress evidence before unlinking goal') WHERE EXISTS (
                SELECT 1 FROM application_entry_relations WHERE entry_id=OLD.entry_id
                AND application_type IN ('milestone','todo')
            ) AND NOT EXISTS (
                SELECT 1 FROM application_entry_relations WHERE entry_id=OLD.entry_id
                AND application_type='goal' AND application_id=OLD.application_id AND id<>OLD.id
            );
        END
    """)
    for action in ("INSERT", "UPDATE"):
        db.execute(f"""
            CREATE TRIGGER progress_relation_{action.lower()} BEFORE {action} ON application_entry_relations
            WHEN NEW.application_type IN ('milestone','todo')
            BEGIN
                SELECT RAISE(ABORT,'progress evidence requires its owning goal') WHERE NOT EXISTS (
                    SELECT 1 FROM goal_progress p
                    LEFT JOIN goal_progress m ON p.progress_type='todo' AND m.id=p.parent_id AND m.progress_type='milestone'
                    JOIN application_entry_relations g ON g.entry_id=NEW.entry_id AND g.application_type='goal'
                    WHERE p.id=NEW.application_id AND p.progress_type=NEW.application_type
                    AND g.application_id=CASE WHEN p.progress_type='milestone' THEN p.parent_id ELSE m.parent_id END
                );
            END
        """)
    db.execute("""
        CREATE TRIGGER progress_parent_update BEFORE UPDATE OF parent_id,progress_type ON goal_progress
        BEGIN
            SELECT RAISE(ABORT,'invalid progress parent') WHERE
                NEW.progress_type<>OLD.progress_type OR
                (NEW.progress_type='milestone' AND NOT EXISTS (SELECT 1 FROM goals WHERE id=NEW.parent_id)) OR
                (NEW.progress_type='todo' AND NOT EXISTS (
                    SELECT 1 FROM goal_progress WHERE id=NEW.parent_id AND progress_type='milestone'));
            SELECT RAISE(ABORT,'move conflicts with evidence goal') WHERE EXISTS (
                SELECT 1 FROM application_entry_relations r
                JOIN application_entry_relations g ON g.entry_id=r.entry_id AND g.application_type='goal'
                WHERE ((r.application_type=OLD.progress_type AND r.application_id=OLD.id)
                    OR (OLD.progress_type='milestone' AND r.application_type='todo' AND r.application_id IN
                        (SELECT id FROM goal_progress WHERE progress_type='todo' AND parent_id=OLD.id)))
                AND g.application_id<>CASE WHEN NEW.progress_type='milestone' THEN NEW.parent_id
                    ELSE (SELECT parent_id FROM goal_progress WHERE id=NEW.parent_id) END
            );
        END
    """)
    db.execute("""
        CREATE TRIGGER progress_parent_insert BEFORE INSERT ON goal_progress
        BEGIN
            SELECT RAISE(ABORT,'invalid progress parent') WHERE
                (NEW.progress_type='milestone' AND NOT EXISTS (SELECT 1 FROM goals WHERE id=NEW.parent_id)) OR
                (NEW.progress_type='todo' AND NOT EXISTS (
                    SELECT 1 FROM goal_progress WHERE id=NEW.parent_id AND progress_type='milestone'));
        END
    """)


def choices(field: str) -> str:
    return ",".join(f"'{value}'" for value in VOCABULARY[field])


def _direct_relation_triggers(db: sqlite3.Connection) -> None:
    """Enforce direct todo ownership and source/evidence consistency."""
    for action in ("INSERT", "UPDATE"):
        db.execute(f"""
            CREATE TRIGGER single_goal_{action.lower()} BEFORE {action} ON application_entry_relations
            WHEN NEW.application_type='goal' BEGIN
                SELECT RAISE(ABORT,'goal does not exist') WHERE NOT EXISTS (SELECT 1 FROM goals WHERE id=NEW.application_id);
                SELECT RAISE(ABORT,'entry already belongs to another goal') WHERE EXISTS (
                    SELECT 1 FROM application_entry_relations WHERE entry_id=NEW.entry_id
                    AND application_type='goal' AND application_id<>NEW.application_id);
            END
        """)
        db.execute(f"""
            CREATE TRIGGER progress_relation_{action.lower()} BEFORE {action} ON application_entry_relations
            WHEN NEW.application_type='todo' BEGIN
                SELECT RAISE(ABORT,'progress evidence requires its owning goal') WHERE NOT EXISTS (
                    SELECT 1 FROM goal_progress p JOIN application_entry_relations g
                    ON g.entry_id=NEW.entry_id AND g.application_type='goal' AND g.application_id=p.parent_id
                    WHERE p.id=NEW.application_id);
            END
        """)
    db.execute("""
        CREATE TRIGGER progress_parent_update BEFORE UPDATE OF parent_id,progress_type ON goal_progress BEGIN
            SELECT RAISE(ABORT,'move conflicts with evidence goal') WHERE EXISTS (
                SELECT 1 FROM application_entry_relations r JOIN application_entry_relations g
                ON g.entry_id=r.entry_id AND g.application_type='goal'
                WHERE r.application_type='todo' AND r.application_id=OLD.id AND g.application_id<>NEW.parent_id);
        END
    """)
    for action in ("UPDATE", "DELETE"):
        change = ("AND (NEW.application_type<>'goal' OR NEW.application_id<>OLD.application_id OR NEW.entry_id<>OLD.entry_id)"
                  if action == "UPDATE" else "")
        db.execute(f"""
            CREATE TRIGGER goal_relation_{action.lower()} BEFORE {action} ON application_entry_relations
            WHEN OLD.application_type='goal' {change} BEGIN
                SELECT RAISE(ABORT,'remove progress evidence before unlinking goal') WHERE EXISTS (
                    SELECT 1 FROM application_entry_relations WHERE entry_id=OLD.entry_id AND application_type='todo'
                ) AND EXISTS (SELECT 1 FROM entries WHERE id=OLD.entry_id) AND NOT EXISTS (
                    SELECT 1 FROM application_entry_relations WHERE entry_id=OLD.entry_id AND application_type='goal'
                    AND application_id=OLD.application_id AND id<>OLD.id);
            END
        """)


def _direct_todos(db: sqlite3.Connection) -> None:
    """Flatten historical progress, preserving todo IDs, evidence and ID sequences."""
    db.execute("BEGIN IMMEDIATE")
    try:
        for name in ("goal_relation_update", "goal_relation_delete", "progress_relation_insert",
                     "progress_relation_update", "progress_parent_update", "progress_parent_insert"):
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
        sequences = dict(db.execute(
            "SELECT name,seq FROM sqlite_sequence WHERE name IN ('goal_progress','application_entry_relations')"))
        external_triggers = db.execute(
            "SELECT name,sql FROM sqlite_master WHERE type='trigger' AND tbl_name NOT IN ('goal_progress','application_entry_relations')"
        ).fetchall()
        for trigger in external_triggers:
            db.execute(f'DROP TRIGGER "{trigger["name"]}"')
        # A childless stage is itself planned work. Preserve it as a todo;
        # stages with children contribute their existing todos instead.
        db.execute("""
            CREATE TEMP TABLE flattened_todos AS
            WITH actions AS (
                SELECT t.*,m.parent_id AS goal_id,m.position AS stage_position,m.id AS stage_id
                FROM goal_progress t JOIN goal_progress m ON m.id=t.parent_id AND m.progress_type='milestone'
                WHERE t.progress_type='todo'
                UNION ALL
                SELECT m.*,m.parent_id AS goal_id,m.position AS stage_position,m.id AS stage_id
                FROM goal_progress m WHERE m.progress_type='milestone' AND NOT EXISTS (
                    SELECT 1 FROM goal_progress t WHERE t.progress_type='todo' AND t.parent_id=m.id)
            )
            SELECT actions.*,
                   row_number() OVER (PARTITION BY goal_id ORDER BY stage_position,stage_id,position,id)-1 AS todo_position
            FROM actions
        """)
        if db.execute("SELECT count(*) FROM flattened_todos WHERE progress_type='todo'").fetchone()[0] != db.execute(
            "SELECT count(*) FROM goal_progress WHERE progress_type='todo'").fetchone()[0]:
            raise ProactiveError("migration_progress_conflict", "A historical todo has no owning goal.", 409)
        db.execute("""
            CREATE TABLE direct_todos (
                -- Todo identity allocated by SQLite; committed IDs are never reused.
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                -- todo: a concrete action directly belonging to a goal.
                progress_type TEXT NOT NULL CHECK(progress_type='todo'),
                -- Owning goals.id; todos cannot belong to another progress item.
                parent_id INTEGER NOT NULL REFERENCES goals(id) CHECK(parent_id>0),
                -- User-visible action title, trimmed by the service.
                title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
                -- Full action description; may be empty.
                content TEXT NOT NULL,
                -- todo: incomplete; done: completed.
                status TEXT NOT NULL DEFAULT 'todo' CHECK(status IN ('todo','done')),
                -- Planned execution date in YYYY-MM-DD format; NULL when unscheduled.
                scheduled_date TEXT,
                -- Positive estimated duration in hours, allowing fractions; NULL when unknown.
                estimated_hours REAL CHECK(estimated_hours>0),
                -- Completion time in YYYY-MM-DD HH:MM:SS format; required only for done status.
                completed_at TEXT,
                -- Zero-based ordering within the owning goal.
                position INTEGER NOT NULL DEFAULT 0 CHECK(position>=0),
                -- Editing version for content, ownership, scheduling, status or relations.
                row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>=1),
                -- First insertion time in YYYY-MM-DD HH:MM:SS format; immutable.
                created_at TEXT NOT NULL,
                -- Last modification time in YYYY-MM-DD HH:MM:SS format.
                updated_at TEXT NOT NULL,
                CHECK((status='todo' AND completed_at IS NULL) OR (status='done' AND completed_at IS NOT NULL))
            )
        """)
        db.execute("""
            INSERT INTO direct_todos
            SELECT id,'todo',goal_id,title,content,status,scheduled_date,estimated_hours,
                   completed_at,todo_position,row_version+1,created_at,updated_at FROM flattened_todos
        """)
        db.execute("""
            CREATE TABLE direct_relations (
                -- Relation identity allocated by SQLite; committed IDs are never reused.
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                -- topic: topic; review: period review; goal: goal; todo: a directly owned action.
                application_type TEXT NOT NULL CHECK(application_type IN ('topic','review','goal','todo')),
                -- Object ID in topics, reviews, goals or goal_progress, selected by application_type.
                application_id INTEGER NOT NULL CHECK(application_id>0),
                -- Referenced entries.id; deleting the record also deletes this relation.
                entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                -- source: content basis; evidence: progress proof supported only for goals and todos.
                relation_type TEXT NOT NULL DEFAULT 'source' CHECK(relation_type IN ('source','evidence')),
                -- First insertion time in YYYY-MM-DD HH:MM:SS format.
                created_at TEXT NOT NULL,
                -- Last modification time in YYYY-MM-DD HH:MM:SS format.
                updated_at TEXT NOT NULL,
                CHECK(relation_type='source' OR application_type IN ('goal','todo')),
                UNIQUE(application_type,application_id,entry_id,relation_type)
            )
        """)
        db.execute("INSERT INTO direct_relations SELECT * FROM application_entry_relations WHERE application_type<>'milestone'")
        # Childless stages retain their own source/evidence relation identities.
        db.execute("""
            INSERT INTO direct_relations
            SELECT r.id,'todo',r.application_id,r.entry_id,r.relation_type,r.created_at,r.updated_at
            FROM application_entry_relations r JOIN direct_todos t ON t.id=r.application_id
            WHERE r.application_type='milestone'
        """)
        # Promoted relations must also allocate beyond IDs removed by this upgrade.
        if "application_entry_relations" in sequences:
            db.execute("DELETE FROM sqlite_sequence WHERE name='direct_relations'")
            db.execute("INSERT INTO sqlite_sequence VALUES ('direct_relations',?)",
                       (sequences["application_entry_relations"],))
        # Stage evidence remains visible on the goal, with its original purpose.
        db.execute("""
            INSERT OR IGNORE INTO direct_relations
                (application_type,application_id,entry_id,relation_type,created_at,updated_at)
            SELECT 'goal',p.parent_id,r.entry_id,r.relation_type,r.created_at,r.updated_at
            FROM application_entry_relations r JOIN goal_progress p ON p.id=r.application_id
            WHERE r.application_type='milestone' AND p.progress_type='milestone'
              AND NOT EXISTS (SELECT 1 FROM direct_todos t WHERE t.id=p.id)
        """)
        # These triggers reference the table being rebuilt; recreate them below.
        for name in ("single_goal_insert", "single_goal_update"):
            db.execute(f"DROP TRIGGER IF EXISTS {name}")
        db.execute("DROP TABLE application_entry_relations")
        db.execute("DROP TABLE goal_progress")
        db.execute("ALTER TABLE direct_todos RENAME TO goal_progress")
        db.execute("ALTER TABLE direct_relations RENAME TO application_entry_relations")
        db.execute("DROP TABLE flattened_todos")
        for trigger in external_triggers:
            db.execute(trigger["sql"])
        for table, sequence in sequences.items():
            db.execute("UPDATE sqlite_sequence SET seq=max(seq,?) WHERE name=?", (sequence, table))
            if not db.execute("SELECT 1 FROM sqlite_sequence WHERE name=?", (table,)).fetchone():
                db.execute("INSERT INTO sqlite_sequence VALUES (?,?)", (table, sequence))
        for statement in (
            "CREATE INDEX progress_parent ON goal_progress(parent_id,position,id)",
            "CREATE INDEX todos_scheduled ON goal_progress(status,scheduled_date,position)",
            "CREATE INDEX todos_completed ON goal_progress(completed_at,id)",
            "CREATE INDEX relations_entry ON application_entry_relations(entry_id,application_type,application_id)",
            "CREATE INDEX relations_application ON application_entry_relations(application_type,application_id,relation_type,entry_id)",
            "CREATE UNIQUE INDEX single_topic_relation ON application_entry_relations(entry_id) WHERE application_type='topic'",
            "CREATE UNIQUE INDEX single_review_relation ON application_entry_relations(entry_id) WHERE application_type='review'",
        ):
            db.execute(statement)
        _direct_relation_triggers(db)
        db.execute("""
            UPDATE goals SET lifecycle=CASE
                WHEN EXISTS (SELECT 1 FROM goal_progress WHERE parent_id=goals.id)
                  AND NOT EXISTS (SELECT 1 FROM goal_progress WHERE parent_id=goals.id AND status<>'done') THEN 'completed'
                WHEN lifecycle='completed' THEN 'active'
                WHEN lifecycle='pending' AND EXISTS (SELECT 1 FROM goal_progress WHERE parent_id=goals.id AND status='done') THEN 'active'
                ELSE lifecycle END, row_version=row_version+1
        """)
        db.execute("PRAGMA user_version=11")
        db.commit()
    except BaseException:
        db.rollback()
        raise


def _migrate_v1(db: sqlite3.Connection) -> None:
    """Remove legacy deleted rows before dropping their marker and indexes.

    This migration upgrades version 1 to version 2. Its fixed version marker
    permits subsequent migrations to run in sequence.

    The type guard prevents a milestone's goal parent ID from being mistaken
    for a deleted milestone ID. ALTER TABLE preserves the AUTOINCREMENT
    high-water mark, including IDs allocated to the rows being purged.
    """
    db.executescript(f"""
        BEGIN IMMEDIATE;
        DELETE FROM application_entry_relations
        WHERE application_type IN ('milestone','todo') AND application_id IN (
            SELECT id FROM goal_progress
            WHERE deleted_at IS NOT NULL OR (
                progress_type='todo' AND parent_id IN (
                    SELECT id FROM goal_progress
                    WHERE progress_type='milestone' AND deleted_at IS NOT NULL
                )
            )
        );
        WITH removed_progress AS MATERIALIZED (
            SELECT id FROM goal_progress
            WHERE deleted_at IS NOT NULL OR (
                progress_type='todo' AND parent_id IN (
                    SELECT id FROM goal_progress
                    WHERE progress_type='milestone' AND deleted_at IS NOT NULL
                )
            )
        )
        DELETE FROM goal_progress WHERE id IN (SELECT id FROM removed_progress);
        DROP INDEX progress_parent;
        DROP INDEX todos_scheduled;
        DROP INDEX todos_completed;
        ALTER TABLE goal_progress DROP COLUMN deleted_at;
        CREATE INDEX progress_parent ON goal_progress(progress_type,parent_id,position,id);
        CREATE INDEX todos_scheduled ON goal_progress(status,scheduled_date,position) WHERE progress_type='todo';
        CREATE INDEX todos_completed ON goal_progress(completed_at,id) WHERE progress_type='todo';
        PRAGMA user_version=2;
        COMMIT;
    """)


def initialize(path: Path) -> sqlite3.Connection:
    """Initialize a new database or upgrade an existing one.

    A new SQLite database has user_version=0. Creating all tables/indexes and
    setting the latest version commit together; failure rolls back both.
    Successful initialization persists the version, so subsequent starts skip
    creation. An older nonzero version selects the required upgrade steps.
    """
    db = sqlite3.connect(path, isolation_level=None, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise ProactiveError("unsupported_schema", "Database schema is newer than this application.", 503)
        if version == 0:
            # New databases use the current schema without historical migrations.
            db.executescript(f"""
                BEGIN IMMEDIATE;
                {_entries_schema()};
                CREATE TABLE topics (
                    -- Topic identity allocated by SQLite; renaming preserves this ID.
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    -- User-visible topic name, trimmed by the service; identical names share one topic.
                    name TEXT NOT NULL UNIQUE CHECK(length(name) BETWEEN 1 AND 160),
                    -- Absolute path to the topic Markdown file; NULL until generated or when invalidated.
                    content_path TEXT,
                    -- Interactive code is published separately after the business content commits.
                    has_interactive_page INTEGER NOT NULL DEFAULT 0 CHECK(has_interactive_page IN (0,1)),
                    interactive_page_url TEXT,
                    -- Topic creation time in YYYY-MM-DD HH:MM:SS format.
                    create_time TEXT NOT NULL,
                    -- Last modification time of the topic or its content file in YYYY-MM-DD HH:MM:SS format.
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE reviews (
                    -- Review identity allocated by SQLite; updates to the same period preserve this ID.
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    -- daily: one calendar day; weekly: Monday through Sunday; monthly: one calendar month.
                    review_type TEXT NOT NULL CHECK(review_type IN ({choices('review_type')})),
                    -- Inclusive period start date in YYYY-MM-DD format.
                    start_date TEXT NOT NULL,
                    -- Inclusive period end date in YYYY-MM-DD format.
                    end_date TEXT NOT NULL,
                    -- Complete review prose; presentation is generated separately.
                    content TEXT NOT NULL CHECK(length(trim(content))>0),
                    -- Selected daily/weekly review IDs for manually generated summaries; [] for direct record reviews.
                    source_review_ids TEXT NOT NULL DEFAULT '[]' CHECK(json_valid(source_review_ids) AND json_type(source_review_ids)='array'),
                    has_interactive_page INTEGER NOT NULL DEFAULT 0 CHECK(has_interactive_page IN (0,1)),
                    interactive_page_url TEXT,
                    -- Review creation time in YYYY-MM-DD HH:MM:SS format.
                    create_time TEXT NOT NULL,
                    UNIQUE(review_type, start_date)
                );
                CREATE TABLE goals (
                    -- Goal identity allocated by SQLite; committed IDs are never reused.
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    -- User-visible title describing the outcome to achieve.
                    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
                    -- Free-text goal domain inferred from content; NULL when unclassified, with no fixed vocabulary.
                    category TEXT,
                    -- Full goal description, including motivation, expected outcome and current blockers; may be empty.
                    content TEXT NOT NULL,
                    -- pending: not started; active: in progress.
                    -- completed: at least one todo exists and all todos are done.
                    -- The service recomputes completion from directly owned todos in the same transaction.
                    lifecycle TEXT NOT NULL DEFAULT 'pending' CHECK(lifecycle IN ({choices('lifecycle')})),
                    -- Absolute path to the overview-plan Markdown file; NULL until generated.
                    overview_plan_path TEXT,
                    -- Absolute path to the detailed-plan Markdown file; NULL until generated.
                    detailed_plan_path TEXT,
                    -- Editing version for goal fields, child progress or relations; starts at 1 and rejects stale edits.
                    row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>=1),
                    -- Goal creation time in YYYY-MM-DD HH:MM:SS format.
                    created_at TEXT NOT NULL,
                    -- Goal last modification time in YYYY-MM-DD HH:MM:SS format.
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE goal_progress (
                    -- Todo identity allocated by SQLite; committed IDs are never reused.
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    -- todo: a concrete action directly belonging to a goal; the only supported progress type.
                    progress_type TEXT NOT NULL CHECK(progress_type IN ({choices('progress_type')})),
                    -- Owning goals.id; todos cannot belong to another progress item.
                    parent_id INTEGER NOT NULL REFERENCES goals(id) CHECK(parent_id>0),
                    -- User-visible action title, trimmed by the service.
                    title TEXT NOT NULL CHECK(length(title) BETWEEN 1 AND 160),
                    -- Full description of this progress item; may be empty.
                    content TEXT NOT NULL,
                    -- todo: incomplete; done: completed. Todo completion is set by user actions.
                    status TEXT NOT NULL DEFAULT 'todo' CHECK(status IN ({choices('status')})),
                    -- Planned execution date in YYYY-MM-DD format; NULL when unscheduled.
                    scheduled_date TEXT,
                    -- Positive estimated duration in hours, allowing fractions; NULL when unknown.
                    estimated_hours REAL CHECK(estimated_hours>0),
                    -- Completion time in YYYY-MM-DD HH:MM:SS format; NULL for todo status.
                    -- Required for done status; setting or cancelling completion maintains this value.
                    completed_at TEXT,
                    -- Zero-based ordering within the owning goal.
                    position INTEGER NOT NULL DEFAULT 0 CHECK(position>=0),
                    -- Editing version for content, parent, scheduling, status or relations; used to reject stale edits.
                    row_version INTEGER NOT NULL DEFAULT 1 CHECK(row_version>=1),
                    -- Progress item creation time in YYYY-MM-DD HH:MM:SS format.
                    created_at TEXT NOT NULL,
                    -- Progress item last modification time in YYYY-MM-DD HH:MM:SS format.
                    updated_at TEXT NOT NULL,
                    CHECK((status='todo' AND completed_at IS NULL) OR (status='done' AND completed_at IS NOT NULL))
                );
                CREATE TABLE application_entry_relations (
                    -- Relation identity allocated by SQLite; committed IDs are never reused.
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    -- topic: topic; review: period review; goal: goal; todo: a directly owned action.
                    application_type TEXT NOT NULL CHECK(application_type IN ({choices('application_type')})),
                    -- Object ID in topics, reviews, goals or goal_progress, interpreted using application_type.
                    application_id INTEGER NOT NULL CHECK(application_id>0),
                    -- Referenced entries.id; deleting the record also deletes this relation.
                    entry_id INTEGER NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
                    -- source: record used as a content basis; evidence: progress proof for a goal or todo.
                    relation_type TEXT NOT NULL DEFAULT 'source' CHECK(relation_type IN ({choices('relation_type')})),
                    -- Relation first creation time in YYYY-MM-DD HH:MM:SS format.
                    created_at TEXT NOT NULL,
                    -- Relation last modification time in YYYY-MM-DD HH:MM:SS format.
                    updated_at TEXT NOT NULL,
                    CHECK(relation_type='source' OR application_type IN ('goal','todo')),
                    UNIQUE(application_type, application_id, entry_id, relation_type)
                );
                CREATE INDEX entries_occurred ON entries(occurred_time,id);
                CREATE INDEX entries_created ON entries(create_time,id);
                CREATE INDEX entries_type ON entries(record_type,occurred_time);
                CREATE INDEX entries_important ON entries(occurred_time,id) WHERE important=1;
                CREATE INDEX entries_session ON entries(recording_session_path) WHERE recording_session_path IS NOT NULL;
                CREATE INDEX topics_created ON topics(create_time,id);
                CREATE INDEX reviews_created ON reviews(create_time,id);
                CREATE INDEX goals_lifecycle ON goals(lifecycle,updated_at,id);
                CREATE INDEX progress_parent ON goal_progress(parent_id,position,id);
                CREATE INDEX todos_scheduled ON goal_progress(status,scheduled_date,position);
                CREATE INDEX todos_completed ON goal_progress(completed_at,id);
                CREATE INDEX relations_entry ON application_entry_relations(entry_id,application_type,application_id);
                CREATE INDEX relations_application ON application_entry_relations(application_type,application_id,relation_type,entry_id);
                CREATE UNIQUE INDEX single_topic_relation ON application_entry_relations(entry_id) WHERE application_type='topic';
                CREATE UNIQUE INDEX single_review_relation ON application_entry_relations(entry_id) WHERE application_type='review';
                CREATE TRIGGER invalidate_topic_source_edit AFTER UPDATE OF content,tags ON entries
                WHEN NEW.content<>OLD.content OR NEW.tags<>OLD.tags BEGIN
                    UPDATE topics SET content_path=NULL WHERE id IN (
                        SELECT application_id FROM application_entry_relations
                        WHERE application_type='topic' AND entry_id=OLD.id);
                END;
                CREATE TABLE file_publications (
                    -- UUID of the temporary publication directory, identifying a recoverable file replacement.
                    write_id TEXT PRIMARY KEY,
                    -- Absolute path of the final file being replaced; the service checks directory ownership.
                    target TEXT NOT NULL,
                    -- 0: no previous file, delete the new file on recovery; 1: restore the backed-up previous file.
                    had_previous INTEGER NOT NULL CHECK(had_previous IN (0,1))
                );
            """)
            _direct_relation_triggers(db)
            _application_tags(db)
            _captured_notes(db)
            _markdown_imports(db)
            db.execute(ENTRY_GENERATION_INDEX)
            db.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
            db.commit()
            return db
        elif version == 1:
            _migrate_v1(db)
        if db.execute("PRAGMA user_version").fetchone()[0] == 2:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            try:
                _single_relations(db)
                db.execute("PRAGMA user_version=3")
                db.commit()
            except BaseException:
                db.rollback()
                raise
        if db.execute("PRAGMA user_version").fetchone()[0] == 3:
            db.executescript("""
                BEGIN IMMEDIATE;
                CREATE TRIGGER invalidate_topic_source_delete BEFORE DELETE ON entries BEGIN
                    UPDATE topics SET content_path=NULL WHERE id IN (
                        SELECT application_id FROM application_entry_relations
                        WHERE application_type='topic' AND entry_id=OLD.id);
                END;
                CREATE TRIGGER invalidate_topic_source_edit AFTER UPDATE OF content,tags ON entries
                WHEN NEW.content<>OLD.content OR NEW.tags<>OLD.tags BEGIN
                    UPDATE topics SET content_path=NULL WHERE id IN (
                        SELECT application_id FROM application_entry_relations
                        WHERE application_type='topic' AND entry_id=OLD.id);
                END;
                PRAGMA user_version=4;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 4:
            db.executescript("""
                BEGIN IMMEDIATE;
                PRAGMA user_version=5;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 5:
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TABLE IF EXISTS production_entries;
                PRAGMA user_version=6;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 6:
            _export_legacy_recordings(db, path)
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TABLE IF EXISTS runs;
                DROP TABLE IF EXISTS requests;
                PRAGMA user_version=7;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 7:
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TABLE IF EXISTS review_notes;
                DROP TABLE IF EXISTS review_state;
                DROP TABLE IF EXISTS review_choices;
                DROP TABLE IF EXISTS topic_choices;
                PRAGMA user_version=8;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 8:
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TRIGGER IF EXISTS invalidate_insight_delete;
                DROP TRIGGER IF EXISTS invalidate_insight_edit;
                DROP TABLE IF EXISTS insight_sources;
                DROP TABLE IF EXISTS insights;
                PRAGMA user_version=9;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 9:
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TABLE IF EXISTS storage_metadata;
                PRAGMA user_version=10;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 10:
            _direct_todos(db)
        if db.execute("PRAGMA user_version").fetchone()[0] == 11:
            db.executescript("""
                BEGIN IMMEDIATE;
                ALTER TABLE topics ADD COLUMN has_interactive_page INTEGER NOT NULL DEFAULT 0 CHECK(has_interactive_page IN (0,1));
                ALTER TABLE topics ADD COLUMN interactive_page_url TEXT;
                ALTER TABLE reviews ADD COLUMN has_interactive_page INTEGER NOT NULL DEFAULT 0 CHECK(has_interactive_page IN (0,1));
                ALTER TABLE reviews ADD COLUMN interactive_page_url TEXT;
                PRAGMA user_version=12;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 12:
            db.executescript("""
                BEGIN IMMEDIATE;
                ALTER TABLE reviews ADD COLUMN source_review_ids TEXT NOT NULL DEFAULT '[]'
                    CHECK(json_valid(source_review_ids) AND json_type(source_review_ids)='array');
                PRAGMA user_version=13;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] == 13:
            _markdown_reviews(db)
        if db.execute("PRAGMA user_version").fetchone()[0] == 14:
            db.execute("BEGIN IMMEDIATE")
            try:
                _application_tags(db)
                db.execute("PRAGMA user_version=15")
                db.commit()
            except BaseException:
                db.rollback()
                raise
        if db.execute("PRAGMA user_version").fetchone()[0] == 15:
            db.executescript("""
                BEGIN IMMEDIATE;
                DROP TRIGGER IF EXISTS invalidate_topic_source_delete;
                PRAGMA user_version=16;
                COMMIT;
            """)
        if db.execute("PRAGMA user_version").fetchone()[0] in (16, 17):
            db.execute("BEGIN IMMEDIATE")
            try:
                # Version 17 existed with either desktop captures or recording images.
                _captured_notes(db)
                columns = {row["name"] for row in db.execute("PRAGMA table_info(entries)")}
                if "images" not in columns:
                    db.execute("""ALTER TABLE entries ADD COLUMN images TEXT NOT NULL DEFAULT '[]'
                                  CHECK(json_valid(images) AND json_type(images)='array')""")
                db.execute("PRAGMA user_version=18")
                db.commit()
            except BaseException:
                db.rollback()
                raise
        if db.execute("PRAGMA user_version").fetchone()[0] == 18:
            with db:
                db.execute("BEGIN IMMEDIATE")
                _markdown_imports(db)
                db.execute("PRAGMA user_version=19")
        if db.execute("PRAGMA user_version").fetchone()[0] == 19:
            _expand_entry_content(db)
        if db.execute("PRAGMA user_version").fetchone()[0] == 20:
            with db:
                db.execute("BEGIN IMMEDIATE")
                existing = {row["name"] for row in db.execute("PRAGMA table_info(entries)")}
                for column in ENTRY_GENERATION_COLUMNS:
                    if column.split()[0] not in existing:
                        db.execute(f"ALTER TABLE entries ADD COLUMN {column}")
                # Existing notes predate tracking. Do not replay their production on upgrade.
                if "application_generation_status" not in existing:
                    db.execute("UPDATE entries SET application_generation_status='completed'")
                db.execute(ENTRY_GENERATION_INDEX)
                db.execute("PRAGMA user_version=21")
        if db.execute("PRAGMA user_version").fetchone()[0] == 21:
            _retire_goal_pause(db)
        return db
    except BaseException:
        db.close()
        raise