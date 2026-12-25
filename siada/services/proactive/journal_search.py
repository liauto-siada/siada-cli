"""Batch Journal retrieval with full content and server-owned pagination."""

from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.models import ProactiveError, VOCABULARY, check_time
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.topics import TopicService


class JournalSearchService:
    def __init__(
        self, storage: ProactiveStorage, topics: TopicService, goals: GoalService,
    ) -> None:
        self.storage, self.topics, self.goals = storage, topics, goals

    def mention_candidates(self, kind: str, query: str, *, offset: int = 0) -> dict:
        """Return candidate previews without loading full records or relations."""
        table, title, date = {
            "entry": ("entries", "content", "create_time"),
            "goal": ("goals", "title", "updated_at"),
            "topic": ("topics", "name", "updated_at"),
            "todo": ("goal_progress", "title", "updated_at"),
        }[kind]
        column = f"substr({title},1,256)" if kind == "entry" else title
        where = f" WHERE instr(lower({title}),lower(?))>0" if query else ""
        terms = [query] if query else []
        if kind == "todo" and query:
            where += " OR instr(lower(content),lower(?))>0"
            terms.append(query)
        sql = f"SELECT id,{column} AS title,{date} AS date FROM {table}{where} ORDER BY {date} DESC,id DESC"
        if kind == "goal" and query:
            sql = """SELECT DISTINCT g.id,g.title,g.updated_at AS date
                     FROM goals g LEFT JOIN goal_progress p ON p.parent_id=g.id
                     WHERE instr(lower(g.title),lower(?))>0 OR instr(lower(g.content),lower(?))>0
                        OR instr(lower(p.title),lower(?))>0 OR instr(lower(p.content),lower(?))>0
                     ORDER BY date DESC,g.id DESC"""
            terms = [query] * 4
        with self.storage.transaction(write=False) as db:
            rows = db.all(sql + " LIMIT ? OFFSET ?", [*terms, 7, offset])
        # Notebook Markdown is stored separately. Preserve body search when
        # there are no title matches, using the existing Journal search.
        if kind == "topic" and query and not rows:
            if offset:
                with self.storage.transaction(write=False) as db:
                    if db.one(f"SELECT id FROM {table}{where} LIMIT 1", terms):
                        return {"items": [], "has_more": False}
            page = self.listing(object_type=kind, queries=[query], limit=6, offset=offset)
            return {
                "items": [{"id": row["id"], "title": row["name"], "date": row["updated_at"]}
                          for row in page["items"]],
                "has_more": page["has_more"],
            }
        return {"items": rows[:6], "has_more": len(rows) > 6}

    def mention_record(self, kind: str, identity: int) -> dict:
        if kind == "todo":
            todo = self.storage.get("goal_progress", identity)
            return {"id": str(identity), "type": kind, "goal_id": str(todo["parent_id"]),
                    **{field: todo[field] for field in ("title", "content", "status", "scheduled_date")}}
        table = {"entry": "entries", "goal": "goals", "topic": "topics"}[kind]
        with self.storage.read_files():
            obj = self._full_content(kind, self.storage.get(table, identity))
        record = {"id": str(identity), "type": kind, "content": obj["content"]}
        if kind == "entry":
            return {**record, "meaning": obj["important_meaning"], "tags": obj["tags"],
                    "occurred_time": obj["occurred_time"]}
        if kind == "topic":
            return {**record, "title": obj["name"], "status": obj["content_status"], "sourceIds": obj["sourceIds"]}
        todos = [{field: todo[field] for field in ("title", "content", "status", "scheduled_date")}
                 for todo in obj["todos"]]
        return {**record, "title": obj["title"], "lifecycle": obj["lifecycle"], "todos": todos,
                "plans": obj["plans"]}

    def listing(
        self, *, object_type: str = "entry", queries: list[str] | None = None,
        limit: int = 10, offset: int = 0, start: str | None = None,
        end: str | None = None, tag: str | None = None, important: bool | None = None,
        time_field: str | None = None, lifecycle: str | None = None,
        category: str | None = None,
    ) -> dict:
        tables = {"entry": "entries", "topic": "topics", "goal": "goals"}
        if object_type not in tables:
            raise ProactiveError("invalid_query", "Unknown Journal object type.")
        if type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
            raise ProactiveError("invalid_query", "Invalid pagination.")
        if queries is not None and (
            not isinstance(queries, list)
            or any(not isinstance(term, str) or not term.strip() for term in queries)
        ):
            raise ProactiveError("invalid_query", "Queries must be nonempty strings.")
        terms = list(dict.fromkeys(queries or []))
        if object_type != "entry" and any(value is not None for value in (tag, important, time_field)):
            raise ProactiveError("invalid_query", "Entry filters apply only to entries.")
        if object_type != "goal" and any(value is not None for value in (lifecycle, category)):
            raise ProactiveError("invalid_query", "Goal filters apply only to goals.")
        if time_field is not None and time_field not in {"create_time", "occurred_time"}:
            raise ProactiveError("invalid_query", "Invalid entry time field.")
        if lifecycle is not None and lifecycle not in VOCABULARY["lifecycle"]:
            raise ProactiveError("invalid_query", "Invalid goal lifecycle.")
        try:
            for value in (start, end):
                if value is not None:
                    check_time(value, date_only=True)
            if start and end and start > end:
                raise ValueError("Reversed date range")
        except ValueError as exc:
            raise ProactiveError("invalid_query", "Invalid date range.") from exc

        table = tables[object_type]
        date_field = (time_field or "create_time") if object_type == "entry" else "updated_at"
        sort_field = "create_time" if object_type == "entry" else "updated_at"
        clauses, parameters = [], []
        for value, operator in ((start, ">="), (end, "<=")):
            if value is not None:
                clauses.append(f"substr({date_field},1,10){operator}?")
                parameters.append(value)
        if tag is not None:
            clauses.append("EXISTS (SELECT 1 FROM json_each(entries.tags) WHERE value=?)")
            parameters.append(tag)
        for field, value in (("important", important), ("lifecycle", lifecycle), ("category", category)):
            if value is not None:
                clauses.append(f"{field}=?")
                parameters.append(value)
        if object_type == "entry" and terms:
            # instr preserves case-sensitive literal matching, including SQL wildcard characters.
            clauses.append("(" + " OR ".join("instr(content,?)>0" for _ in terms) + ")")
            parameters.extend(terms)
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        scan_content = object_type != "entry" and bool(terms)

        # Keep file bodies, relations and metadata consistent with the selected rows.
        # Service helpers open their own transactions, so hydrate after closing this one.
        with self.storage.read_files():
            with self.storage.transaction(write=False) as db:
                total = db.scalar(f"SELECT count(*) FROM {table}{where}", parameters)
                sql = f"SELECT * FROM {table}{where} ORDER BY {sort_field} DESC,id DESC"
                page_parameters = parameters
                if not scan_content:
                    sql += " LIMIT ? OFFSET ?"
                    page_parameters = [*parameters, limit, offset]
                objects = [self.storage._decode(row, table) for row in db.all(sql, page_parameters)]
            items = []
            if scan_content:
                total = 0
            for obj in objects:
                item = self._full_content(object_type, obj)
                if scan_content:
                    texts = self._search_texts(object_type, item)
                    if not any(term in text for text in texts for term in terms):
                        continue
                    total += 1
                    if not offset < total <= offset + limit:
                        continue
                items.append(item)
        return {"items": items, "total": total, "limit": limit, "offset": offset,
                "has_more": offset + limit < total}

    def _full_content(self, object_type: str, obj: dict) -> dict:
        if object_type == "entry":
            return {key: value for key, value in obj.items() if key != "recording_session_path"}
        if object_type == "topic":
            body = self.topics.content(obj["id"])
            return {**{key: value for key, value in obj.items() if key != "content_path"},
                    "content": body["content"], "content_status": body["status"],
                    "contentHash": body["contentHash"], "sourceIds": body["sourceIds"]}
        detail = self.goals.detail(obj["id"])
        plans = {}
        for kind in ("overview", "detailed"):
            plan = self.goals.plan(obj["id"], kind)
            plans[kind] = {key: plan[key] for key in ("content", "status")}
        return {**{key: value for key, value in obj.items() if not key.endswith("_path")},
                "todos": detail["todos"], "relations": detail["relations"], "plans": plans,
                "plan_status": {kind: plan["status"] for kind, plan in plans.items()}}

    @staticmethod
    def _search_texts(object_type: str, item: dict) -> list[str]:
        if object_type == "topic":
            return [item["name"], item["content"] or ""]
        return [item["title"], item["content"],
                *(todo["title"] + "\n" + todo["content"] for todo in item["todos"]),
                *(plan["content"] or "" for plan in item["plans"].values())]