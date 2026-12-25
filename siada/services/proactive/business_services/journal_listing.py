"""Read paginated journal cards and their application references."""

from __future__ import annotations

import json
from collections import defaultdict, deque
from typing import TYPE_CHECKING

from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, JournalSQL, read_all_pages
from siada.services.proactive.models import APPLICATION_TABLES, Entry, ProactiveError, check_time

if TYPE_CHECKING:
    from siada.services.proactive.business_services.journal import JournalService
    from siada.services.proactive.storage import ProactiveStorage


def _placeholders(ids: list[int]) -> str:
    return ",".join("?" for _ in ids)


def application_links(
    storage: ProactiveStorage, db: JournalDBService, entry_ids: list[int],
    *, todos: dict[int, list[dict]] | None = None, goals_and_todos_only: bool = False,
) -> tuple[dict[int, list[dict]], dict[int, dict[str, dict]]]:
    references: dict[int, list[dict]] = {entry_id: [] for entry_id in entry_ids}
    direct: dict[int, dict[str, dict]] = {entry_id: {} for entry_id in entry_ids}
    if not entry_ids:
        return references, direct

    kinds = " AND application_type IN ('goal','todo')" if goals_and_todos_only else ""
    relations = read_all_pages(
        db, "SELECT DISTINCT entry_id,application_type,application_id FROM application_entry_relations "
        f"WHERE entry_id IN ({_placeholders(entry_ids)}){kinds} ORDER BY entry_id,application_type,application_id",
        entry_ids,
    )
    ids_by_kind = defaultdict(set)
    for row in relations:
        ids_by_kind[row["application_type"]].add(row["application_id"])

    objects = {}
    for kind, object_ids in ids_by_kind.items():
        table = APPLICATION_TABLES[kind]
        ids = sorted(object_ids)
        # Bound parameters independently of the number of links on an entry.
        for start in range(0, len(ids), 200):
            batch = ids[start:start + 200]
            columns = "id,title" if kind == "todo" and todos is None else "*"
            sql = f"SELECT {columns} FROM {table} WHERE id IN ({_placeholders(batch)}) ORDER BY id"
            for row in read_all_pages(db, sql, batch, limit=len(batch)):
                objects[kind, row["id"]] = storage._decode(row, table)

    review_ids = []
    for relation in relations:
        entry_id, kind, object_id = (relation[key] for key in ("entry_id", "application_type", "application_id"))
        obj = objects.get((kind, object_id))
        if obj is None:
            # A stale relation should not hide its entry or the other cards on the page.
            continue
        references[entry_id].append(_reference(kind, obj))
        direct[entry_id].setdefault(kind, obj)
        if kind == "todo" and todos is not None:
            todos.setdefault(entry_id, []).append(obj)
        if kind == "review":
            review_ids.append(object_id)

    if review_ids:
        _add_indirect_reviews(db, references, {review_id: objects["review", review_id] for review_id in review_ids})
    return references, direct


def _reference(kind: str, obj: dict, *, indirect: bool = False) -> dict:
    result = {"application_type": kind, "application_id": obj["id"], "indirect": indirect}
    if kind == "review":
        result.update({key: obj[key] for key in ("review_type", "start_date", "end_date")})
    else:
        result["title"] = obj["name"] if kind == "topic" else obj["title"]
    return result


