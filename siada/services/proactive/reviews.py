"""Calendar reviews with sources owned by the shared application relation table."""

import calendar
import hashlib
import re
from datetime import date, timedelta
from pathlib import Path

from pydantic import Field
from typing import Literal

from siada.services.proactive.db.journal_db import (
    CloudJournalDBService, JournalDBService, read_all_pages, read_id_batches,
)
from siada.services.proactive.models import (
    PositiveID, ProactiveError, StrictModel, VOCABULARY, check_time, encode, review_record_time,
)


def period(kind: str, day: str) -> tuple[str, str]:
    if kind not in VOCABULARY["review_type"]:
        raise ProactiveError("invalid_period", "未知回顾类型。")
    try:
        check_time(day, date_only=True)
        start = date.fromisoformat(day)
        if kind == "weekly":
            start -= timedelta(days=start.weekday())
        elif kind == "monthly":
            start = start.replace(day=1)
        end = start + timedelta(days=6) if kind == "weekly" else (
            start.replace(day=calendar.monthrange(start.year, start.month)[1]) if kind == "monthly" else start)
        return start.isoformat(), end.isoformat()
    except (ValueError, TypeError):
        raise ProactiveError("invalid_period", "回顾日期无效。") from None


def next_start(end: str) -> str:
    return (date.fromisoformat(end) + timedelta(days=1)).isoformat()


class ReviewEdit(StrictModel):
    expected_row_version: int = Field(ge=1)
    content: str
    source_entry_ids: list[PositiveID]


class ReviewGenerate(StrictModel):
    review_type: Literal["weekly", "monthly"]
    date: str
    source_dates: list[str] = Field(min_length=1, max_length=31)


class DailyReviewGenerate(StrictModel):
    date: str


class ReviewLink(StrictModel):
    review_id: PositiveID | None
    expected_review_id: PositiveID | None
    updates: dict[str, ReviewEdit]


CLI_SOURCE = "*来源：Siada CLI 工作记录*"


