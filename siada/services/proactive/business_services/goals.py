"""Goal commands and consistent page snapshots shared by HTTP and agents."""

from datetime import date
from typing import Annotated

from pydantic import Field, StringConstraints, model_validator

from siada.config import config_loader
from siada.services.proactive.business_services.writes import (
    CLOUD_COLLABORATION_COLUMNS, LOCAL_COLUMNS, clear_goal_plan_references,
)
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, read_all_pages, read_id_batches
from siada.services.proactive.models import (
    Body, Goal, PositiveID, ProactiveError, Progress, StrictModel, Title, VOCABULARY,
)
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.journal import JournalService

VersionNumber = Annotated[int, Field(ge=1)]
CARD_TODO_PAGE_SIZE = 10
CARD_TODO_COLUMNS = "p.id,p.parent_id,p.title,p.content,p.status,p.scheduled_date,p.row_version"
CARD_VERSION_CONFLICT = "目标已变化，请重新加载待办。"


class Version(StrictModel):
    table: str
    id: PositiveID
    row_version: VersionNumber

    @model_validator(mode="after")
    def supported(self):
        if self.table not in {"goals", "goal_progress"}:
            raise ValueError("Unsupported version object")
        return self


class Versions(StrictModel):
    expected_versions: list[Version] = Field(default_factory=list)

    def versions(self) -> dict:
        result = {(v.table, v.id): v.row_version for v in self.expected_versions}
        if len(result) != len(self.expected_versions):
            raise ProactiveError("invalid_versions", "Duplicate version objects.")
        return result


class GoalCreate(StrictModel):
    requestId: str
    title: Title
    category: Title | None = None
    content: Body = ""
    lifecycle: str = "pending"


class GoalEdit(StrictModel):
    expected_row_version: VersionNumber
    title: Title | None = None
    category: Title | None = None
    content: Body | None = None
    lifecycle: str | None = None


class DeleteObject(Versions):
    expected_row_version: VersionNumber


class ProgressCreate(Versions):
    requestId: str
    progress_type: str
    parent_id: PositiveID
    title: Title
    content: Body = ""
    scheduled_date: str | None = None
    estimated_hours: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    position: Annotated[int, Field(ge=0)] | None = 0  # Explicit null appends to the goal.
    source_entry_id: PositiveID | None = None


class ProgressEdit(Versions):
    expected_row_version: VersionNumber
    parent_id: PositiveID | None = None
    title: Title | None = None
    content: Body | None = None
    status: str | None = None
    scheduled_date: str | None = None
    estimated_hours: Annotated[float, Field(gt=0, allow_inf_nan=False)] | None = None
    position: Annotated[int, Field(ge=0)] | None = None


class TodoCollaboration(StrictModel):
    target_user_id: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[a-zA-Z0-9._-]{1,64}$")]


class TodoCollaborationRecall(StrictModel):
    expected_row_version: VersionNumber


class GoalLink(Versions):
    expected_goal_id: PositiveID | None
    goal_id: PositiveID | None = None


class Evidence(Versions):
    requestId: str
    expected_row_version: VersionNumber
    entry_id: PositiveID | None = None
    content: Annotated[str, Field(min_length=1, max_length=10000)] | None = None
    occurred_time: str | None = None
    complete: bool = False

    @model_validator(mode="after")
    def source(self):
        if (self.entry_id is None) == (self.content is None):
            raise ValueError("Supply either an existing entry or new result text")
        if self.content is not None and not self.content.strip():
            raise ValueError("Blank result")
        return self


class PlanEdit(StrictModel):
    expected_row_version: VersionNumber
    content: Annotated[str, Field(min_length=1, max_length=524288)]


