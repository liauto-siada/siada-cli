"""Read the records and application context used by journal production."""

from time import time_ns

from siada.services.proactive.application_files import APPLICATION_FILE_COLUMNS, application_path
from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.journal_listing import application_links
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, read_all_pages
from siada.services.proactive.models import MODELS, ProactiveError, is_long_topic_note
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.tags import TAG_TABLES

RECENT_ENTRY_LIMIT = 50
RECENT_APPLICATION_LIMIT = 20
ENTRY_PAGE_SIZE = 200
GENERATION_LEASE_MS = 10 * 60 * 1000
GENERATION_RETRY_MS = 5 * 60 * 1000


def _generation_clock() -> int:
    return time_ns() // 1_000_000


def pending_generation(
    storage: ProactiveStorage, before: tuple[str, int] | None = None, limit: int = 20,
) -> list[dict]:
    predicate = "application_generation_status IN ('pending','generating') AND application_generation_available_at<=?"
    params = (_generation_clock(),)
    if before is not None:
        create_time, entry_id = before
        predicate += " AND (create_time<? OR (create_time=? AND id<?))"
        params = (*params, create_time, create_time, entry_id)
    with storage.transaction(write=False) as db:
        rows = db.all(
            f"SELECT * FROM entries WHERE {predicate} ORDER BY create_time DESC,id DESC LIMIT ?",
            (*params, limit),
        )
        return [storage._decode(row, "entries") for row in rows]


def generation_statuses(
    storage: ProactiveStorage, entry_ids: list[int], *, pending_entry_ids: list[int] | None = None,
) -> dict:
    statuses = {}
    with storage.transaction(write=False) as db:
        if entry_ids:
            placeholders = ",".join("?" for _ in entry_ids)
            statuses = {row["id"]: row["application_generation_status"] for row in db.all(
                f"SELECT id,application_generation_status FROM entries WHERE id IN ({placeholders})", entry_ids,
            )}
        # Check across all entries only when the visible ones cannot keep polling active.
        unfinished = any(status in ("pending", "generating") for status in statuses.values()) or db.scalar(
            "SELECT id FROM entries WHERE application_generation_status IN ('pending','generating') LIMIT 1",
        ) is not None
        result = {"entries": statuses, "unfinished": unfinished}
        if pending_entry_ids:
            completed_ids = [entry_id for entry_id in dict.fromkeys(pending_entry_ids)
                             if statuses.get(entry_id) == "completed"]
            references, _ = application_links(storage, db, completed_ids)
            result["application_references"] = references
    return result


def claim_generation(storage: ProactiveStorage, note: dict, *, retry: bool = False) -> int | None:
    clock = _generation_clock()
    expires = clock + GENERATION_LEASE_MS
    with storage.transaction() as db:
        row = db.one("SELECT * FROM entries WHERE id=?", (note["id"],))
        if row is None or note["id"] in storage.pending_entry_ids():
            raise ProactiveError("stale_source", "触发记录已删除或不可用。", 409)
        current = storage._decode(row, "entries")
        if any(current[key] != value for key, value in note.items()):
            raise ProactiveError("stale_source", "触发记录已更新。", 409)
        result = db.write(
            """UPDATE entries SET application_generation_status='generating',application_generation_available_at=?
               WHERE id=? AND content=? AND application_generation_status IN ('pending','generating')
               AND (application_generation_available_at<=? OR (?=1 AND application_generation_status='pending'))""",
            (expires, note["id"], note["content"], clock, int(retry)),
        )
        return expires if result["affectedRows"] else None


def renew_generation(storage: ProactiveStorage, entry_id: int, lease: int) -> int | None:
    clock = _generation_clock()
    if lease > clock + GENERATION_LEASE_MS // 2:
        return lease
    expires = clock + GENERATION_LEASE_MS
    with storage.transaction() as db:
        result = db.write(
            """UPDATE entries SET application_generation_available_at=?
               WHERE id=? AND application_generation_status='generating' AND application_generation_available_at=?""",
            (expires, entry_id, lease),
        )
        return expires if result["affectedRows"] else None


