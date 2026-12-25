"""Immediate, field-scoped database access for application production agents."""

import asyncio
from typing import TYPE_CHECKING

from siada.services.proactive.application_files import APPLICATION_FILE_COLUMNS, application_path
from siada.services.proactive.business_services.production import production_context, todo_sources
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService
from siada.services.proactive.journal_prompts import GOAL_DESCRIPTION_MAX_CHARS
from siada.services.proactive.models import MODELS, VOCABULARY, ProactiveError, is_long_topic_note, now
from siada.services.proactive.storage import VERSIONED
from siada.services.proactive.tags import ProductionTags, TAG_TABLES, TAG_APPLICATION_TABLES, TagService

UPDATE_FIELDS = {
    "topics": {"name", "content_path"},
    "goals": {"title", "content", "overview_plan_path", "detailed_plan_path"},
    "goal_progress": set(MODELS["goal_progress"].model_fields)
                     - {"row_version", "created_at", "updated_at", "progress_type"},
    "reviews": {"content"},
}
RESULT_KEYS = {"topics": "topicIds", "goals": "goalIds", "reviews": "reviewIds",
               "goal_progress": "progressIds", "application_entry_relations": "relationIds"}
RECORD_TASK_WRITES = {
    "topic": ({"topics"}, {"topic"}),
    "goal": ({"goals", "goal_progress"}, {"goal", "todo"}),
}

if TYPE_CHECKING:
    from siada.services.proactive.runtime import ProactiveRunRuntime