class GoalService:
    def __init__(self, storage: ProactiveStorage, journal: JournalService) -> None:
        self.storage, self.journal = storage, journal

    def _detail(self, db: JournalDBService, goal_id: int) -> dict:
        goal_id = self.storage._id(goal_id)
        anchor_todo_id = db.scalar("SELECT min(id) FROM goal_progress WHERE parent_id=?", (goal_id,))
        return self._goal_details(db, [{"id": goal_id, "anchor_todo_id": anchor_todo_id}])[0]

    def detail(self, goal_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            return self._detail(db, goal_id)

    def evidence_options(self, goal_id: int) -> dict:
        goal_id = self.storage._id(goal_id)
        # Apply the recent-entry limit before filtering by goal, as the picker previously did.
        with self.storage.transaction(write=False) as db:
            rows = db.all(
                """SELECT e.id,e.create_time,min(substr(e.content,1,60)) AS content,
                          min(r.application_id) AS goal_id
                   FROM entries e
                   LEFT JOIN application_entry_relations r ON r.entry_id=e.id AND r.application_type='goal'
                   GROUP BY e.id,e.create_time
                   ORDER BY e.create_time DESC,e.id DESC LIMIT 200"""
            )
        return {"items": [
            {"id": row["id"], "create_time": row["create_time"], "content": row["content"]}
            for row in rows if row["goal_id"] in (None, goal_id)
        ]}

    def _goal_details(self, db: JournalDBService, page: list[dict], *, allow_missing: bool = False,
                      todo_sql: str = "", todo_args: tuple[str, ...] = ()) -> list[dict]:
        if not page:
            return []

        goal_ids = [row["id"] for row in page]
        anchor_ids = [row["anchor_todo_id"] for row in page if row["anchor_todo_id"] is not None]
        goal_slots = ",".join("?" for _ in goal_ids)
        anchor_slots = ",".join("?" for _ in anchor_ids) or "NULL"
        # Attach goal-level rows to just one todo (or the null todo for an empty goal).
        anchor = f"(p.id IS NULL OR p.id IN ({anchor_slots}))"
        cloud = isinstance(db, CloudJournalDBService)
        goal_fields = ["id", *Goal.model_fields]
        todo_fields = ["id", *Progress.model_fields]
        if cloud:
            goal_fields = [field for field in goal_fields if field not in LOCAL_COLUMNS["goals"]]
            todo_fields = [field for field in todo_fields if field not in LOCAL_COLUMNS["goal_progress"]]
            goal_fields.extend(CLOUD_COLLABORATION_COLUMNS["goals"])
            todo_fields.extend(CLOUD_COLLABORATION_COLUMNS["goal_progress"])
        relation_columns = {
            "id": "r.id", "application_type": "r.application_type", "application_id": "r.application_id",
            "entry_id": "e.id", "relation_type": "r.relation_type", "created_at": "r.created_at",
            "updated_at": "r.updated_at", "content": "e.content", "record_type": "e.record_type",
            "create_time": "e.create_time", "occurred_time": "e.occurred_time",
        }
        columns = [f"g.{field} AS goal_{field}" for field in goal_fields]
        columns += [f"p.{field} AS todo_{field}" for field in todo_fields]
        columns += [f"{column} AS relation_{field}" for field, column in relation_columns.items()]
        columns += ["t.id AS tag_id", "t.name AS tag_name"]
        sql = f"""SELECT {", ".join(columns)}
                  FROM goals g
                  LEFT JOIN goal_progress p ON p.parent_id=g.id
                  LEFT JOIN application_tag_relations tr ON {anchor}
                      AND tr.application_type='goal' AND tr.application_id=g.id
                  LEFT JOIN tags t ON t.id=tr.tag_id
                  LEFT JOIN application_entry_relations r ON
                      (r.application_type='todo' AND r.application_id=p.id) OR
                      ({anchor} AND r.application_type='goal' AND r.application_id=g.id)
                  LEFT JOIN entries e ON e.id=r.entry_id
                  WHERE g.id IN ({goal_slots}){todo_sql}
                  ORDER BY g.id,p.position,p.id,t.id,tr.id,e.create_time DESC,e.id DESC,r.id"""
        params = (*anchor_ids, *anchor_ids, *goal_ids, *todo_args)
        try:
            rows = db.all(sql, params)
        except ProactiveError as error:
            if error.code != "journal_result_too_large":
                raise
            rows = read_all_pages(db, sql, params)

        items, todos = {}, {}
        seen_tags, seen_relations = set(), set()
        for row in rows:
            goal_id, todo_id, tag_id = row["goal_id"], row["todo_id"], row["tag_id"]
            if goal_id not in items:
                goal = {field: row[f"goal_{field}"] for field in goal_fields}
                items[goal_id] = {"goal": self.storage._decode(goal, "goals"), "todos": [], "tags": [], "relations": []}
            item = items[goal_id]
            if todo_id is not None and todo_id not in todos:
                todo = {field: row[f"todo_{field}"] for field in todo_fields}
                todos[todo_id] = {**self.storage._decode(todo, "goal_progress"), "relations": []}
                item["todos"].append(todos[todo_id])
            if tag_id is not None and (goal_id, tag_id) not in seen_tags:
                seen_tags.add((goal_id, tag_id))
                item["tags"].append({"id": tag_id, "name": row["tag_name"]})
            relation_id = row["relation_id"]
            if row["relation_entry_id"] is not None and relation_id not in seen_relations:
                relation = {field: row[f"relation_{field}"] for field in relation_columns}
                seen_relations.add(relation_id)
                owner = item if relation["application_type"] == "goal" else todos[todo_id]
                owner["relations"].append(relation)
        if not allow_missing and len(items) != len(goal_ids):
            raise ProactiveError("object_not_found", "The requested business object does not exist.", 404)
        return [items[goal_id] for goal_id in goal_ids if goal_id in items]

    def daily_plan(self, day: date) -> dict:
        with self.storage.transaction(write=False) as db:
            todos = read_all_pages(db,
                """SELECT p.id, p.title, p.content, p.status, p.scheduled_date,
                          p.row_version, g.id AS goal_id, g.title AS goal_title,
                          g.row_version AS goal_row_version
                   FROM goal_progress p JOIN goals g ON p.parent_id=g.id
                   WHERE p.progress_type='todo' AND p.status='todo' AND p.scheduled_date=?
                     AND g.lifecycle IN ('pending', 'active')
                   ORDER BY g.id, p.position, p.id""",
                (day.isoformat(),),
            )
        return {"items": [
            {
                "todo_id": str(todo["id"]),
                "title": todo["title"],
                "reason": f"这项待办已排期在今天，用于推进「{todo['goal_title']}」。",
                "goal_id": todo["goal_id"],
                "goal_title": todo["goal_title"],
                "content": todo["content"],
                "status": todo["status"],
                "scheduled_date": todo["scheduled_date"],
                "row_version": todo["row_version"],
                "goal_row_version": todo["goal_row_version"],
            }
            for todo in todos
        ]}

    @staticmethod
    def _todo_filter(db: JournalDBService, collaboration: str | None, updated_from: date | None,
                     updated_to: date | None) -> tuple[str, tuple[str, ...]]:
        if updated_from and updated_to and updated_from > updated_to:
            raise ProactiveError("invalid_query", "开始日期不能晚于结束日期。")
        if collaboration not in (None, "sent", "received"):
            raise ProactiveError("invalid_query", "Invalid collaboration filter.")
        if collaboration and not isinstance(db, CloudJournalDBService):
            return " AND 1=0", ()
        sql = ""
        args = []
        if collaboration == "sent":
            sql += " AND p.collaboration_status=1"
        elif collaboration == "received":
            sql += " AND p.source_type='shared'"
        if updated_from:
            sql += " AND p.updated_at>=?"
            args.append(f"{updated_from.isoformat()} 00:00:00")
        if updated_to:
            sql += " AND p.updated_at<=?"
            args.append(f"{updated_to.isoformat()} 23:59:59")
        return sql, tuple(args)

    def listing(
        self, *, lifecycle: str | None = None, category: str | None = None,
        tag_id: int | None = None, search: str | None = None, limit: int = 50, offset: int = 0,
        sort: str = "updated", cards: bool = False,
        collaboration: str | None = None, updated_from: date | None = None, updated_to: date | None = None,
    ) -> dict:
        if lifecycle is not None and lifecycle not in VOCABULARY["lifecycle"]:
            raise ProactiveError("invalid_query", "Invalid lifecycle.")
        if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
            raise ProactiveError("invalid_query", "Invalid pagination.")
        if tag_id is not None and (type(tag_id) is not int or tag_id <= 0):
            raise ProactiveError("invalid_query", "Invalid tag ID.")
        if sort not in ("updated", "created"):
            raise ProactiveError("invalid_query", "Invalid goal sort order.")
        order_column = "created_at" if sort == "created" else "updated_at"
        joins, clauses, args = [], [], []
        for field, value in (("lifecycle", lifecycle), ("category", category)):
            if value is not None:
                clauses.append(f"g.{field}=?")
                args.append(value)
        term = search.strip() if search else ""
        if term:
            joins.append("LEFT JOIN goal_progress p ON p.parent_id=g.id AND p.progress_type='todo'")
            clauses.append("""(
                instr(lower(g.title), lower(?)) > 0 OR instr(lower(p.title), lower(?)) > 0
            )""")
            args.extend((term, term))
        if tag_id is not None:
            joins.append("JOIN application_tag_relations r ON r.application_id=g.id AND r.application_type='goal'")
            joins.append("JOIN tags t ON t.id=r.tag_id")
            clauses.append("t.id=?")
            args.append(tag_id)
        with self.storage.transaction(write=False) as db:
            todo_sql, todo_args = self._todo_filter(db, collaboration, updated_from, updated_to)
            if todo_sql:
                if not term:
                    joins.append("JOIN goal_progress p ON p.parent_id=g.id AND p.progress_type='todo'")
                clauses.append("p.id IS NOT NULL" + todo_sql)
                args.extend(todo_args)
            source = "FROM goals g " + " ".join(joins)
            where = " WHERE " + " AND ".join(clauses) if clauses else ""
            if cards:
                return self._card_listing(db, source, where, args, order_column, term, limit, offset,
                                          todo_sql, todo_args)
            total = db.scalar(f"SELECT count(DISTINCT g.id) {source}{where}", args)
            page_source = source if term or todo_sql else source + " LEFT JOIN goal_progress p ON p.parent_id=g.id"
            rows = db.all(
                f"SELECT g.id,g.{order_column},min(p.id) AS anchor_todo_id {page_source}{where} "
                f"GROUP BY g.id,g.lifecycle,g.{order_column} "
                f"ORDER BY (g.lifecycle='completed'),g.{order_column} DESC,g.id DESC LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )
            categories = [r["category"] for r in read_all_pages(db,
                "SELECT DISTINCT category FROM goals WHERE category IS NOT NULL ORDER BY category")]
            tags = read_all_pages(db,
                """SELECT DISTINCT t.id,t.name FROM tags t
                   JOIN application_tag_relations r ON r.tag_id=t.id AND r.application_type='goal'
                   JOIN goals g ON g.id=r.application_id
                   ORDER BY t.name,t.id""")
            # A cloud goal can be deleted between reading the page IDs and its details.
            items = self._goal_details(db, rows, allow_missing=isinstance(db, CloudJournalDBService),
                                       todo_sql=todo_sql, todo_args=todo_args)
            return {"items": items, "total": total, "categories": categories, "tags": tags}

    @staticmethod
    def _card_todo_order(search: str) -> str:
        matches = "(instr(lower(p.title), lower(?)) > 0) DESC," if search else ""
        return f"{matches}(p.status='done'),coalesce(p.completed_at,p.created_at) DESC,p.id DESC"

    @staticmethod
    def _card_todo_columns(db: JournalDBService) -> str:
        if isinstance(db, CloudJournalDBService):
            collaboration = ",".join(f"p.{field}" for field in CLOUD_COLLABORATION_COLUMNS["goal_progress"])
            return f"{CARD_TODO_COLUMNS},NULL AS estimated_hours,{collaboration}"
        return f"{CARD_TODO_COLUMNS},p.estimated_hours"

    def _card_listing(
        self, db: JournalDBService, source: str, where: str, args: list,
        order_column: str, search: str, limit: int, offset: int,
        todo_sql: str, todo_args: tuple[str, ...],
    ) -> dict:
        collaboration = ""
        if isinstance(db, CloudJournalDBService):
            collaboration = "".join(f",g.{field}" for field in CLOUD_COLLABORATION_COLUMNS["goals"])
        goals = read_all_pages(
            db,
            f"""SELECT DISTINCT g.id,g.title,g.category,g.content,g.lifecycle,g.row_version,g.{order_column}{collaboration}
                {source}{where} ORDER BY (g.lifecycle='completed'),g.{order_column} DESC,g.id DESC""",
            args, limit=limit, offset=offset,
        )
        total = offset + len(goals)
        if len(goals) == limit or (offset and not goals):
            total = db.scalar(f"SELECT count(DISTINCT g.id) {source}{where}", args)
        items = {goal["id"]: {"goal": goal, "tags": [], "todos": [], "todo_total": 0, "todo_done": 0,
                              "next_offset": None}
                 for goal in goals}
        goal_ids = tuple(items)
        slots = ",".join("?" for _ in goal_ids)
        # Collapse assignments outside the current page to one row per filter tag.
        card_goal = f"r.application_id * (r.application_id IN ({slots}))" if goal_ids else "0"
        tags = {}
        for row in read_all_pages(db, f"""
            SELECT t.id,t.name,{card_goal} AS card_goal_id
            FROM tags t JOIN application_tag_relations r ON r.tag_id=t.id AND r.application_type='goal'
            JOIN goals g ON g.id=r.application_id
            GROUP BY t.id,t.name,card_goal_id ORDER BY t.name,t.id,card_goal_id
        """, goal_ids):
            tag = {"id": row["id"], "name": row["name"]}
            tags[tag["id"]] = tag
            if row["card_goal_id"] in items:
                items[row["card_goal_id"]]["tags"].append(tag)
        if goal_ids:
            # The cloud SQL interface allows ordered SELECTs, so rank narrow rows
            # before fetching the displayed bodies. No source records are read.
            ids = {goal_id: [] for goal_id in goal_ids}
            for row in read_all_pages(db, f"""
                SELECT p.id,p.parent_id,p.status FROM goal_progress p
                WHERE p.progress_type='todo' AND p.parent_id IN ({slots}){todo_sql}
                ORDER BY p.parent_id,{self._card_todo_order(search)}
            """, (*goal_ids, *todo_args, *([search] if search else []))):
                item = items[row["parent_id"]]
                item["todo_total"] += 1
                item["todo_done"] += row["status"] == "done"
                selected = ids[row["parent_id"]]
                if len(selected) < CARD_TODO_PAGE_SIZE:
                    selected.append(row["id"])
            todos = {(row["parent_id"], row["id"]): row for row in read_id_batches(
                db, f"SELECT {self._card_todo_columns(db)} FROM goal_progress p WHERE p.id IN ({{ids}}) ORDER BY p.id",
                (todo_id for selected in ids.values() for todo_id in selected),
            )}
            for goal_id, selected in ids.items():
                item = items[goal_id]
                for todo_id in selected:
                    todo = todos.get((goal_id, todo_id))
                    if todo is None:
                        raise ProactiveError("version_conflict", CARD_VERSION_CONFLICT, 409)
                    item["todos"].append(todo)
                if len(selected) < item["todo_total"]:
                    item["next_offset"] = len(selected)
                item["tags"].sort(key=lambda tag: tag["id"])
        return {"items": list(items.values()), "total": total, "tags": list(tags.values())}

    def card_todos(
        self, goal_id: int, *, version: int, limit: int, offset: int, search: str | None = None,
        collaboration: str | None = None, updated_from: date | None = None, updated_to: date | None = None,
    ) -> dict:
        term = search.strip() if search else ""
        with self.storage.transaction(write=False) as db:
            todo_sql, todo_args = self._todo_filter(db, collaboration, updated_from, updated_to)
            rows = read_all_pages(db, f"""
                SELECT {self._card_todo_columns(db)},g.row_version AS goal_version FROM goals g
                LEFT JOIN goal_progress p ON p.parent_id=g.id AND p.progress_type='todo'
                WHERE g.id=?{todo_sql} ORDER BY {self._card_todo_order(term)}
            """, (goal_id, *todo_args, *([term] if term else [])), limit=limit, offset=offset)
            versions = {row["goal_version"] for row in rows}
            if not versions:
                versions.add(self.storage._get(db, "goals", goal_id)["row_version"])
            if versions != {version}:
                raise ProactiveError("version_conflict", CARD_VERSION_CONFLICT, 409)
            items = [{k: v for k, v in row.items() if k != "goal_version"} for row in rows if row["id"] is not None]
            # A full page may have a successor. The card already carries the total.
            return {"items": items, "next_offset": offset + len(items) if len(items) == limit else None}

    def _parent_versions(self, db: JournalDBService, progress: dict) -> dict:
        goal_id = progress["parent_id"]
        goal = self.storage._get(db, "goals", goal_id)
        return {("goals", goal_id): goal["row_version"]}

    def create(self, body: GoalCreate) -> dict:
        def command(tx):
            row = tx.create("goals", body.model_dump(exclude={"requestId"}))
            return self._detail(tx.journal_db, row["id"])
        return self.storage.submit(body.requestId, "goal-create", body.model_dump(), command)

    def edit(self, goal_id: int, body: GoalEdit) -> dict:
        with self.storage.transaction() as db:
            self.storage._update(
                db, "goals", goal_id,
                body.model_dump(exclude_unset=True, exclude={"expected_row_version"}),
                body.expected_row_version,
                allow_goal_completion=body.lifecycle == "completed",
                allow_goal_reopen=body.lifecycle in {"active", "pending"},
            )
            return self._detail(db, goal_id)

    def progress(self, progress_id: int) -> dict:
        with self.storage.transaction(write=False) as db:
            progress = self.storage._get(db, "goal_progress", progress_id)
            detail = self._detail(db, progress["parent_id"])
            if isinstance(db, CloudJournalDBService):
                todo = next((todo for todo in detail["todos"] if todo["id"] == progress_id), None)
                if todo is not None:
                    progress.update({field: todo[field] for field in CLOUD_COLLABORATION_COLUMNS["goal_progress"]})
            return {**detail, "progress": progress}

    def search_collaborators(self, keyword: str, limit: int) -> dict:
        if not config_loader.TODO_COLLABORATION_SUPPORTED:
            raise ProactiveError("collaboration_unavailable", "当前版本不支持待办协作。", 403)
        with self.storage.transaction(write=False) as db:
            if not isinstance(db, CloudJournalDBService):
                raise ProactiveError("collaboration_requires_cloud", "请先启用云端记事本。", 409)
            return db.search_collaborators(keyword.strip(), limit)

    def share_todo(self, progress_id: int, body: TodoCollaboration) -> dict:
        if not config_loader.TODO_COLLABORATION_SUPPORTED:
            raise ProactiveError("collaboration_unavailable", "当前版本不支持待办协作。", 403)
        progress_id = self.storage._id(progress_id)
        with self.storage.transaction() as db:
            if not isinstance(db, CloudJournalDBService):
                raise ProactiveError("collaboration_requires_cloud", "请启用云端记事本后发起待办协作。", 409)
            return db.share_todo(progress_id, body.target_user_id.lower())

    def revoke_todo_share(self, progress_id: int, body: TodoCollaborationRecall) -> dict:
        if not config_loader.TODO_COLLABORATION_SUPPORTED:
            raise ProactiveError("collaboration_unavailable", "当前版本不支持待办协作。", 403)
        progress_id = self.storage._id(progress_id)
        with self.storage.transaction() as db:
            if not isinstance(db, CloudJournalDBService):
                raise ProactiveError("collaboration_requires_cloud", "请启用云端记事本后撤回共享待办。", 409)
            return db.revoke_todo_share(progress_id, body.expected_row_version)

    def create_progress(self, goal_id: int, body: ProgressCreate) -> dict:
        def command(tx):
            if body.progress_type != "todo":
                raise ProactiveError("invalid_content", "Invalid progress type.")
            if body.parent_id != goal_id:
                raise ProactiveError("invalid_parent", "Parent does not belong to this goal.")
            versions = body.versions()
            if body.source_entry_id is not None and self.storage._entry_goal(
                tx.journal_db, body.source_entry_id,
            ) != goal_id:
                raise ProactiveError("goal_relation_conflict", "记录的关联目标已变化。", 409)
            fields = body.model_dump(
                exclude={"requestId", "expected_versions", "source_entry_id"},
            )
            if body.position is None:
                fields["position"] = tx.journal_db.scalar(
                    "SELECT COALESCE(MAX(position), -1) + 1 FROM goal_progress WHERE parent_id=?", (goal_id,),
                )
            row = tx.create("goal_progress", fields, expected_versions=versions)
            if body.source_entry_id is not None:
                current_goal = tx.get("goals", goal_id)
                tx.relate({
                    "application_type": "todo", "application_id": row["id"],
                    "entry_id": body.source_entry_id,
                }, expected_versions={
                    ("goals", goal_id): current_goal["row_version"],
                    ("goal_progress", row["id"]): row["row_version"],
                })
                row = tx.get("goal_progress", row["id"])
            return {**self._detail(tx.journal_db, goal_id), "progress": row}
        exclude = {"source_entry_id"} if body.source_entry_id is None else set()
        return self.storage.submit(body.requestId, f"goal-{goal_id}-progress-create",
                                   body.model_dump(exclude=exclude), command)

    def edit_progress(self, progress_id: int, body: ProgressEdit) -> dict:
        with self.storage.transaction() as db:
            old_goal = self.storage._progress_goal(db, progress_id)
            row = self.storage._update(
                db, "goal_progress", progress_id,
                body.model_dump(exclude_unset=True, exclude={"expected_row_version", "expected_versions"}),
                body.expected_row_version, body.versions(),
            )
            goal_id = self.storage._progress_goal(db, progress_id)
            return {**self._detail(db, goal_id), "progress": row,
                    "previousGoal": self._detail(db, old_goal) if old_goal != goal_id else None}

    def delete(self, table: str, object_id: int, body: DeleteObject) -> dict:
        self.storage.delete(table, object_id, expected_row_version=body.expected_row_version,
                            expected_versions=body.versions())
        return {"deletedId": object_id}

    def link(self, entry_id: int, body: GoalLink) -> dict:
        with self.storage.transaction() as db:
            current = self.storage._entry_goal(db, entry_id)
            if current != body.expected_goal_id:
                raise ProactiveError("goal_relation_conflict", "关联已变化，请重新读取后提交。", 409)
            versions = body.versions()
            for goal_id in {current, body.goal_id} - {None}:
                self.storage._version(db, "goals", goal_id, versions.get(("goals", goal_id)))
            if current != body.goal_id:
                relations = db.all(
                    "SELECT * FROM application_entry_relations WHERE entry_id=? AND application_type IN ('goal','todo')",
                    (entry_id,),
                )
                for relation in relations:
                    table = "goals" if relation["application_type"] == "goal" else "goal_progress"
                    self.storage._touch(db, table, relation["application_id"])
                db.write(
                    "DELETE FROM application_entry_relations WHERE entry_id=? AND application_type='todo'",
                    (entry_id,),
                )
                db.write("DELETE FROM application_entry_relations WHERE entry_id=? AND application_type='goal'", (entry_id,))
                if current:
                    # Plans derived from the old source are invalidated, never moved.
                    clear_goal_plan_references(db, current)
                if body.goal_id:
                    self.storage._relate(db, {
                        "application_type": "goal", "application_id": body.goal_id, "entry_id": entry_id,
                    }, versions)
        return self.journal.detail(entry_id)

    def evidence(self, kind: str, object_id: int, body: Evidence) -> dict:
        table = "goals" if kind == "goal" else "goal_progress"
        def command(tx):
            db = tx.journal_db
            row = self.storage._version(db, table, object_id, body.expected_row_version)
            versions = body.versions()
            self.storage._check_versions(db, versions)
            if table == "goal_progress":
                self.storage._require_parent_versions(db, row, versions)
            goal_id = object_id if kind == "goal" else self.storage._progress_goal(db, object_id)
            if body.complete and (table != "goal_progress" or row["progress_type"] != "todo"):
                raise ProactiveError("derived_status", "只有待办可手动完成。")
            entry = tx.get("entries", body.entry_id) if body.entry_id else self.journal.result_entry(
                tx, body.content, body.occurred_time)
            self.storage._check_entry_goal(db, entry["id"], goal_id)
            if body.complete:
                tx.update(table, object_id, {"status": "done"}, expected_row_version=body.expected_row_version,
                          expected_versions=versions)
            actual_kind = "goal" if table == "goals" else row["progress_type"]
            current = tx.get(table, object_id)
            fresh = self._parent_versions(db, current) if table == "goal_progress" else {}
            tx.relate({"application_type": actual_kind, "application_id": object_id,
                       "entry_id": entry["id"], "relation_type": "evidence"},
                      expected_versions={**fresh, (table, object_id): current["row_version"]})
            return {**self._detail(db, goal_id), "entry": entry}
        return self.storage.submit(body.requestId, f"{kind}-{object_id}-evidence", body.model_dump(), command)

    def plan(self, goal_id: int, kind: str) -> dict:
        with self.storage.read_files():
            try:
                content = self.storage.read_file("goals", goal_id, kind)
                return {"content": content, "status": "ready" if content is not None else "missing",
                        "goal": self.storage.get("goals", goal_id)}
            except (OSError, ProactiveError) as exc:
                if isinstance(exc, ProactiveError) and exc.code in {"invalid_file_kind", "object_not_found"}:
                    raise
                return {"content": None, "status": "corrupt", "message": "方案文件缺失或损坏。",
                        "goal": self.storage.get("goals", goal_id)}

    def save_plan(self, goal_id: int, kind: str, body: PlanEdit) -> dict:
        self.storage.publish_file("goals", goal_id, kind, body.content,
                                  expected_row_version=body.expected_row_version)
        return self.plan(goal_id, kind)