class ReviewService:
    def __init__(self, storage, *, has_local_page=None) -> None:
        self.storage = storage
        self._has_local_page = has_local_page

    def _normalize_page(self, review: dict) -> dict:
        if (
            self._has_local_page is not None
            and review.get("has_interactive_page")
            and not self._has_local_page("review", review["id"], review.get("interactive_page_url"))
        ):
            return {**review, "has_interactive_page": False, "interactive_page_url": None}
        return review

    def _detail(self, db: JournalDBService, review_id: int) -> dict:
        return self._detail_from_review(db, self.storage._get(db, "reviews", review_id))

    def _detail_from_review(self, db: JournalDBService, review: dict) -> dict:
        source_ids = (sorted(self.summary_source_ids(db, review["source_review_ids"]))
                      if review["source_review_ids"] else self.storage._related_ids(db, "review", review["id"]))
        rows = read_id_batches(db, "SELECT * FROM entries WHERE id IN ({ids}) ORDER BY id", source_ids)
        source_rows = {row["id"]: self.storage._decode(row, "entries") for row in rows}
        if len(source_rows) != len(set(source_ids)):
            raise ProactiveError("object_not_found", "The requested business object does not exist.", 404)
        sources = [source_rows[entry_id] for entry_id in source_ids]
        self.storage._validate_review_sources(db, review, source_rows, generated=False, allow_missing_sources=True)
        statistics = self.statistics(db, review, sources, current_sources=source_rows)
        # A JS-safe content token protects edits without storing a revision column.
        versioned_content = {key: value for key, value in review.items()
                             if key not in {"has_interactive_page", "interactive_page_url"}}
        version = int(hashlib.sha256(encode([versioned_content, sources, statistics]).encode()).hexdigest()[:13], 16) + 1
        source_reviews = [row for source_id in review["source_review_ids"]
                          if (row := db.one(
                              "SELECT id,review_type,start_date,end_date FROM reviews WHERE id=?", (source_id,)))]
        return self._normalize_page({**review, "sources": sources, "source_entry_ids": source_ids,
                "source_reviews": source_reviews,
                "row_version": version, "statistics": statistics})

    def summary_source_ids(self, db, review_ids: list[int], seen=None) -> set[int]:
        """Resolve lower-period evidence without claiming its record ownership."""
        seen = set() if seen is None else seen
        ids = set()
        for review_id in review_ids:
            if review_id in seen:
                raise ProactiveError("invalid_review", "回顾来源存在循环。")
            seen.add(review_id)
            review = self.storage._get(db, "reviews", review_id)
            ids.update(self.summary_source_ids(db, review["source_review_ids"], seen)
                       if review["source_review_ids"] else self.storage._related_ids(db, "review", review_id))
            seen.remove(review_id)
        return ids

    def generation_sources(self, kind: str, day: str) -> dict:
        """List lower-period reviews intersecting the chosen calendar period."""
        if kind == "daily":
            snapshot = self.prepare_daily(DailyReviewGenerate(date=day))
            return {key: snapshot[key] for key in ("review_type", "start_date", "end_date")} | {
                "items": [{"id": entry["id"]} for entry in snapshot["entries"]],
                "has_cli": bool(snapshot.get("cli_activity")),
                "existing_review_id": snapshot["current"]["id"] if snapshot["current"] else None,
            }
        if kind not in {"weekly", "monthly"}:
            raise ProactiveError("invalid_period", "未知回顾类型。")
        start, end = period(kind, day)
        lower = "daily" if kind == "weekly" else "weekly"
        with self.storage.transaction(write=False) as db:
            rows = db.all(
                "SELECT id,review_type,start_date,end_date FROM reviews "
                "WHERE review_type=? AND start_date<=? AND end_date>=? ORDER BY start_date,id",
                (lower, end, start))
            current_id = db.scalar(
                "SELECT id FROM reviews WHERE review_type=? AND start_date=?", (kind, start))
            return {"review_type": kind, "start_date": start, "end_date": end,
                    "items": rows, "existing_review_id": current_id}

    def prepare_summary(self, body: ReviewGenerate) -> dict:
        """Snapshot every selected review and the replacement target before the model call."""
        available = self.generation_sources(body.review_type, body.date)
        if len(set(body.source_dates)) != len(body.source_dates):
            raise ProactiveError("invalid_period", "来源日期不能重复。")
        by_date = {row["start_date"]: row for row in available["items"]}
        if not set(body.source_dates).issubset(by_date):
            raise ProactiveError("missing_review", "所选日期没有对应回顾，或不属于目标周期。")
        with self.storage.transaction(write=False) as db:
            reviews = [self._detail(db, by_date[day]["id"]) for day in sorted(body.source_dates)]
            if any(not review["sources"] and not self._has_cli_source(db, review) for review in reviews):
                raise ProactiveError("missing_review", "所选回顾没有可用于总结的内容。")
            current_id = db.scalar("SELECT id FROM reviews WHERE review_type=? AND start_date=?",
                                   (body.review_type, available["start_date"]))
            entries = {entry["id"]: entry for review in reviews for entry in review["sources"]}
            snapshot = {key: available[key] for key in ("review_type", "start_date", "end_date")} | {
                "source_reviews": reviews,
                "source_review_ids": [review["id"] for review in reviews],
                "entries": list(entries.values()),
                "current": self._detail(db, current_id) if current_id is not None else None,
            }
            snapshot["statistics"] = self.statistics(db, snapshot, snapshot["entries"])
            return snapshot

    def _has_cli_source(self, db, review: dict) -> bool:
        if review["review_type"] == "daily":
            return CLI_SOURCE in review["content"]
        return any(CLI_SOURCE in self.storage._get(db, "reviews", source_id)["content"]
                   for source_id in review["source_review_ids"])

    def _validate_target(self, db, snapshot: dict) -> None:
        current_id = db.scalar("SELECT id FROM reviews WHERE review_type=? AND start_date=?",
                               (snapshot["review_type"], snapshot["start_date"]))
        current = self._detail(db, current_id) if current_id is not None else None
        previous = snapshot["current"]
        if (current["row_version"] if current else None) != (previous["row_version"] if previous else None):
            raise ProactiveError("version_conflict", "目标回顾已更新，请重新生成。", 409)

    def _validate_summary_snapshot(self, db, snapshot: dict) -> None:
        for review in snapshot["source_reviews"]:
            if self._detail(db, review["id"])["row_version"] != review["row_version"]:
                raise ProactiveError("stale_source", "来源回顾已更新，请重新生成。", 409)
        self._validate_target(db, snapshot)

    def detail(self, review_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            return self._detail(db, review_id)

    def daily_detail(self, day: str) -> dict:
        start, _ = period("daily", day)
        with self.storage.transaction(write=False) as db:
            row = db.one("SELECT * FROM reviews WHERE review_type='daily' AND start_date=?", (start,))
            return {"review": self._detail_from_review(db, self.storage._decode(row, "reviews")) if row else None}

    def daily_dates(self, start_date: str, end_date: str) -> dict:
        start, _ = period("daily", start_date)
        end, _ = period("daily", end_date)
        if end < start:
            raise ProactiveError("invalid_period", "结束日期不能早于开始日期。")
        with self.storage.transaction(write=False) as db:
            rows = db.all(
                "SELECT start_date FROM reviews WHERE review_type='daily' "
                "AND start_date>=? AND start_date<=? ORDER BY start_date", (start, end))
            return {"dates": [row["start_date"] for row in rows]}

    def listing(self, review_type=None, start_date=None, limit=50, offset=0) -> dict:
        clauses, args = [], []
        if review_type is not None:
            if review_type not in VOCABULARY["review_type"]:
                raise ProactiveError("invalid_period", "未知回顾类型。")
            clauses.append("review_type=?")
            args.append(review_type)
        if start_date is not None:
            if review_type is None or period(review_type, start_date)[0] != start_date:
                raise ProactiveError("invalid_period", "请指定周期开始日期。")
            clauses.append("start_date=?")
            args.append(start_date)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        with self.storage.transaction(write=False) as db:
            items = [self._detail(db, r["id"]) for r in db.all(
                "SELECT id FROM reviews" + where + " ORDER BY start_date DESC,id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset))]
            total = db.scalar("SELECT count(*) FROM reviews" + where, args)
            return {"items": [{k: item[k] for k in ("id", "review_type", "start_date", "end_date", "create_time", "row_version", "has_interactive_page", "interactive_page_url", "source_review_ids")}
                             | {"title": re.sub(r"^#+\s*", "", item["content"].splitlines()[0])[:160]}
                             for item in items], "total": total}

    def expand(self, db, entry_id: int, seen=None) -> set[int]:
        """Include ancestors of later organization without inventing duplicate experiences."""
        seen = set() if seen is None else seen
        if entry_id in seen:
            return set()
        seen.add(entry_id)
        entry = db.one("SELECT recording_session_path FROM entries WHERE id=?", (entry_id,))
        if entry is None:
            return set()
        result = {entry_id}
        reference = entry["recording_session_path"]
        if reference and not isinstance(db, CloudJournalDBService):
            prefix = str(Path(reference).parent) + "/"
            for sibling in db.all("SELECT id FROM entries WHERE substr(recording_session_path,1,?)=?",
                                  (len(prefix), prefix)):
                result |= self.expand(db, sibling["id"], seen)
        for source in self._recording_sources(db, entry_id, reference):
            result |= self.expand(db, source, seen)
        return result

    def _recording_sources(self, db: JournalDBService, entry_id: int, reference: str | None) -> list[int]:
        if not reference:
            return []
        sources = (db.recording(entry_id)["sourceIds"] if isinstance(db, CloudJournalDBService)
                   else self.storage.files.read_sources(reference))
        return [source for source in sources if source != entry_id]

    def _experience_ids(self, db, entry_id: int, entries: dict[int, dict | None], seen=None) -> set[str]:
        seen = set() if seen is None else seen
        if entry_id in seen:
            return set()
        seen.add(entry_id)
        if entry_id not in entries:
            entries[entry_id] = db.one("SELECT recording_session_path FROM entries WHERE id=?", (entry_id,))
        row = entries[entry_id]
        if row is None:
            return set()
        reference = row["recording_session_path"]
        parents = self._recording_sources(db, entry_id, reference)
        if parents:
            return set().union(*(self._experience_ids(db, i, entries, seen) for i in parents))
        if not reference:
            return {f"entry:{entry_id}"}
        if isinstance(db, CloudJournalDBService):
            return {f"recording:{reference}"}
        return {str(Path(reference).parents[1])}

    def prepare_daily(self, body: DailyReviewGenerate) -> dict:
        """Select finalized records for the requested date, respecting review ownership."""
        day, _ = period("daily", body.date)
        from siada.services.proactive.review_cli import cli_evidence
        activity = cli_evidence(self.storage.root.parent, day)
        snapshots = self.prepare([], day=day)
        if not snapshots[0]["entries"] and not activity:
            raise ProactiveError("missing_review", "当天没有可用的随手记或 Siada CLI 工作记录。")
        if activity:
            snapshots[0]["cli_activity"] = activity
        return snapshots[0]

    def _entries_for_day(self, db: JournalDBService, day: str, pending: set[int]) -> list[dict]:
        rows = read_all_pages(db, "SELECT * FROM entries WHERE substr(COALESCE(occurred_time,create_time),1,10)=? "
                             "ORDER BY id", (day,))
        return [self.storage._decode(row, "entries") for row in rows if row["id"] not in pending]

    def prepare(self, entry_ids: list[int], *, day: str | None = None) -> list[dict]:
        """Prepare daily reviews using event dates, falling back to recording dates."""
        with self.storage.transaction(write=False) as db:
            pending = self.storage.pending_entry_ids()
            owners = {r["entry_id"]: r["application_id"] for r in db.all(
                "SELECT entry_id,application_id FROM application_entry_relations WHERE application_type='review'")}
            days = {day} if day is not None else set()
            for entry_id in entry_ids:
                row = db.one("SELECT e.* FROM entries e WHERE e.id=?", (entry_id,))
                if row is None or entry_id in pending:
                    raise ProactiveError("stale_source", "触发记录已删除或未完成整理。", 409)
                day = review_record_time(row["occurred_time"], row["create_time"])[:10]
                if entry_id in owners:
                    owner = self.storage._get(db, "reviews", owners[entry_id])
                    if owner["review_type"] != "daily" or owner["start_date"] != day:
                        continue
                days.add(day)
            prepared = []
            for day in sorted(days):
                previous_id = db.scalar("SELECT id FROM reviews WHERE review_type='daily' AND start_date=?", (day,))
                previous = self._detail(db, previous_id) if previous_id is not None else None
                review_id = previous["id"] if previous else None
                source_ids = set(self.storage._related_ids(db, "review", review_id)) if review_id else set()
                date_entries = self._entries_for_day(db, day, pending)
                entries = {entry["id"]: entry for entry in date_entries}
                for entry_id in source_ids:
                    row = db.one("SELECT e.* FROM entries e WHERE e.id=?", (entry_id,))
                    if row and entry_id not in pending:
                        entries[entry_id] = self.storage._decode(row, "entries")
                candidates = {}
                for entry_id, entry in list(entries.items()):
                    if owners.get(entry_id) not in {None, review_id}:
                        continue
                    ancestry = self.expand(db, entry_id)
                    for ancestor in ancestry - entries.keys():
                        row = db.one("SELECT e.* FROM entries e WHERE e.id=?", (ancestor,))
                        if row and ancestor not in pending:
                            entries[ancestor] = self.storage._decode(row, "entries")
                    if any(i not in entries or owners.get(i) not in {None, review_id} for i in ancestry):
                        continue
                    candidates.update({i: entries[i] for i in ancestry})
                review = {"review_type": "daily", "start_date": day, "end_date": day}
                statistics = self.statistics(db, review, list(candidates.values()))
                snapshot = {**review, "entries": list(candidates.values()),
                            "current": previous, "statistics": statistics}
                snapshot["date_entries"] = date_entries
                snapshot["date_owners"] = {str(e["id"]): owners.get(e["id"]) for e in date_entries}
                user_messages = {}
                for entry in candidates.values():
                    if entry["record_type"] != "organized":
                        continue
                    messages = (db.recording(entry["id"])["messages"] if isinstance(db, CloudJournalDBService)
                                else self.storage.read_recording(entry["recording_session_path"]))
                    user_messages[str(entry["id"])] = [message["content"] for message in messages
                                                       if message["role"] == "user"]
                snapshot["user_messages"] = user_messages
                if not candidates and not statistics["actions"] and previous is None and entry_ids:
                    continue
                prepared.append({**snapshot, "owners": {str(i): owners.get(i) for i in candidates}})
            return prepared

    def validate_proposal_in_transaction(self, db, snapshot: dict, content: str, entry_ids: list[int]) -> None:
        """Validate direct database writes against the selected review sources."""
        if "source_reviews" in snapshot:
            self._validate_summary_snapshot(db, snapshot)
        else:
            self._validate_target(db, snapshot)
            date_entries = self._entries_for_day(db, snapshot["start_date"], self.storage.pending_entry_ids())
            if date_entries != snapshot["date_entries"]:
                raise ProactiveError("stale_source", "当天记录已更新，请重新生成。", 409)
            owners = {row["entry_id"]: row["application_id"] for row in db.all(
                "SELECT entry_id,application_id FROM application_entry_relations WHERE application_type='review'")}
            expected_owners = snapshot["date_owners"] | snapshot["owners"]
            if any(owners.get(int(entry_id)) != owner for entry_id, owner in expected_owners.items()):
                raise ProactiveError("stale_source", "来源记录的回顾关联已更新，请重新生成。", 409)
        if self.statistics(db, snapshot, snapshot["entries"]) != snapshot["statistics"]:
            raise ProactiveError("stale_source", "本期完成行动已更新，请重新生成。", 409)
        sources = self._sources(db, content, entry_ids, snapshot)
        if not set(sources).issubset({e["id"] for e in snapshot["entries"]}):
            raise ProactiveError("unknown_source", "回顾只能引用本周期允许使用的记录。")
        for source in snapshot["entries"]:
            if self.storage._get(db, "entries", source["id"]) != source:
                raise ProactiveError("stale_source", "来源记录已更新。", 409)

    def _sources(self, db, content, entry_ids, review, *, allow_missing_sources=False) -> dict[int, dict]:
        if not isinstance(entry_ids, list):
            raise ProactiveError("invalid_source_id", "请提供独立的来源记录 ID 数组。")
        for entry_id in entry_ids:
            self.storage._get(db, "entries", entry_id)
        ids = set().union(*(self.expand(db, self.storage._id(value)) for value in entry_ids))
        sources = {i: self.storage._get(db, "entries", i) for i in ids}
        self.storage._check_review(db, {**review, "content": content}, list(ids),
                                   generated=False, allow_missing_sources=allow_missing_sources)
        return sources

    def statistics(self, db, review, sources, *, current_sources: dict[int, dict] | None = None) -> dict:
        start, end = review["start_date"] + " 00:00:00", next_start(review["end_date"]) + " 00:00:00"
        identities = set()
        experience_rows = dict(current_sources) if current_sources is not None else {}
        for entry in sources:
            if not start <= review_record_time(entry["occurred_time"], entry["create_time"]) < end:
                continue
            identities |= self._experience_ids(db, entry["id"], experience_rows)
        actions = db.all("""SELECT p.id,p.title,p.completed_at,p.parent_id AS goal_id
            FROM goal_progress p
            WHERE p.progress_type='todo' AND p.status='done' AND p.completed_at>=? AND p.completed_at<?
            ORDER BY p.completed_at,p.id""", (start, end))
        goals = {a["goal_id"] for a in actions}
        if current_sources is None:
            # Generation may pass a stale snapshot, so recheck that each record still exists.
            for entry in sources:
                owner = self.storage._entry_goal(db, entry["id"])
                if owner is not None:
                    goals.add(owner)
        else:
            goal_rows = read_id_batches(
                db, "SELECT DISTINCT application_id FROM application_entry_relations "
                "WHERE application_type='goal' AND entry_id IN ({ids}) ORDER BY application_id", current_sources,
            )
            goals.update(row["application_id"] for row in goal_rows)
        return {"entries": len(identities), "completed": len(actions), "goals": len(goals), "actions": actions}

    def _write(self, db, review, content, entry_ids, *, allow_missing_sources=False,
               independent_evidence=False) -> dict | None:
        if isinstance(content, str) and (not content.strip() or (
                not entry_ids and not allow_missing_sources and not independent_evidence)):
            old_id = db.scalar("SELECT id FROM reviews WHERE review_type=? AND start_date=?",
                               (review["review_type"], review["start_date"]))
            if old_id is not None:
                self.storage._invalidate_review_dependents(db, old_id)
                db.write("DELETE FROM application_entry_relations WHERE application_type='review' AND application_id=?", (old_id,))
                db.write("DELETE FROM reviews WHERE id=?", (old_id,))
            return None
        sources = self._sources(db, content, entry_ids, review, allow_missing_sources=allow_missing_sources)
        saved = self.storage._save_review(db, {k: review[k] for k in ("review_type", "start_date", "end_date")}
                                         | {"source_review_ids": review.get("source_review_ids", [])}
                                         | {"content": content}, list(sources), generated=False,
                                         allow_missing_sources=allow_missing_sources)
        return self._detail(db, saved["id"])

    def edit(self, review_id, body: ReviewEdit) -> dict | None:
        with self.storage.transaction() as db:
            current = self._detail(db, review_id)
            if current["row_version"] != body.expected_row_version:
                raise ProactiveError("version_conflict", "回顾已更新，输入已保留，请刷新后重试。", 409)
            if current["source_review_ids"] and set(body.source_entry_ids) != set(current["source_entry_ids"]):
                raise ProactiveError("invalid_review_update", "汇总回顾的来源由所选回顾维护。")
            self._sources(db, body.content, body.source_entry_ids, current, allow_missing_sources=True)
            content = body.content
            if (current["review_type"] == "daily" and not current["sources"] and content.strip()
                    and CLI_SOURCE in current["content"] and CLI_SOURCE not in content):
                content = f"{content.rstrip()}\n\n{CLI_SOURCE}"
            return self._write(db, current, content, body.source_entry_ids, allow_missing_sources=True)

    def link(self, entry_id, body: ReviewLink) -> dict:
        with self.storage.transaction() as db:
            entry = self.storage._get(db, "entries", entry_id)
            old_id = db.scalar("""SELECT application_id FROM application_entry_relations
                WHERE entry_id=? AND application_type='review'""", (entry_id,))
            if old_id != body.expected_review_id:
                raise ProactiveError("relation_conflict", "回顾关联已更新，请刷新。", 409)
            affected = {i for i in (old_id, body.review_id) if i is not None}
            if set(body.updates) != {str(i) for i in affected}:
                raise ProactiveError("invalid_review_update", "必须提供所有受影响回顾的内容。")
            current = {i: self._detail(db, i) for i in affected}
            for i, review in current.items():
                if body.updates[str(i)].expected_row_version != review["row_version"]:
                    raise ProactiveError("version_conflict", "受影响回顾已更新。", 409)
            if body.review_id is not None:
                target = current[body.review_id]
                if target["source_review_ids"]:
                    raise ProactiveError("invalid_review", "汇总回顾引用日报或周报，不能直接关联记录。")
                if review_record_time(entry["occurred_time"], entry["create_time"])[:10] > target["end_date"]:
                    raise ProactiveError("invalid_period", "不能把未来经历作为本期依据。")
            for i, review in current.items():
                removed = set(review["source_entry_ids"]) - set(body.updates[str(i)].source_entry_ids)
                for source_id in removed:
                    self.storage._invalidate_summary_entry(db, source_id)
            for i in affected:
                db.write("DELETE FROM application_entry_relations WHERE application_type='review' AND application_id=?", (i,))
            for i, review in current.items():
                update = body.updates[str(i)]
                sources = self._sources(db, update.content, update.source_entry_ids, review) if update.content.strip() else {}
                if (i == body.review_id) != (entry_id in sources):
                    raise ProactiveError("invalid_review_update", "回顾内容与所选记录关联不一致。")
                self._write(db, review, update.content, update.source_entry_ids)
            return {"reviewId": body.review_id, "affectedIds": sorted(affected)}