def finish_generation(
    storage: ProactiveStorage, note: dict, lease: int, *, completed: bool = False, failed: bool = False,
) -> None:
    with storage.transaction() as db:
        predicate = ("WHERE id=? AND application_generation_status='generating' "
                     "AND application_generation_available_at=?")
        target = (note["id"], lease)
        if completed:
            row = db.one("SELECT * FROM entries WHERE id=?", (note["id"],))
            if row is not None:
                current = storage._decode(row, "entries")
                if all(current[key] == note[key] for key in ("content", "record_type", "tags", "occurred_time")):
                    result = db.write(
                        "UPDATE entries SET application_generation_status='completed',application_generation_available_at=0 "
                        + predicate + " AND content=?", (*target, note["content"]),
                    )
                    if result["affectedRows"]:
                        return
        available = _generation_clock() + GENERATION_RETRY_MS if failed else 0
        db.write(
            "UPDATE entries SET application_generation_status='pending',application_generation_available_at=? "
            + predicate, (available, *target),
        )


def confirm_completed_generation(storage: ProactiveStorage, note: dict) -> None:
    """Recover a failed status write while the successful strategy receipts are still in memory."""
    lease = claim_generation(storage, note)
    if lease is not None:
        finish_generation(storage, note, lease, completed=True)


def _entry_page(db: JournalDBService, projection: str, excluded: set[int], *,
                limit: int, offset: int = 0, predicate: str = "", params: tuple = (),
                automatic_topic: bool = False) -> list[dict]:
    source = f"SELECT {projection} FROM entries"
    where = f" WHERE {predicate}" if predicate else ""
    order = " ORDER BY create_time DESC,id DESC LIMIT ?"
    if not excluded and not automatic_topic:
        return db.all(source + where + order + " OFFSET ?", (*params, limit, offset))

    # Count only eligible rows toward the requested page. Reading bounded batches
    # keeps large exclusion sets out of SQL and preserves the full note length check.
    result = []
    cursor_clause = ""
    cursor_params = ()
    while len(result) < limit:
        page = db.all(source + where + cursor_clause + order, (*params, *cursor_params, ENTRY_PAGE_SIZE))
        entries = [entry for entry in page if entry["id"] not in excluded]
        if automatic_topic and entries:
            ids = tuple(entry["id"] for entry in entries)
            placeholders = ",".join("?" for _ in ids)
            actionable_ids = {row["entry_id"] for row in db.all(
                f"""SELECT DISTINCT entry_id FROM application_entry_relations
                    WHERE application_type='todo' AND relation_type='source'
                      AND entry_id IN ({placeholders})""", ids,
            )}
            entries = [entry for entry in entries
                       if entry["id"] not in actionable_ids or is_long_topic_note(entry["content"])]
        skipped = min(offset, len(entries))
        offset -= skipped
        result.extend(entries[skipped:skipped + limit - len(result)])
        if len(page) < ENTRY_PAGE_SIZE:
            break
        last = page[-1]
        cursor_clause = (" AND " if predicate else " WHERE ") + "(create_time<? OR (create_time=? AND id<?))"
        cursor_params = (last["create_time"], last["create_time"], last["id"])
    return result


