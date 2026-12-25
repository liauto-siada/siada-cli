"""Topic commands preserve the independent goal and review ownership classes."""

import hashlib
from typing import Literal

from pydantic import Field

from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, read_all_pages
from siada.services.proactive.models import Entry, PositiveID, ProactiveError, StrictModel, Title, now
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.tags import TagService


PREVIEW_SOURCE_LIMIT = 4096
TOPIC_PREVIEW_BATCH_SIZE = 50


class TopicCreate(StrictModel):
    name: Title


class TopicEdit(TopicCreate):
    expected_updated_at: str
    expected_name: str


class TopicContentEdit(TopicEdit):
    content: str = Field(min_length=1, max_length=100000)
    expected_content_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")


class TopicSupplement(StrictModel):
    content: str = Field(min_length=1, max_length=10000)
    expected_updated_at: str
    expected_content_hash: str | None = Field(pattern=r"^[a-f0-9]{64}$")


class TopicLink(StrictModel):
    expected_topic_id: PositiveID | None
    topic_id: PositiveID | None = None


class TopicPreviewBatch(StrictModel):
    topicIds: list[PositiveID] = Field(min_length=1, max_length=TOPIC_PREVIEW_BATCH_SIZE)


class TopicService:
    def __init__(self, storage: ProactiveStorage, *, has_local_page=None) -> None:
        self.storage = storage
        self._has_local_page = has_local_page

    def _normalize_page(self, topic: dict) -> dict:
        if (
            self._has_local_page is not None
            and topic.get("has_interactive_page")
            and not self._has_local_page("topic", topic["id"], topic.get("interactive_page_url"))
        ):
            return {**topic, "has_interactive_page": False, "interactive_page_url": None}
        return topic

    def listing(self) -> dict:
        with self.storage.transaction(write=False) as db:
            counts = {row["application_id"]: row["total"] for row in read_all_pages(db, """
                SELECT application_id,count(*) AS total FROM application_entry_relations
                WHERE application_type='topic' GROUP BY application_id ORDER BY application_id
            """)}
            items = [
                self._normalize_page({**self.storage._decode(row, "topics"), "entryCount": counts.get(row["id"], 0)})
                for row in read_all_pages(db, "SELECT * FROM topics ORDER BY updated_at DESC,id DESC")
            ]
            return {"items": items}

    def navigation(self) -> dict:
        """Read the two-level index in one snapshot, without loading topic bodies."""
        with self.storage.transaction(write=False) as db:
            rows = read_all_pages(db, """
                SELECT g.id,g.name,g.updated_at,max(t.updated_at) AS topic_updated_at,
                    max(r.create_time) AS linked_at
                FROM tags g LEFT JOIN application_tag_relations r
                    ON r.tag_id=g.id AND r.application_type='topic'
                LEFT JOIN topics t ON t.id=r.application_id
                GROUP BY g.id,g.name,g.updated_at ORDER BY g.id
            """)
            tags = {}
            for row in rows:
                updated_at = max(value for value in (row["updated_at"], row["topic_updated_at"], row["linked_at"])
                                 if value is not None)
                tags[row["id"]] = {"id": row["id"], "name": row["name"], "updated_at": updated_at, "topics": []}
            for row in read_all_pages(db, """
                SELECT r.tag_id,t.id,t.name,t.updated_at
                FROM application_tag_relations r JOIN topics t ON t.id=r.application_id
                WHERE r.application_type='topic'
                ORDER BY t.updated_at DESC,t.id DESC,r.id
            """):
                tags[row["tag_id"]]["topics"].append({
                    key: row[key] for key in ("id", "name", "updated_at")
                })
            return {"items": sorted(tags.values(), key=lambda row: (row["updated_at"], row["id"]), reverse=True)}

    def _detail(self, db, topic_id: int) -> dict:
        topic = self._normalize_page(self.storage._get(db, "topics", topic_id))
        columns = ",".join(f"e.{column}" for column in ("id", *Entry.model_fields))
        entries = [self.storage._decode(row, "entries") for row in read_all_pages(db,
            f"""SELECT {columns} FROM entries e JOIN application_entry_relations r ON r.entry_id=e.id
               WHERE r.application_type='topic' AND r.application_id=?
               ORDER BY coalesce(e.occurred_time,e.create_time),e.id,r.id""", (topic_id,))]
        return {**topic, "entryCount": len(entries), "entries": entries,
                "earliest": entries[0] if entries else None, "latest": entries[-1] if entries else None}

    def detail(self, topic_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            return self._detail(db, topic_id)

    def create(self, body: TopicCreate) -> dict:
        with self.storage.transaction() as db:
            name = body.name.strip()
            topic_id = db.scalar("SELECT id FROM topics WHERE name=?", (name,))
            if topic_id is None:
                topic_id = self.storage._insert(db, "topics", {"name": name})["id"]
            return self._detail(db, topic_id)

    def edit(self, topic_id: int, body: TopicEdit) -> dict:
        with self.storage.transaction() as db:
            topic = self.storage._get(db, "topics", topic_id)
            if (topic["updated_at"], topic["name"]) != (body.expected_updated_at, body.expected_name):
                raise ProactiveError("topic_conflict", "主题已更新，请刷新。", 409)
            self.storage._update(db, "topics", topic_id, {"name": body.name})
            return self._detail(db, topic_id)

    def link(self, entry_id: int, body: TopicLink) -> dict:
        with self.storage.transaction() as db:
            self.storage._get(db, "entries", entry_id)
            current = db.scalar("""SELECT application_id FROM application_entry_relations
                WHERE entry_id=? AND application_type='topic'""", (entry_id,))
            if current != body.expected_topic_id:
                raise ProactiveError("topic_relation_conflict", "主题关联已改变，请刷新。", 409)
            if body.topic_id is not None:
                self.storage._get(db, "topics", body.topic_id)
            if current != body.topic_id:
                db.write("DELETE FROM application_entry_relations WHERE entry_id=? AND application_type='topic'", (entry_id,))
                if body.topic_id is not None:
                    self.storage._relate(db, {"application_type": "topic",
                        "application_id": body.topic_id, "entry_id": entry_id}, {})
                for topic_id in {current, body.topic_id} - {None}:
                    db.write("UPDATE topics SET content_path=NULL,updated_at=? WHERE id=?", (now(), topic_id))
            return {"entryId": entry_id, "topicId": body.topic_id}

    def _read_content(self, db: JournalDBService, topic: dict) -> tuple[str | None, str]:
        try:
            if isinstance(db, CloudJournalDBService):
                text = db.topic_content(topic["id"]) if topic["content_path"] is not None else None
            else:
                text = self.storage._read_markdown("topics", topic, "content_path")
        except ProactiveError as exc:
            if exc.code not in {"missing_file", "corrupt_file"}:
                raise
            return None, "corrupt"
        return text, "ready" if text is not None else "missing"

    def preview(self, topic_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            return {"content": self._preview(db, topic_id)}

    def _preview(self, db: JournalDBService, topic_id: int) -> str | None:
        topic = self.storage._get(db, "topics", topic_id)
        text, _ = self._read_content(db, topic)
        if text and text.strip():
            return text[:PREVIEW_SOURCE_LIMIT]
        return db.scalar("""
            SELECT substr(e.content,1,?) FROM entries e
            JOIN application_entry_relations r ON r.entry_id=e.id
            WHERE r.application_type='topic' AND r.application_id=?
            ORDER BY coalesce(e.occurred_time,e.create_time) DESC,e.id DESC LIMIT 1
        """, (PREVIEW_SOURCE_LIMIT, topic_id))

    def previews(self, body: TopicPreviewBatch) -> dict:
        ids = list(dict.fromkeys(body.topicIds))
        with self.storage.transaction(write=False) as db:
            if isinstance(db, CloudJournalDBService):
                try:
                    return db.topic_previews(ids)
                except ProactiveError as exc:
                    if exc.status != 404:
                        raise
                # A client can start before the cloud service has the batch route.
                previews = {}
                for topic_id in ids:
                    try:
                        previews[topic_id] = self._preview(db, topic_id)
                    except ProactiveError as exc:
                        if exc.status not in {404, 503}:
                            raise
                return {"previews": previews}

            placeholders = ",".join("?" for _ in ids)
            rows = db.all(f"SELECT id,name,content_path FROM topics WHERE id IN ({placeholders})", ids)
            previews = {}
            for topic in rows:
                text, _ = self._read_content(db, topic)
                previews[topic["id"]] = text[:PREVIEW_SOURCE_LIMIT] if text and text.strip() else None
            missing = [topic_id for topic_id, content in previews.items() if content is None]
            if missing:
                placeholders = ",".join("?" for _ in missing)
                for row in db.all(f"""
                    SELECT t.id, (SELECT substr(e.content,1,?) FROM entries e
                        JOIN application_entry_relations r ON r.entry_id=e.id
                        WHERE r.application_type='topic' AND r.application_id=t.id
                        ORDER BY coalesce(e.occurred_time,e.create_time) DESC,e.id DESC LIMIT 1) AS content
                    FROM topics t WHERE t.id IN ({placeholders})
                """, (PREVIEW_SOURCE_LIMIT, *missing)):
                    previews[row["id"]] = row["content"]
            return {"previews": previews}

    def reading(self, topic_id: int, view: Literal["auto", "text"], include_tags: bool) -> dict:
        with self.storage.transaction(write=False) as db:
            topic = self._normalize_page(self.storage._get(db, "topics", topic_id))
            topic["entryCount"] = db.scalar("""
                SELECT count(*) FROM application_entry_relations
                WHERE application_type='topic' AND application_id=?
            """, (topic_id,))
            result = {"topic": topic}
            if include_tags:
                result["tags"] = TagService.for_application(db, "topic", topic_id)
            if view == "text" or not topic["has_interactive_page"]:
                result.update(self._content_fields(db, topic))
            return result

    def source_ids(self, topic_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            return {"sourceIds": [str(entry_id) for entry_id in self.storage._related_ids(db, "topic", topic_id)]}

    def _content_fields(self, db: JournalDBService, topic: dict) -> dict:
        text, status = self._read_content(db, topic)
        return {"content": text, "status": status,
                "contentHash": hashlib.sha256(text.encode("utf-8")).hexdigest() if text is not None else None}

    def content(self, topic_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            topic = self._detail(db, topic_id)
            return {"topic": topic, **self._content_fields(db, topic),
                    "sourceIds": [str(entry["id"]) for entry in topic["entries"]]}

    def save_content(self, topic_id: int, body: TopicContentEdit) -> dict:
        with self.storage.write_files():
            current = self.content(topic_id)
            topic = current["topic"]
            if (topic["name"], topic["updated_at"], current["contentHash"]) != (
                body.expected_name, body.expected_updated_at, body.expected_content_hash
            ):
                raise ProactiveError("topic_conflict", "主题已更新，请核对最新内容后再保存。", 409)
            self.storage.publish_file("topics", topic_id, "content", body.content, topic_name=body.name)
            return self.content(topic_id)

    def prepare_supplement(self, topic_id: int, body: TopicSupplement, queued: bool = False) -> dict:
        current = self.content(topic_id)
        if not body.content.strip():
            raise ProactiveError("invalid_content", "补充内容不能为空。")
        if not queued and (current["topic"]["updated_at"], current["contentHash"]) != (
            body.expected_updated_at, body.expected_content_hash
        ):
            raise ProactiveError("topic_conflict", "主题已更新，请核对最新内容后再补充。", 409)
        return current
