"""Transaction-bound database operations for the journal."""

from __future__ import annotations

import base64
import re
import sqlite3
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, NotRequired, Protocol, TypedDict, cast

from siada.services.proactive.db.database import initialize
from siada.services.proactive.models import ProactiveError, is_long_topic_note


@dataclass(frozen=True)
class JournalSQL:
    sqlite: str
    mysql: str


SQL = str | JournalSQL
Params = Sequence[object] | Mapping[str, object]
Row = dict[str, object]
Returning = Literal["id", "row"]
WriteObserver = Callable[[sqlite3.Connection], Callable[[], Callable[[], None] | None]]


class WriteResult(TypedDict):
    affectedRows: int
    id: NotRequired[int | None]
    row: NotRequired[Row | None]


class JournalDBService(Protocol):
    def scalar(self, sql: SQL, params: Params = ()) -> object: ...
    def one(self, sql: SQL, params: Params = ()) -> Row | None: ...
    def all(self, sql: SQL, params: Params = (), *, max_rows: int | None = None) -> list[Row]: ...
    def write(self, sql: SQL, params: Params = (), *, returning: Returning | None = None) -> WriteResult: ...
    def table_info(self, table: str) -> list[Row]: ...
    def query_agent(self, sql: str, params: Params, *, tables: set[str]) -> dict: ...


def read_all_pages(
    db: JournalDBService, sql: SQL, params: Sequence[object] = (), *,
    limit: int | None = None, offset: int = 0,
) -> list[Row]:
    """Read an ordered SELECT without an existing LIMIT or OFFSET."""
    cloud = isinstance(db, CloudJournalDBService)
    if not cloud and limit is None:
        return db.all(sql, params)

    suffix = " LIMIT ? OFFSET ?"
    statement = JournalSQL(sql.sqlite + suffix, sql.mysql + suffix) if isinstance(sql, JournalSQL) else sql + suffix
    if not cloud:
        return db.all(statement, (*params, limit, offset))

    rows: list[Row] = []
    page_size = 200
    while limit is None or len(rows) < limit:
        size = page_size if limit is None else min(page_size, limit - len(rows))
        try:
            page = db.all(statement, (*params, size, offset + len(rows)))
        except ProactiveError as error:
            if error.code != "journal_result_too_large" or size == 1:
                raise
            page_size = size // 2
            continue
        rows.extend(page)
        if len(page) < size:
            break
    return rows


def read_id_batches(db: JournalDBService, sql: str, ids: Iterable[int]) -> list[Row]:
    """Run an ordered query with an {ids} placeholder and at most one row per ID."""
    unique_ids = list(dict.fromkeys(ids))
    rows: list[Row] = []
    for start in range(0, len(unique_ids), 200):
        batch = unique_ids[start:start + 200]
        statement = sql.format(ids=",".join("?" for _ in batch))
        rows.extend(read_all_pages(db, statement, batch, limit=len(batch)))
    return rows