def _add_indirect_reviews(db: JournalDBService, references: dict[int, list[dict]], direct: dict[int, dict]) -> None:
    ids = list(direct)
    select = "SELECT id,review_type,start_date,end_date,source_review_ids FROM reviews WHERE "
    tail = f"(source_review_ids)>0 AND id NOT IN ({_placeholders(ids)}) ORDER BY start_date,id"
    aggregates = {row["id"]: {**row, "source_review_ids": json.loads(row["source_review_ids"])}
                  for row in read_all_pages(db, JournalSQL(
                      select + "json_array_length" + tail, select + "json_length" + tail,
                  ), ids)}
    aggregates.update({key: row for key, row in direct.items() if row["source_review_ids"]})
    parents = defaultdict(list)
    for row in aggregates.values():
        for source in row["source_review_ids"]:
            parents[source].append(row["id"])

    for refs in references.values():
        linked = {ref["application_id"] for ref in refs if ref["application_type"] == "review"}
        # Aggregate sources follow the lower-period reviews down to their directly owned entries.
        pending = deque(review_id for review_id in linked if not direct[review_id]["source_review_ids"])
        found = set(pending)
        while pending:
            for parent in parents[pending.popleft()]:
                if parent not in found:
                    found.add(parent)
                    pending.append(parent)
        for row in sorted((aggregates[key] for key in found - linked), key=lambda row: (row["start_date"], row["id"])):
            refs.append(_reference("review", row, indirect=True))


def _matching_recordings(journal: JournalService, db: JournalDBService, search: str, runs: list[dict]) -> set[int]:
    matched = set()
    for row in read_all_pages(
        db, "SELECT id,recording_session_path FROM entries WHERE recording_session_path IS NOT NULL ORDER BY id",
    ):
        if isinstance(db, CloudJournalDBService):
            archive = db.recording(row["id"])
            messages, sources = archive["messages"], archive["sourceIds"]
        else:
            path = row["recording_session_path"]
            messages = journal.storage.read_recording(path)
            sources = journal.storage.files.read_sources(path)
        if any(m["role"] == "user" and search in m["content"] for m in messages):
            matched.update([row["id"], *sources])
    for run in runs:
        if run["kind"] == "recording" and any(m["role"] == "user" and search in m["content"]
                                            for m in run["input"].get("messages", [])):
            matched.update(run["input"].get("sourceIds", []))
            if entry := (run["result"] or {}).get("entry"):
                matched.add(entry["id"])
    return matched


def _recordings(journal: JournalService, runs: list[dict]) -> tuple[dict[int, dict], list[dict]]:
    by_entry, pending = {}, []
    for run in reversed(runs):
        if run["kind"] != "recording":
            continue
        receipt = journal.storage.request_record(run["request_id"])
        receipt_entry = (receipt["result"].get("entry") or {}).get("id") if receipt else None
        run_entry = ((run["result"] or {}).get("entry") or {}).get("id")
        for entry_id in (run_entry, receipt_entry, run["input"].get("continuationEntryId"),
                         *run["input"].get("sourceIds", [])):
            if entry_id is not None:
                by_entry.setdefault(entry_id, run)
        if (receipt and receipt["operation"] == "journal_create" and receipt_entry is None
                and run["status"] != "succeeded"):
            pending.append({**journal._snapshot_run(run, include_history=False),
                            "messages": run["input"]["messages"][:1],
                            "entryMetadata": run["input"].get("entryMetadata", {})})
    return by_entry, pending