def production_snapshot(storage: ProactiveStorage, goals: GoalService, search: str = "",
                        offset: int = 0, entry_id: int | None = None) -> dict:
    if type(offset) is not int or offset < 0 or len(search) > 10000:
        raise ProactiveError("invalid_query", "Invalid production search.")
    with storage.transaction(write=False) as db:
        id_clause = " AND id=?" if entry_id is not None else ""
        id_args = (storage._id(entry_id),) if entry_id is not None else ()
        rows = _entry_page(
            db, "*", storage.pending_entry_ids(), limit=ENTRY_PAGE_SIZE, offset=offset,
            predicate=f"instr(content,?)>0{id_clause}", params=(search, *id_args),
        )
        entries = [storage._decode(row, "entries") for row in rows]
        owners = {entry["id"]: {kind: None for kind in ("topic", "goal", "review")} for entry in entries}
        for entry_id, ownership in owners.items():
            for row in db.all("""SELECT application_type,application_id FROM application_entry_relations
                WHERE entry_id=? AND application_type IN ('topic','goal','review')""", (entry_id,)):
                ownership[row["application_type"]] = row["application_id"]
        topics = [{**row, "entry_ids": storage._related_ids(db, "topic", row["id"])}
                  for row in read_all_pages(db, "SELECT * FROM topics ORDER BY id")]
        goal_rows = [goals._detail(db, row["id"]) for row in read_all_pages(db, "SELECT id FROM goals ORDER BY id")]
        reviews = [storage._decode(row, "reviews") for row in read_all_pages(db, "SELECT * FROM reviews ORDER BY id")]
        return {"entries": entries, "owners": owners, "topics": topics, "goals": goal_rows, "reviews": reviews}


def todo_sources(storage: ProactiveStorage, entry_ids: list[int]) -> list[dict]:
    with storage.transaction(write=False) as db:
        return _todo_sources(db, entry_ids)


def _todo_sources(db: JournalDBService, entry_ids: list[int]) -> list[dict]:
    ids = sorted(set(entry_ids))
    rows = []
    for offset in range(0, len(ids), ENTRY_PAGE_SIZE):
        batch = ids[offset:offset + ENTRY_PAGE_SIZE]
        placeholders = ",".join("?" for _ in batch)
        rows.extend(read_all_pages(db,
            f"""SELECT r.entry_id, p.id AS todo_id, p.parent_id AS goal_id, p.title, p.content
                FROM application_entry_relations r
                JOIN goal_progress p ON p.id=r.application_id
                WHERE r.application_type='todo' AND r.relation_type='source' AND p.progress_type='todo'
                  AND r.entry_id IN ({placeholders})
                ORDER BY r.entry_id,p.id,r.id""", batch,
        ))
    return rows


def production_context(storage: ProactiveStorage, task: dict) -> dict:
    automatic_topic = task.get("trigger_reason") == "record_persisted" and task.get("application_type") == "topic"
    with storage.transaction(write=False) as db:
        pending = storage.pending_entry_ids()
        trigger_ids = {note["id"] for note in task.get("trigger_content", {}).get("content", [])}
        rows = _entry_page(
            db, "id,content,create_time", pending | trigger_ids,
            limit=RECENT_ENTRY_LIMIT, automatic_topic=automatic_topic,
        )
        recent_entries = [{"id": row["id"], "content": row["content"]} for row in rows]
        schema = {table: db.table_info(table) for table in [*MODELS, *sorted(TAG_TABLES)]}
        paths = {
            table: [{"id": row["id"],
                     **({"name": row["name"]} if table == "topics" else {"title": row["title"]}),
                     **{column: row.get(column) for column in columns},
                     "file_paths": {column: str(application_path(storage, table, row, column, db=db))
                                    for column in columns
                                    if not (table == "topics" and isinstance(db, CloudJournalDBService))}}
                    for row in db.all(f"SELECT * FROM {table} ORDER BY updated_at DESC,id DESC LIMIT ?",
                                      (RECENT_APPLICATION_LIMIT,))]
            for table, columns in APPLICATION_FILE_COLUMNS.items()
        }
        recent_background = {
            "entries": recent_entries,
            "topics": [{"id": row["id"], "name": row["name"]} for row in paths["topics"]],
            "goals": [{"id": row["id"], "title": row["title"]} for row in paths["goals"]],
        }
        if automatic_topic and recent_entries:
            sources = _todo_sources(db, [entry["id"] for entry in recent_entries])
            if sources:
                recent_background["source_todos"] = sources
        return {"schema": schema, "application_paths": paths, "recent_background": recent_background,
                "cloud": isinstance(db, CloudJournalDBService),
                "pending_entry_ids": sorted(pending)}