class CloudJournalDBService(JournalDBService):
    """Journal REST client with one request per SQL operation."""

    def __init__(self, request: Callable[[str, str, dict | None], dict] | None = None) -> None:
        self._request = request
        self._connections: ExitStack | None = None
        self.read_only = False
        self.changed = False

    @contextmanager
    def reuse_connections(self):
        """Keep connections alive for the SQL statements in one storage operation."""
        with ExitStack() as connections:
            self._connections = connections
            try:
                yield
            finally:
                self._connections = None

    def scalar(self, sql: SQL, params: Params = ()) -> object:
        return self._execute("scalar", sql, params)["value"]

    def one(self, sql: SQL, params: Params = ()) -> Row | None:
        return self._execute("one", sql, params)["row"]

    def all(self, sql: SQL, params: Params = (), *, max_rows: int | None = None) -> list[Row]:
        options = {} if max_rows is None else {"maxRows": max_rows}
        return self._execute("all", sql, params, **options)["rows"]

    def write(self, sql: SQL, params: Params = (), *, returning: Returning | None = None) -> WriteResult:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        options = {} if returning is None else {"returning": returning}
        result = self._execute("write", sql, params, **options)
        affected_rows = result.get("affectedRows")
        if type(affected_rows) is not int or affected_rows < 0:
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed |= affected_rows > 0
        return cast(WriteResult, result)

    def table_info(self, table: str) -> list[Row]:
        from urllib.parse import urlencode

        return self._send("GET", f"/schema?{urlencode({'table': table})}")["columns"]

    def recording(self, entry_id: int, *, include_attachment: bool = False) -> dict:
        query = "?includeAttachment=true" if include_attachment else ""
        result = self._send("GET", f"/entries/{entry_id}/recording{query}")
        sources, messages = result.get("sourceIds"), result.get("messages")
        if (not isinstance(sources, list) or any(type(item) is not int or item == 0 for item in sources)
                or not isinstance(messages, list) or any(not isinstance(item, dict) for item in messages)):
            raise ProactiveError("corrupt_recording", "云端整理记录格式无效。", 503)
        for message in messages:
            if "images" in message:
                message["images"] = self.image_urls(entry_id, message["images"])
        return result

    @staticmethod
    def image_urls(entry_id: int, keys: list[str]) -> list[str]:
        return [
            f"/api/entries/{entry_id}/images/{key.rsplit('/', 1)[-1]}"
            for key in keys if isinstance(key, str) and re.fullmatch(r"(?:[\w.-]+/)*journal/[0-9a-f-]{36}", key)
        ]

    def download_image(self, entry_id: int, image_id: str) -> bytes:
        if not re.fullmatch(r"[0-9a-f-]{36}", image_id):
            raise ProactiveError("image_not_found", "找不到记录图片。", 404)
        return base64.b64decode(self._send("GET", f"/entries/{entry_id}/images/{image_id}")["data"], validate=True)

    def note_attachment(self, entry_id: int, *, metadata: bool = False) -> dict | None:
        path = f"/entries/{entry_id}/attachment"
        try:
            result = self._send("GET", path + ("?metadata=true" if metadata else ""))
        except ProactiveError as exc:
            if exc.code == "attachment_not_found":
                return None
            raise
        if not metadata:
            result["data"] = base64.b64decode(result["data"], validate=True)
        return result

    def topic_content(self, topic_id: int) -> str | None:
        result = self._send("GET", f"/topics/{topic_id}/content")
        if "content" not in result or (result["content"] is not None and not isinstance(result["content"], str)):
            raise ProactiveError("corrupt_file", "云端主题正文格式无效。", 409)
        return result["content"]

    def topic_previews(self, topic_ids: list[int]) -> dict:
        return self._send("POST", "/topics/previews", {"topicIds": topic_ids})

    def message_unread_count(self) -> dict:
        return self._send("GET", "/messages/unread-count")

    def list_messages(self, message_filter: str, limit: int, cursor: str | None) -> dict:
        from urllib.parse import urlencode

        params = {"filter": message_filter, "limit": str(limit)}
        if cursor is not None:
            params["cursor"] = cursor
        return self._send("GET", f"/messages?{urlencode(params)}")

    def mark_message_read(self, message_id: int) -> dict:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        return self._send("PUT", f"/messages/{message_id}/read", {})

    def imported_ids(self, source_id: str, kind: str, local_ids: list[int]) -> dict[int, int]:
        from urllib.parse import urlencode

        result = {}
        for start in range(0, len(local_ids), 200):
            batch = local_ids[start:start + 200]
            query = urlencode({"sourceId": source_id, "kind": kind, "localIds": ",".join(map(str, batch))})
            rows = self._send("GET", f"/sqlite-import/ids?{query}")["ids"]
            result.update((int(local), cloud) for local, cloud in rows.items())
        return result

    def save_topic_content(self, topic_id: int, content: str, expected_reference: str | None) -> None:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        result = self._send("PUT", f"/topics/{topic_id}/content", {
            "content": content, "expectedReference": expected_reference,
        })
        if type(result.get("affectedRows")) is not int or result["affectedRows"] != 1:
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed = True

    def search_collaborators(self, keyword: str, limit: int) -> dict:
        from urllib.parse import urlencode

        query = urlencode({"keyword": keyword, "limit": limit})
        return self._send("GET", f"/collaborators/search?{query}")

    def share_todo(self, todo_id: int, target_user_id: str) -> Row:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        result = self._send("POST", f"/progress/{todo_id}/collaboration", {"target_user_id": target_user_id})
        if (result.get("id") != todo_id or result.get("collaborator") != target_user_id
                or result.get("collaboration_status") != 1):
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed = True
        return result

    def revoke_todo_share(self, todo_id: int, expected_row_version: int) -> Row:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        result = self._send("DELETE", f"/progress/{todo_id}/collaboration", {
            "expected_row_version": expected_row_version,
        })
        if (result.get("id") != todo_id or result.get("collaborator") != ""
                or result.get("collaboration_status") != 0):
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed = True
        return result

    def create_entry(self, entry: dict, archive: dict | None) -> Row:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        result = self._send("POST", "/entries", {"entry": entry, "archive": archive})
        row = result.get("row")
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed = True
        return row

    def save_capture(self, method: str, path: str, body: dict) -> int:
        if self.read_only:
            raise ProactiveError("journal_read_only", "当前记事本操作只允许读取。", 403)
        result = self._send(method, path, body)
        if type(result.get("id")) is not int or result["id"] < 1:
            raise ProactiveError("journal_commit_unknown", "云端写入结果未知，请核对记录后再重试。", 503)
        self.changed = True
        return result["id"]

    def query_agent(self, sql: str, params: Params, *, tables: set[str]) -> dict:
        # The server applies its own allowlist and narrows it to these logical tables.
        try:
            return self._execute("queryAgent", sql, params, tables=sorted(tables))
        except ProactiveError as exc:
            if exc.code != "invalid_query":
                raise
            raise ProactiveError(
                exc.code,
                "invalid_query: Cloud Journal rejected the SQL or its parameters. "
                "Rewrite it as one read-only SELECT using the logical table and column names "
                "and supported syntax in the application_database description. "
                "Split UNION/UNION ALL or independent lookups into separate calls. "
                "Replace subqueries or WITH clauses with explicit INNER JOIN or LEFT JOIN when equivalent, "
                "or query in steps. Check that ? placeholders match the parameters array "
                "or that :name placeholders match the parameters object, then retry with revised SQL.",
                exc.status,
            ) from exc

    def _execute(self, mode: str, sql: SQL, params: Params, **options: object) -> dict:
        statement = sql.mysql if isinstance(sql, JournalSQL) else sql
        return self._send("POST", "/execute", {
            "sql": statement,
            "params": dict(params) if isinstance(params, Mapping) else list(params),
            "resultMode": mode,
            **options,
        })

    def _send(self, method: str, path: str, body: dict | None = None) -> dict:
        if self._request is None:
            from siada.internal.services.journal_cloud import JournalDatabaseTransport

            if self._connections is None:
                self._request = JournalDatabaseTransport()
            else:
                import httpx

                client = self._connections.enter_context(httpx.Client())
                self._request = JournalDatabaseTransport(client=client)
                self._connections.callback(setattr, self, "_request", None)
        return self._request(method, path, body)


