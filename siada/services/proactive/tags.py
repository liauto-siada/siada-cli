"""Shared topic/goal labels and immediate, validated many-to-many assignments."""

import asyncio
from typing import TYPE_CHECKING, Literal

from pydantic import Field, ValidationError, field_validator

from siada.services.proactive.models import PositiveID, ProactiveError, StrictModel, now
from siada.services.proactive.db.journal_db import JournalDBService, read_all_pages
from siada.services.proactive.storage import ProactiveStorage

TAG_TABLES = {"tags", "application_tag_relations"}
TAG_APPLICATION_TABLES = {"topic": "topics", "goal": "goals"}

if TYPE_CHECKING:
    from siada.services.proactive.application_database import ApplicationDatabase


class TagName(StrictModel):
    name: str = Field(min_length=1, max_length=1000)

    @field_validator("name")
    @classmethod
    def clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Tag names cannot be blank.")
        return value


class TagUpdate(TagName):
    id: PositiveID
    expected_name: str


class TagID(StrictModel):
    id: PositiveID


class TagLink(StrictModel):
    tag_id: PositiveID
    application_type: Literal["topic", "goal"]
    application_id: PositiveID


class TagService:
    """Tag names may repeat; assignments preserve stable tag and application identities."""

    def __init__(self, storage: ProactiveStorage) -> None:
        self.storage = storage

    @staticmethod
    def for_application(db: JournalDBService, application_type: str, application_id: int) -> list[dict]:
        """Return the current tag identities and names in the object's read transaction."""
        return read_all_pages(db,
            """SELECT t.id,t.name FROM tags t JOIN application_tag_relations r ON r.tag_id=t.id
               WHERE r.application_type=? AND r.application_id=? ORDER BY t.id,r.id""",
            (application_type, application_id),
        )

    def application_tags(self, application_type: str, application_id: int) -> dict:
        """Validate the object before returning its current label assignments."""
        if application_type not in TAG_APPLICATION_TABLES:
            raise ProactiveError("invalid_tag_target", "Tags apply only to topics and goals.")
        with self.storage.transaction(write=False) as db:
            self.storage._get(db, TAG_APPLICATION_TABLES[application_type], application_id)
            return {"items": self.for_application(db, application_type, application_id)}

    def execute(self, request: dict) -> dict:
        if not isinstance(request, dict):
            raise ProactiveError("invalid_tag_request", "Expected a tag request object.")
        body = dict(request)
        operation = body.pop("operation", None)
        models = {"list": StrictModel, "create": TagName, "update": TagUpdate,
                  "applications": TagID, "link": TagLink, "unlink": TagLink}
        if not isinstance(operation, str) or operation not in models:
            raise ProactiveError("invalid_tag_request", "Unknown tag operation.")
        try:
            body = models[operation].model_validate(body).model_dump()
        except ValidationError as exc:
            raise ProactiveError("invalid_tag_request", str(exc)) from exc
        with self.storage.transaction(write=operation not in {"list", "applications"}) as db:
            if operation == "list":
                return {"items": read_all_pages(db, "SELECT * FROM tags ORDER BY updated_at DESC,id DESC")}
            if operation == "create":
                result = db.write(
                    "INSERT INTO tags(name,create_time,updated_at) VALUES(?,?,?) RETURNING *",
                    (body["name"], now(), now()),
                    returning="row",
                )
                return {"tag": result["row"]}
            if operation in {"update", "applications"}:
                tag = db.one("SELECT * FROM tags WHERE id=?", (body["id"],))
                if tag is None:
                    raise ProactiveError("tag_not_found", "标签不存在。", 404)
                if operation == "update":
                    if tag["name"] != body["expected_name"]:
                        raise ProactiveError("tag_conflict", "标签已修改，请重新读取。", 409)
                    db.write("UPDATE tags SET name=?,updated_at=? WHERE id=?",
                               (body["name"], now(), body["id"]))
                    return {"tag": db.one("SELECT * FROM tags WHERE id=?", (body["id"],))}
                items = []
                for relation in read_all_pages(db,
                    "SELECT * FROM application_tag_relations WHERE tag_id=? ORDER BY id", (body["id"],)
                ):
                    kind = relation["application_type"]
                    application = self.storage._get(
                        db, TAG_APPLICATION_TABLES[kind], relation["application_id"])
                    items.append({"application_type": kind, "application": application})
                return {"tag": tag, "items": items}
            if db.scalar("SELECT 1 FROM tags WHERE id=?", (body["tag_id"],)) is None:
                raise ProactiveError("tag_not_found", "标签不存在。", 404)
            self.storage._get(db, TAG_APPLICATION_TABLES[body["application_type"]], body["application_id"])
            parameters = (body["tag_id"], body["application_type"], body["application_id"])
            if operation == "unlink":
                db.write("""DELETE FROM application_tag_relations
                    WHERE tag_id=? AND application_type=? AND application_id=?""", parameters)
                return {"unlinked": True}
            db.write("""INSERT INTO application_tag_relations
                (tag_id,application_type,application_id,create_time) VALUES(?,?,?,?)
                ON CONFLICT(tag_id,application_type,application_id) DO NOTHING""", (*parameters, now()))
            return {"relation": db.one("""SELECT * FROM application_tag_relations
                WHERE tag_id=? AND application_type=? AND application_id=?""", parameters)}