def list_entries(
    journal: JournalService, *, limit: int, offset: int, tag: str | None, important: bool | None,
    start: str | None, end: str | None, time_field: str, search: str | None, topic_id: int | None,
    summarized_only: bool, unlinked_only: bool,
) -> dict:
    if time_field not in {"create_time", "occurred_time"} or not 1 <= limit <= 200 or offset < 0:
        raise ProactiveError("invalid_query", "无效的分页或时间筛选。")
    storage = journal.storage
    joins, clauses, args = [], [], []
    if topic_id is not None:
        storage._id(topic_id)
        joins.append("JOIN application_entry_relations t ON t.entry_id=entries.id AND t.application_type='topic'")
        clauses.append("t.application_id=?")
        args.append(topic_id)
    for value, operator in ((start, ">="), (end, "<=")):
        if value:
            try:
                check_time(value, date_only=True)
            except ValueError as exc:
                raise ProactiveError("invalid_query", "无效的日期。") from exc
            clauses.append(f"substr(entries.{time_field},1,10){operator}?")
            args.append(value)
    if important is not None:
        clauses.append("entries.important=?")
        args.append(int(important))
    if summarized_only:
        clauses.append("entries.record_type='organized'")
    if unlinked_only:
        joins.append("LEFT JOIN application_entry_relations r ON r.entry_id=entries.id")
        clauses.append("r.entry_id IS NULL")

    def source(conditions: list[str]) -> str:
        where = " WHERE " + " AND ".join(conditions) if conditions else ""
        return " FROM entries " + " ".join(joins) + where

    order = f" ORDER BY entries.{time_field} DESC,entries.id DESC"
    columns = ",".join(
        f"entries.{key}" for key in ("id", *Entry.model_fields, "application_generation_status")
    ) if joins else "*"
    if tag:
        args.append(tag)
        sqlite = source([*clauses, "EXISTS (SELECT 1 FROM json_each(entries.tags) WHERE value=?)"])
        mysql = source([*clauses, "json_contains(entries.tags,json_quote(?))"])
        count_sql = JournalSQL("SELECT count(*)" + sqlite, "SELECT count(*)" + mysql)
        rows_sql = JournalSQL(f"SELECT {columns}" + sqlite + order, f"SELECT {columns}" + mysql + order)
    else:
        count_sql = "SELECT count(*)" + source(clauses)
        rows_sql = f"SELECT {columns}" + source(clauses) + order

    with storage.transaction(write=False) as db:
        runs = storage.run_records()
        entry_runs, pending = _recordings(journal, runs)
        if search:
            rows = read_all_pages(db, rows_sql, args)
            matched = _matching_recordings(journal, db, search, runs) if rows else set()
            rows = [row for row in rows if row["id"] in matched or search in row["content"]
                    or search in row["important_meaning"]]
            total = len(rows)
            rows = rows[offset:offset + limit]
        else:
            total = db.scalar(count_sql, args)
            size = min(limit, total - offset)
            rows = read_all_pages(db, rows_sql, args, limit=size, offset=offset) if size > 0 else []
        items = _cards(journal, db, rows, entry_runs)
    return {"items": items, "pendingRecordings": pending, "total": total, "limit": limit, "offset": offset}


def _cards(journal: JournalService, db: JournalDBService, rows: list[dict], entry_runs: dict[int, dict]) -> list[dict]:
    if not rows:
        return []
    ids = [row["id"] for row in rows]
    references, direct = application_links(journal.storage, db, ids)
    where = f" WHERE entry_id IN ({_placeholders(ids)})"
    imports = {row["entry_id"]: json.loads(row["image_refs"]) for row in read_all_pages(
        db, "SELECT entry_id,image_refs FROM markdown_imports" + where + " ORDER BY entry_id", ids,
    )}
    cloud = isinstance(db, CloudJournalDBService)
    attachments = {row["entry_id"]: row for row in db.all(
        "SELECT entry_id,kind,name,media_type FROM captured_notes" + where + " AND kind<>'text'", ids,
    )}
    items = []
    for row in rows:
        entry_id = row["id"]
        entry = journal.storage._decode(row, "entries")
        if cloud:
            entry["images"] = db.image_urls(entry_id, entry["images"])
        run = entry_runs.get(entry_id)
        result = {"entry": entry, "images": entry["images"],
                  **{kind: direct[entry_id].get(kind) for kind in ("goal", "topic", "review")},
                  "recording": journal._snapshot_run(run, include_history=False) if run else None,
                  "application_references": references[entry_id],
                  "application_generation_status": row.get("application_generation_status")}
        if entry_id in imports:
            result["markdownImport"] = {"imageRefs": imports[entry_id]}
        attachment = attachments.get(entry_id)
        if attachment:
            result["attachment"] = {key: attachment[key] for key in ("kind", "name", "media_type")}
        items.append(result)
    return items