class SQLiteJournalDBService:
    """Owns a single connection and exposes materialized statement results."""

    def __init__(self, path: Path | str, *, uri: bool = False) -> None:
        self._connection = sqlite3.connect(path, uri=uri, isolation_level=None, timeout=5)
        try:
            self._connection.row_factory = sqlite3.Row
            self._connection.execute("PRAGMA foreign_keys=ON")
            self._connection.execute("PRAGMA synchronous=FULL")
            self._connection.create_function("is_long_topic_note", 1, is_long_topic_note, deterministic=True)
        except BaseException:
            self.close()
            raise

    @staticmethod
    def initialize(path: Path) -> None:
        initialize(path).close()

    @staticmethod
    def backup(source: Path, target: Path) -> None:
        with closing(sqlite3.connect(source)) as db, closing(sqlite3.connect(target)) as copy:
            db.backup(copy)

    def begin(self, *, write: bool, observer: WriteObserver | None) -> None:
        self._prepare_commit = observer(self._connection) if observer is not None else None
        self._connection.execute("PRAGMA query_only=OFF" if write else "PRAGMA query_only=ON")
        self._connection.execute("BEGIN IMMEDIATE" if write else "BEGIN")

    @staticmethod
    def commit_connection(connection: sqlite3.Connection) -> None:
        connection.commit()

    def commit(
        self, commit_connection: Callable[[sqlite3.Connection], None] | None = None,
    ) -> tuple[bool, Callable[[], None] | None]:
        after_commit = self._prepare_commit() if self._prepare_commit is not None else None
        (commit_connection or self.commit_connection)(self._connection)
        return bool(self._connection.total_changes), after_commit

    def rollback(self) -> None:
        self._connection.rollback()

    def close(self) -> None:
        self._connection.close()

    def _execute(self, sql: SQL, params: Params) -> sqlite3.Cursor:
        statement = sql.sqlite if isinstance(sql, JournalSQL) else sql
        bindings = dict(params) if isinstance(params, Mapping) else params
        return self._connection.execute(statement, bindings)

    def scalar(self, sql: SQL, params: Params = ()) -> object:
        with closing(self._execute(sql, params)) as cursor:
            row = cursor.fetchone()
            return row[0] if row is not None else None

    def one(self, sql: SQL, params: Params = ()) -> Row | None:
        with closing(self._execute(sql, params)) as cursor:
            row = cursor.fetchone()
            return dict(row) if row is not None else None

    def all(self, sql: SQL, params: Params = (), *, max_rows: int | None = None) -> list[Row]:
        if max_rows is not None and (type(max_rows) is not int or max_rows < 0):
            raise ValueError("max_rows must be a nonnegative integer")
        with closing(self._execute(sql, params)) as cursor:
            if max_rows is None:
                rows = cursor.fetchall()
            else:
                rows = cursor.fetchmany(max_rows) if max_rows else []
            return [dict(row) for row in rows]

    def write(self, sql: SQL, params: Params = (), *, returning: Returning | None = None) -> WriteResult:
        if returning not in (None, "id", "row"):
            raise ValueError("returning must be 'id' or 'row'")
        with closing(self._execute(sql, params)) as cursor:
            if returning is None:
                return {"affectedRows": cursor.rowcount}
            row = cursor.fetchone()
            # Stepping to the end of a single-row RETURNING statement sets rowcount.
            if cursor.fetchone() is not None:
                raise ValueError("A returning journal write must affect at most one row")
            if returning == "id":
                return {"affectedRows": cursor.rowcount, "id": row[0] if row is not None else None}
            return {"affectedRows": cursor.rowcount, "row": dict(row) if row is not None else None}

    def table_info(self, table: str) -> list[Row]:
        return self.all("SELECT * FROM pragma_table_info(?)", (table,))

    def query_agent(self, sql: str, params: Params, *, tables: set[str]) -> dict:
        def authorize(action, table, column, database, trigger):
            if action == sqlite3.SQLITE_READ:
                return sqlite3.SQLITE_OK if table in tables and database == "main" else sqlite3.SQLITE_DENY
            if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE}:
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION and (column or "").casefold() not in {"load_extension", "writefile", "readfile"}:
                return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        steps = 0

        def advance():
            nonlocal steps
            steps += 1
            return int(steps > 10000)

        self._connection.set_authorizer(authorize)
        self._connection.set_progress_handler(advance, 1000)
        try:
            rows = self.all(sql, params, max_rows=201)
            return {"rows": rows[:200], "truncated": len(rows) > 200}
        except sqlite3.Error as exc:
            raise ProactiveError("invalid_query", str(exc)) from exc
        finally:
            self._connection.set_authorizer(None)
            self._connection.set_progress_handler(None, 0)