class ProductionTags:
    """A run owns its inventory receipt and newly created application identities."""

    def __init__(self, database: "ApplicationDatabase") -> None:
        self.database = database
        self.service = TagService(database.storage)
        self.listed = False
        self.created: dict[str, set[int]] = {"topic": set(), "goal": set()}

    async def __call__(self, request: dict) -> dict:
        if not isinstance(request, dict):
            raise ProactiveError("invalid_tag_request", "Expected a tag request object.")
        operation = request.get("operation")
        if not isinstance(operation, str):
            raise ProactiveError("invalid_tag_request", "Expected a tag operation name.")
        kind = self.database.task.get("application_type")
        if kind == "review" and operation not in {"list", "applications"}:
            raise ProactiveError("invalid_tag_target", "Review tasks can only read tags.")
        if operation in {"link", "unlink"} and kind is not None and request.get("application_type") != kind:
            raise ProactiveError("invalid_tag_target", "Tag only the current application type.")
        if operation in {"create", "link"} and not self.listed:
            raise ProactiveError("tag_inventory_required", "List all tags before creating or assigning a tag.")
        execute = self.database.runtime.read if operation in {"list", "applications"} else self.database.runtime.call
        operation_task = asyncio.create_task(execute(self.service.execute, request))
        cancelled = None
        try:
            result = await asyncio.shield(operation_task)
        except asyncio.CancelledError as exc:
            cancelled = exc
            try:
                result = await operation_task
            except Exception:
                raise cancelled
        if operation == "list":
            self.listed = True
        if operation in {"link", "unlink"}:
            key = {"topic": "topicIds", "goal": "goalIds"}[request["application_type"]]
            ids = self.database.result[key]
            if request["application_id"] not in ids:
                ids.append(request["application_id"])
        if cancelled is not None:
            raise cancelled
        return result

    def required_ids(self, application_type: str | None) -> set[int]:
        """Only new applications require tagging; updates may retain their current tags."""
        if application_type not in TAG_APPLICATION_TABLES:
            return set()
        ids = set(self.created[application_type])
        ids.update(self.database.task.get("tagging_application_ids", []))
        return ids

    def missing_ids(self, application_type: str | None) -> set[int]:
        """Identify saved new applications that still need a tag on explicit retry."""
        ids = self.required_ids(application_type)
        missing = set()
        with self.database.storage.transaction(write=False) as db:
            for object_id in ids:
                self.database.storage._get(db, TAG_APPLICATION_TABLES[application_type], object_id)
                if not db.scalar(
                    """SELECT 1 FROM application_tag_relations
                       WHERE application_type=? AND application_id=?""", (application_type, object_id)
                ):
                    missing.add(object_id)
        return missing

    def validate(self, application_type: str | None) -> None:
        """Reject a successful creation that left a new application untagged."""
        missing = self.missing_ids(application_type)
        if missing:
            raise ProactiveError("application_tag_required",
                                f"Assign a suitable tag to new {application_type} IDs {sorted(missing)}.")