class ApplicationDatabase:
    """One run owns its receipts; each tool call commits a short transaction."""

    def __init__(self, runtime: "ProactiveRunRuntime", task: dict, snapshot: dict) -> None:
        self.runtime, self.storage = runtime, runtime.storage
        self.task, self.snapshot = task, snapshot
        self.sources = {e["id"]: e for e in snapshot.get("entries", [])}
        self.result = {key: [] for key in RESULT_KEYS.values()}
        self.changed_topic_ids: set[int] = set()
        self.tags = ProductionTags(self)

    def validate_goal_sources(self) -> None:
        if not any(self.result.values()):
            return
        notes = self.task["trigger_content"]["content"]
        sources = todo_sources(self.storage, [note["id"] for note in notes])
        if (not sources or set(self.result["goalIds"]) - {row["goal_id"] for row in sources}
                or set(self.result["progressIds"]) - {row["todo_id"] for row in sources}):
            raise ProactiveError("missing_todo_source", "目标更新需要有明确待办，并关联本次随记。", 409)

    def backfill_source(self, entry_id: int, kind: str, object_id: int) -> int | None:
        with self.storage.transaction() as db:
            if db.scalar(
                """SELECT 1 FROM application_entry_relations
                   WHERE entry_id=? AND application_type=? AND relation_type='source'
                   AND (application_type='topic' OR application_id=?)""",
                (entry_id, kind, object_id),
            ):
                return None
            if kind == "todo":
                goal_id = self.storage._progress_goal(db, object_id)
                if set(self.result["goalIds"]) - {goal_id}:
                    return None
            self._check_relation_source(db, entry_id, self.task["application_type"])
            return self._link_relation(db, {
                "application_type": kind, "application_id": object_id, "entry_id": entry_id,
            })["id"]

    def _check_relation_source(self, db: JournalDBService, entry_id: int, automatic_kind: str | None) -> None:
        entry = self.storage._get(db, "entries", entry_id)
        entry_id = entry["id"]
        if entry_id in self.storage.pending_entry_ids():
            raise ProactiveError("record_not_ready", "The source note is not finalized.", 409)
        if entry_id in self.sources and self.sources[entry_id] != entry:
            raise ProactiveError("stale_source", "The source changed; query its current contents before linking.", 409)
        if automatic_kind == "topic" and not is_long_topic_note(entry["content"]) and db.scalar(
            """SELECT 1 FROM application_entry_relations
               WHERE entry_id=? AND application_type='todo' AND relation_type='source'""", (entry_id,),
        ):
            raise ProactiveError("actionable_topic_source", "已关联待办的短随记不能自动纳入主题。", 409)

    def description(self) -> dict:
        context = production_context(self.storage, self.task)
        vocabulary_fields = {column["name"] for columns in context["schema"].values() for column in columns}
        return {"database_path": str(self.storage.path), "work_dir": str(self.storage.root),
                "topics_directory": str(self.storage.root / "topics"),
                "goals_directory": str(self.storage.root / "goals"),
                "vocabulary": {field: values for field, values in VOCABULARY.items()
                               if field in vocabulary_fields},
                **context,
                "update_fields": {t: sorted(fields) for t, fields in UPDATE_FIELDS.items()}}

    async def __call__(self, request: dict) -> dict:
        kind = request.get("operation") if isinstance(request, dict) else None
        if kind == "query":
            operation = asyncio.create_task(self.runtime.read(self._select, request))
        elif kind == "get":
            operation = asyncio.create_task(self.runtime.read(self.execute, request))
        else:
            operation = asyncio.create_task(self.runtime.call(self.execute, request))
        cancelled = None
        try:
            response = await asyncio.shield(operation)
        except asyncio.CancelledError as exc:
            cancelled = exc
            # Wait for admitted operations so committed writes remain visible to this run.
            try:
                response = await operation
            except Exception:
                raise cancelled
        if kind == "query":
            self._remember_sources(response)
        for table, object_id in response.pop("_changed", []):
            ids = self.result[RESULT_KEYS[table]]
            if object_id not in ids:
                ids.append(object_id)
        self.changed_topic_ids.update(response.pop("_changed_topic_ids", []))
        for kind, object_id in response.pop("_created", []):
            self.tags.created[kind].add(object_id)
        if cancelled is not None:
            raise cancelled
        return response

    def _select(self, request: dict) -> dict:
        sql, params = request.get("sql"), request.get("parameters", [])
        if not isinstance(sql, str) or not isinstance(params, (list, dict)):
            raise ProactiveError("invalid_query", "Supply SQL and JSON parameters.")
        with self.storage.transaction(write=False) as db:
            return db.query_agent(sql, params, tables={*MODELS, *TAG_TABLES, "json_each", "json_tree"})

    def _remember_sources(self, result: dict) -> None:
        """Publish the queried source versions together before returning the tool response."""
        self.sources.update({
            row["id"]: self.storage._decode(row, "entries") for row in result["rows"]
            if {"id", "record_type", "content", "tags", "create_time"}.issubset(row)
        })

    def _versions(self, db, row: dict, table: str) -> dict:
        versions = {}
        if table == "goal_progress":
            parent = self.storage._get(db, "goals", row["parent_id"])
            versions[("goals", parent["id"])] = parent["row_version"]
        return versions

    def _link_relation(self, db: JournalDBService, values: dict) -> dict:
        kind = values["application_type"]
        table = "topics" if kind == "topic" else "goals" if kind == "goal" else "goal_progress"
        target = self.storage._get(db, table, values["application_id"])
        versions = self._versions(db, target, table)
        if table in VERSIONED:
            versions[(table, target["id"])] = target["row_version"]
        return self.storage._relate(db, values, versions)

    def _progress_update(self, db, row, changes, expected):
        self.storage._version(db, "goal_progress", row["id"], expected)
        merged = {k: v for k, v in row.items() if k != "id"} | changes
        if merged["status"] != row["status"] and "completed_at" not in changes:
            merged["completed_at"] = now() if merged["status"] == "done" else None
        merged = self.storage._validate(db, "goal_progress", merged, row["id"])
        merged.update(row_version=row["row_version"] + 1, updated_at=now())
        self.storage._write_row(db, "goal_progress", row["id"], merged)
        self.storage._recompute(db, row, {**merged, "id": row["id"]})
        return self.storage._get(db, "goal_progress", row["id"])

    def _insert_goal_with_todo(
        self, db: JournalDBService, values: dict, request: dict,
    ) -> tuple[dict, dict, list[tuple[str, int]]]:
        initial_todo = request.get("initial_todo")
        entry_ids = request.get("source_entry_ids")
        trigger_ids = {note["id"] for note in self.task["trigger_content"]["content"]}
        todo_fields = UPDATE_FIELDS["goal_progress"] - {"parent_id", "status", "completed_at"}
        if (not isinstance(initial_todo, dict) or initial_todo.keys() - todo_fields
                or not isinstance(entry_ids, list) or not entry_ids
                or any(type(entry_id) is not int or entry_id not in trigger_ids for entry_id in entry_ids)):
            raise ProactiveError("missing_todo_source", "新目标需要提供首条待办和本次随记的来源 ID。", 409)
        if self.storage.pending_entry_ids().intersection(entry_ids):
            raise ProactiveError("record_not_ready", "The source note is not finalized.", 409)
        goal = self.storage._insert(db, "goals", values)
        todo = self.storage._insert(db, "goal_progress", {
            **initial_todo, "progress_type": "todo", "parent_id": goal["id"],
        })
        changed = [("goal_progress", todo["id"])]
        for entry_id in dict.fromkeys(entry_ids):
            if self.storage._get(db, "entries", entry_id) != self.sources.get(entry_id):
                raise ProactiveError("stale_source", "触发记录已更新。", 409)
            current = self.storage._get(db, "goal_progress", todo["id"])
            versions = self._versions(db, current, "goal_progress")
            versions[("goal_progress", todo["id"])] = current["row_version"]
            relation = self.storage._relate(db, {
                "application_type": "todo", "application_id": todo["id"], "entry_id": entry_id,
            }, versions)
            changed.append(("application_entry_relations", relation["id"]))
        return (self.storage._get(db, "goals", goal["id"]),
                self.storage._get(db, "goal_progress", todo["id"]), changed)

    def execute(self, request: dict) -> dict:
        if not isinstance(request, dict):
            raise ProactiveError("invalid_database_request", "Expected a database request object.")
        operation = request.get("operation")
        if operation == "query":
            result = self._select(request)
            self._remember_sources(result)
            return result
        table = request.get("table")
        if operation == "save_topic_content":
            if table != "topics" or self.task.get("application_type") != "topic":
                raise ProactiveError("invalid_application_update", "只能在主题任务中保存主题正文。")
            topic_id = self.storage._id(request.get("id"))
            target = self.task.get("target_topic")
            if target and target["id"] != topic_id:
                raise ProactiveError("invalid_application_update", "只能更新指定主题。")
            content = request.get("content")
            reference = request.get("expected_reference")
            if (not isinstance(content, str) or not content.strip() or "\0" in content
                    or len(content.encode("utf-8")) > 524288 or "expected_reference" not in request
                    or reference is not None and not isinstance(reference, str)):
                raise ProactiveError("invalid_file_content", "请提供有效的主题正文和读取到的正文引用。")
            with self.storage.transaction() as db:
                if not isinstance(db, CloudJournalDBService):
                    raise ProactiveError("unsupported_operation", "请使用本地主题文件工具。")
                db.save_topic_content(topic_id, content, reference)
            return {"id": topic_id, "_changed": [("topics", topic_id)], "_changed_topic_ids": [topic_id]}
        if operation == "get":
            kinds = {table_name: kind for kind, table_name in TAG_APPLICATION_TABLES.items()}
            if table not in kinds:
                raise ProactiveError("invalid_database_request", "Get supports topics and goals.")
            with self.storage.transaction(write=False) as db:
                row = self.storage._get(db, table, request.get("id"))
                row["tags"] = TagService.for_application(db, kinds[table], row["id"])
                if table == "topics" and isinstance(db, CloudJournalDBService):
                    try:
                        content = db.topic_content(row["id"]) if row["content_path"] else None
                        return {"row": row, "content": content}
                    except ProactiveError as exc:
                        if exc.code != "corrupt_file":
                            raise
                        return {"row": row, "content": None, "content_status": "corrupt"}
                return {"row": row, "file_paths": {
                    column: str(application_path(self.storage, table, row, column, db=db))
                    for column in APPLICATION_FILE_COLUMNS[table]}}
        if table == "entries":
            raise ProactiveError("read_only_table", "Production agents cannot insert, update or delete entries.")
        if table not in RESULT_KEYS or operation not in {"insert", "update", "delete"}:
            raise ProactiveError("invalid_database_request", "Unknown business table or operation.")
        target = self.task.get("target_topic")
        if target and (table != "topics" or operation != "update" or request.get("id") != target["id"]):
            raise ProactiveError("invalid_topic_update", "当前任务只能更新当前主题。")
        automatic_kind = (self.task.get("application_type")
                          if self.task.get("trigger_reason") == "record_persisted" else None)
        write_scope = RECORD_TASK_WRITES.get(automatic_kind)
        if write_scope and table != "application_entry_relations" and table not in write_scope[0]:
            raise ProactiveError("invalid_application_update", "只能更新本次生成任务所属的应用类型。")
        values = request.get("values", {})
        if not isinstance(values, dict):
            raise ProactiveError("invalid_database_request", "Values must be a JSON object.")
        values = dict(values)
        if values.keys() & {"id", "row_version", "create_time", "created_at", "updated_at",
                            "has_interactive_page", "interactive_page_url"}:
            raise ProactiveError("immutable_field", "Identity, timestamps and versions are maintained by the service.")
        if operation == "update" and (table not in UPDATE_FIELDS or values.keys() - UPDATE_FIELDS[table]):
            raise ProactiveError("immutable_field", "The requested fields are not editable by production agents.")
        if table == "goals" and self.task.get("application_type") == "goal":
            content = values.get("content")
            if isinstance(content, str) and len(content) > GOAL_DESCRIPTION_MAX_CHARS:
                raise ProactiveError(
                    "goal_description_too_long",
                    f"Goal description has {len(content)} characters. Rewrite it in at most "
                    f"{GOAL_DESCRIPTION_MAX_CHARS} characters, keeping the intended outcome "
                    "and essential context, then retry.",
                )
        changed = []
        initial_todo = None
        with self.storage.transaction() as db:
            row = self.storage._get(db, table, request.get("id")) if operation != "insert" else None
            if table == "application_entry_relations" and write_scope:
                relation = row if row is not None else values
                if relation.get("application_type") not in write_scope[1]:
                    raise ProactiveError("invalid_application_update", "只能更新本次生成任务所属的应用类型。")
            if operation == "delete":
                if table != "application_entry_relations":
                    raise ProactiveError("unsupported_operation", "Only relationship deletion is available to production agents.")
                if row["application_type"] == "review":
                    raise ProactiveError("invalid_review_update", "Update review content to change its source relationships.")
                db.write("DELETE FROM application_entry_relations WHERE id=?", (row["id"],))
                from siada.services.proactive.models import APPLICATION_TABLES
                self.storage._touch(db, APPLICATION_TABLES[row["application_type"]], row["application_id"])
                if row["application_type"] == "goal":
                    self.storage._invalidate_goal_plans(db, row["application_id"])
                saved = row
            elif table == "reviews":
                from siada.services.proactive.reviews import CLI_SOURCE, ReviewService
                review = ({k: row[k] for k in ("review_type", "start_date", "end_date")} if row else {}) | values
                if self.task.get("application_type") == "review" and (
                    review.get("review_type"), review.get("start_date"), review.get("end_date")
                ) != (self.snapshot["review_type"], self.snapshot["start_date"], self.snapshot["end_date"]):
                    raise ProactiveError("invalid_period", "Write only the current review period.")
                service = ReviewService(self.storage)
                if self.task.get("application_type") == "review":
                    review["source_review_ids"] = self.snapshot.get("source_review_ids", [])
                entry_ids = request.get("source_entry_ids")
                independent = (self.task.get("application_type") == "review"
                               and not self.snapshot["entries"]
                               and bool(self.snapshot.get("cli_activity") or self.snapshot.get("source_reviews")))
                if not isinstance(entry_ids, list) or (not entry_ids and not independent):
                    raise ProactiveError("unknown_source", "生成回顾必须提供 source_entry_ids。")
                content = review.get("content")
                self.storage._check_review(db, review, entry_ids, generated=not independent)
                if self.task.get("application_type") == "review":
                    service.validate_proposal_in_transaction(db, self.snapshot, content, entry_ids)
                if independent and self.snapshot.get("cli_activity") and not content.endswith(CLI_SOURCE):
                    content = f"{content.rstrip()}\n\n{CLI_SOURCE}"
                saved = service._write(db, review, content, entry_ids, independent_evidence=independent)
                if saved is None:
                    response = {"row": None}
                    changed.extend([("reviews", row["id"])] if row else [])
                    saved = None
            elif table == "application_entry_relations":
                self._check_relation_source(db, values["entry_id"], automatic_kind)
                if values["application_type"] == "review":
                    raise ProactiveError("invalid_review_update", "Review content maintains its source relationships.")
                saved = self._link_relation(db, values)
            elif operation == "insert":
                if table == "goals" and automatic_kind == "goal":
                    saved, initial_todo, changed = self._insert_goal_with_todo(db, values, request)
                elif table == "goal_progress":
                    status = values.pop("status", "todo")
                    completed = values.pop("completed_at", None)
                    source_id = None
                    if automatic_kind == "goal":
                        notes = self.task["trigger_content"]["content"]
                        if (len(notes) == 1 and values.get("parent_id") in self.result["goalIds"]
                                and self.storage._entry_goal(db, notes[0]["id"]) == values["parent_id"]):
                            self._check_relation_source(db, notes[0]["id"], automatic_kind)
                            source_id = notes[0]["id"]
                    saved = self.storage._insert(db, table, values)
                    if status != "todo" or completed is not None:
                        completion = completed if completed is not None else now() if status == "done" else None
                        saved = self._progress_update(db, saved, {"status": status, "completed_at": completion},
                                                      saved["row_version"])
                    if source_id is not None:
                        relation = self._link_relation(db, {
                            "application_type": "todo", "application_id": saved["id"], "entry_id": source_id,
                        })
                        changed.append(("application_entry_relations", relation["id"]))
                        saved = self.storage._get(db, table, saved["id"])
                else:
                    saved = self.storage._insert(db, table, values)
            else:
                expected = request.get("expected_row_version", row.get("row_version"))
                saved = (self._progress_update(db, row, values, expected) if table == "goal_progress" else
                         self.storage._update(db, table, row["id"], values, expected))
            if saved is not None:
                changed.append((table, saved["id"]))
                response = {"row": saved}
                if initial_todo is not None:
                    response["initial_todo"] = initial_todo
            if table in APPLICATION_FILE_COLUMNS and not (table == "topics" and isinstance(db, CloudJournalDBService)):
                response["file_paths"] = {c: str(application_path(self.storage, table, saved, c, db=db))
                                          for c in APPLICATION_FILE_COLUMNS[table]}
        response["_changed"] = changed
        if table == "topics" and saved != row:
            response["_changed_topic_ids"] = [saved["id"]]
        if table == "reviews" and saved is not None and self.task.get("application_type") == "review":
            # Advance only after commit, preserving the snapshot on storage failure.
            self.snapshot["current"] = saved
            if "owners" in self.snapshot:
                owners = {str(entry_id): saved["id"] if entry_id in saved["source_entry_ids"] else None
                          for entry_id in self.sources}
                self.snapshot["owners"].update(owners)
                self.snapshot["date_owners"].update(
                    {key: owner for key, owner in owners.items() if key in self.snapshot["date_owners"]})
        response["_created"] = [
            ("topic" if table == "topics" else "goal", saved["id"])
        ] if operation == "insert" and table in {"topics", "goals"} else []
        return response