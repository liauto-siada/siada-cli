"""Transactional V3 business commands shared by HTTP and in-process agents.

Local operations open short-lived SQLite connections. File publication and
backup are exclusive, while independent reads share access.
Model calls must take place outside these commands.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import threading
import uuid
from collections import OrderedDict
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from pathlib import Path
from typing import Callable, Iterator

from pydantic import ValidationError

from siada.services.proactive.business_services.writes import (
    LOCAL_COLUMNS, clear_goal_plan_references, insert_business_row, update_business_row,
)
from siada.services.proactive.review_content import legacy_card_markdown, validate_content
from siada.services.proactive.db.journal_db import (
    CloudJournalDBService, JournalDBService, SQLiteJournalDBService, WriteObserver, read_all_pages, read_id_batches,
)
from siada.services.proactive.files import RECORDING_IMAGE_ROUTE, ProactiveFiles, durable_write, sync_directory
from siada.services.proactive.models import (
    APPLICATION_TABLES, MODELS, SQLITE_MAX_ID, TERMINAL_STATUSES,
    ProactiveError, encode, identity, now, review_record_time, source_id,
)

JSON_COLUMNS = {"tags", "input", "interaction", "result", "payload", "source_review_ids", "images"}
FILE_COLUMNS = {
    "entries": ("recording_session_path",),
    "topics": ("content_path",),
    "goals": ("overview_plan_path", "detailed_plan_path"),
}
VERSIONED = {"goals", "goal_progress"}


class _StorageLock:
    """Allow concurrent readers and reentrant writers for database/file updates."""

    def __init__(self) -> None:
        self._condition = threading.Condition()
        self._readers: dict[int, int] = {}
        self._writer: int | None = None
        self._write_depth = 0
        self._waiting_writers = 0

    @contextmanager
    def read(self) -> Iterator[None]:
        thread = threading.get_ident()
        with self._condition:
            if thread != self._writer and thread not in self._readers:
                self._condition.wait_for(lambda: self._writer is None and not self._waiting_writers)
            self._readers[thread] = self._readers.get(thread, 0) + 1
        try:
            yield
        finally:
            with self._condition:
                self._readers[thread] -= 1
                if not self._readers[thread]:
                    del self._readers[thread]
                    self._condition.notify_all()

    def __enter__(self) -> None:
        thread = threading.get_ident()
        with self._condition:
            if thread != self._writer:
                if thread in self._readers:
                    raise RuntimeError("Cannot upgrade a storage read lock to a write lock")
                self._waiting_writers += 1
                try:
                    self._condition.wait_for(lambda: self._writer is None and not self._readers)
                    self._writer = thread
                finally:
                    self._waiting_writers -= 1
            self._write_depth += 1

    def __exit__(self, *_exc) -> None:
        with self._condition:
            self._write_depth -= 1
            if not self._write_depth:
                self._writer = None
                self._condition.notify_all()


class BusinessTransaction:
    """Validated commands used inside acceptance and result publication transactions."""

    def __init__(self, storage: "ProactiveStorage", db: JournalDBService) -> None:
        self.storage, self.journal_db = storage, db

    def get(self, table: str, object_id: int) -> dict:
        return self.storage._get(self.journal_db, table, object_id)

    def create(self, table: str, values: dict, *, expected_versions: dict | None = None) -> dict:
        versions = expected_versions or {}
        if table == "application_entry_relations":
            return self.relate(values, expected_versions=versions)
        values = self.storage._validate(self.journal_db, table, values)
        self.storage._check_versions(self.journal_db, versions)
        if table == "goal_progress":
            self.storage._require_parent_versions(self.journal_db, values, versions)
        result = self.storage._insert(self.journal_db, table, values)
        return self.get(table, result["id"])

    def update(
        self, table: str, object_id: int, changes: dict, *,
        expected_row_version: int | None = None, expected_versions: dict | None = None,
    ) -> dict:
        return self.storage._update(
            self.journal_db, table, object_id, changes, expected_row_version, expected_versions or {},
        )

    def organize_image_note(self, entry_id: int, changes: dict) -> dict:
        return self.storage._update(self.journal_db, "entries", entry_id, changes, organize_image_note=True)

    def relate(self, values: dict, *, expected_versions: dict | None = None) -> dict:
        return self.storage._relate(self.journal_db, values, expected_versions or {})

    def save_review(self, values: dict, entry_ids: list[int], *, generated: bool = True) -> dict:
        return self.storage._save_review(self.journal_db, values, entry_ids, generated=generated)


class ProactiveStorage:
    def __init__(self, data_root: Path, *, enable_cloud: bool = False) -> None:
        self.root = (data_root / "proactive").resolve()
        if not self.root.is_relative_to(data_root.resolve()):
            raise ProactiveError("invalid_data_root", "The proactive directory escapes the configured data root.", 503)
        self.path = self.root / "proactive.sqlite3"
        self._local = threading.local()
        self.files = ProactiveFiles(self.root, check_write=self._check_file_write)
        self._enable_cloud = enable_cloud
        self._lock = _StorageLock()
        self._run_lock = threading.Lock()
        self._requests: OrderedDict[str, dict] = OrderedDict()
        self._runs: OrderedDict[str, dict] = OrderedDict()
        self._pending_snapshots: set[str] = set()
        self._production_writers = 0
        self._page_supplements: dict[str, list[dict]] = {}
        self.on_application_commit: Callable[[], None] | None = None
        self.observe_write: WriteObserver | None = None

    def initialize(self) -> None:
        with self.write_files():
            self.root.mkdir(parents=True, exist_ok=True)
            if not self._enable_cloud and self.path.is_symlink():
                raise ProactiveError("invalid_data_root", "The business database cannot be a symbolic link.", 503)
            for directory in ("recording_sessions", "goals", "topics", "tmp"):
                self.files.directory(directory)
            if self._enable_cloud:
                return
            SQLiteJournalDBService.initialize(self.path)
            from siada.services.proactive.production_publication import recover_production_files
            recover_production_files(self)
            self.recover_files()
            from siada.services.proactive.application_files import recover_application_moves, migrate_application_files
            recover_application_moves(self)
            migrate_application_files(self)
            self.verify_files()

    # Fault-injection boundary for transactional publication tests.
    _commit = staticmethod(SQLiteJournalDBService.commit_connection)

    def _open_journal_db(self) -> JournalDBService:
        if self._enable_cloud:
            return CloudJournalDBService()
        return SQLiteJournalDBService(self.path)

    @contextmanager
    def read_only(self) -> Iterator[None]:
        previous = getattr(self._local, "read_only", False)
        self._local.read_only = True
        try:
            yield
        finally:
            self._local.read_only = previous

    def _check_file_write(self) -> None:
        if getattr(self._local, "read_only", False):
            raise RuntimeError("A storage read cannot write files")

    @contextmanager
    def read_files(self) -> Iterator[None]:
        """Hold a shared lock while reading files and their associated state."""
        with self._lock.read():
            yield

    @contextmanager
    def write_files(self) -> Iterator[None]:
        """Hold the exclusive lock for file publication and its associated state."""
        self._check_file_write()
        with self._lock:
            yield

    @contextmanager
    def transaction(self, *, write: bool = True) -> Iterator[JournalDBService]:
        if getattr(self._local, "in_transaction", False):
            raise RuntimeError("Nested business transactions are not supported")
        if write and getattr(self._local, "read_only", False):
            raise RuntimeError("A storage read cannot open a write transaction")
        # SQLite reads may accompany local files. Cloud queries have independent
        # requests and need no local lock unless a caller also reads local files.
        lock = self._lock if write else (nullcontext() if self._enable_cloud else self._lock.read())
        with lock:
            db = self._open_journal_db()
            if isinstance(db, SQLiteJournalDBService):
                with self._sqlite_transaction(db, write=write) as sqlite_db:
                    yield sqlite_db
            else:
                with self._cloud_operation(db, write=write) as cloud_db:
                    yield cloud_db

    @contextmanager
    def _cloud_operation(self, db: CloudJournalDBService, *, write: bool) -> Iterator[CloudJournalDBService]:
        db.read_only = not write
        try:
            with db.reuse_connections(), self._transaction_state(write=write):
                yield db
                if write:
                    self._publish_transaction_state()
        finally:
            # Earlier cloud requests may have committed before a later operation failed.
            if db.changed:
                self._notify_application_commit()

    @contextmanager
    def _sqlite_transaction(self, db: SQLiteJournalDBService, *, write: bool) -> Iterator[SQLiteJournalDBService]:
        observe_write = self.observe_write if write else None
        with self._transaction_state(write=write):
            try:
                db.begin(write=write, observer=observe_write)
                yield db
                changed, after_commit = db.commit(self._commit if write else None)
                if write:
                    self._publish_transaction_state()
            except sqlite3.IntegrityError as exc:
                db.rollback()
                raise ProactiveError("constraint_violation", "The write violates a business constraint.", 409) from exc
            except BaseException:
                db.rollback()
                raise
            finally:
                db.close()
        if after_commit is not None:
            after_commit()
        if write and changed:
            self._notify_application_commit()

    @contextmanager
    def _transaction_state(self, *, write: bool) -> Iterator[None]:
        self._local.in_transaction = True
        self._local.write_transaction = write
        self._local.pending_requests = {}
        self._local.pending_runs = {}
        self._local.application_moves = False
        try:
            yield
        finally:
            self._local.in_transaction = False
            self._local.write_transaction = False
            self._local.pending_requests = {}
            self._local.pending_runs = {}
            application_moves = self._local.application_moves
            self._local.application_moves = False
            if application_moves:
                from siada.services.proactive.application_files import recover_application_moves
                recover_application_moves(self)

    def _publish_transaction_state(self) -> None:
        with self._run_lock:
            self._requests.update(self._local.pending_requests)
            self._runs.update(self._local.pending_runs)
            active = {r["request_id"] for r in self._runs.values() if r["status"] not in TERMINAL_STATUSES}
            for key in list(self._requests):
                if len(self._requests) <= 1000:
                    break
                if key not in active:
                    del self._requests[key]
            for key in list(self._runs):
                if len(self._runs) <= 1000:
                    break
                if self._runs[key]["status"] in TERMINAL_STATUSES:
                    del self._runs[key]

    def _notify_application_commit(self) -> None:
        """Wake derived-page work only after complete publication, never inside a transaction."""
        if self.on_application_commit is not None and not self._production_writers:
            self.on_application_commit()

    @staticmethod
    def _decode(row: dict, table: str) -> dict:
        result = dict(row)
        for column in LOCAL_COLUMNS.get(table, ()):
            result.setdefault(column, None)
        for key in result:
            if result[key] is not None and key in JSON_COLUMNS:
                result[key] = json.loads(result[key])
        if table == "entries":
            result.pop("application_generation_status", None)
            result.pop("application_generation_available_at", None)
            result["important"] = bool(result["important"])
        if table in {"topics", "reviews"}:
            result["has_interactive_page"] = bool(result["has_interactive_page"])
        return result

    @staticmethod
    def _id(value: int) -> int:
        if type(value) is not int or not 1 <= value <= SQLITE_MAX_ID:
            raise ProactiveError("invalid_id", "Business IDs must be positive SQLite integers.")
        return value

    def _get(self, db: JournalDBService, table: str, object_id: int) -> dict:
        if table not in MODELS:
            raise ProactiveError("invalid_object_type", "Unknown business object type.")
        row = db.one(f"SELECT * FROM {table} WHERE id=?", (self._id(object_id),))
        if row is None:
            raise ProactiveError("object_not_found", "The requested business object does not exist.", 404)
        result = self._decode(row, table)
        if table == "goal_progress":
            self._get(db, "goals", result["parent_id"])
        return result

    def get(self, table: str, object_id: int) -> dict:
        with self.transaction(write=False) as db:
            row = self._get(db, table, object_id)
            if table == "reviews":
                self._check_review(db, row, self._related_ids(db, "review", object_id),
                                   generated=False, allow_missing_sources=True)
            return row

    def _application(self, db: JournalDBService, application_type: str, object_id: int) -> dict:
        if application_type not in APPLICATION_TABLES:
            raise ProactiveError("invalid_object_type", "Unknown application type.")
        row = self._get(db, APPLICATION_TABLES[application_type], object_id)
        if application_type == "todo" and row["progress_type"] != application_type:
            raise ProactiveError("invalid_object_type", "Progress identity does not match its application type.")
        return row

    def _version(self, db: JournalDBService, table: str, object_id: int, expected: int | None) -> dict:
        row = self._get(db, table, object_id)
        if table in VERSIONED and (type(expected) is not int or expected != row["row_version"]):
            raise ProactiveError("version_conflict", "The object was edited; reload before submitting.", 409)
        return row

    def _validate(
        self, db: JournalDBService, table: str, values: dict, object_id: int | None = None,
        *, skip_file_columns: set[str] | None = None,
    ) -> dict:
        if table == "goals" and isinstance(db, CloudJournalDBService):
            values = {key: value for key, value in values.items() if key not in LOCAL_COLUMNS["goals"]}
        try:
            values = MODELS[table].model_validate(values).model_dump()
        except (ValidationError, KeyError) as exc:
            raise ProactiveError("invalid_content", "Invalid fields, dates or business content.") from exc
        if table == "entries" and object_id is None:
            for url in values["images"]:
                if not url.startswith(RECORDING_IMAGE_ROUTE):
                    raise ProactiveError("invalid_image", "无效的记录图片。")
                self.files.recording_image_path(url.removeprefix(RECORDING_IMAGE_ROUTE))
        if table == "goal_progress":
            self._get(db, "goals", values["parent_id"])
        if table in {"topics", "goals"}:
            from siada.services.proactive.application_files import check_application_name
            check_application_name(db, table, values, object_id)
        for column in FILE_COLUMNS.get(table, ()):
            if values[column] is not None and column not in (skip_file_columns or set()):
                self._file_reference(table, object_id, column, values[column], values=values, db=db)
        if table == "application_entry_relations":
            self._application(db, values["application_type"], values["application_id"])
            self._get(db, "entries", values["entry_id"])
        return values

    def _file_reference(
        self, table: str, object_id: int | None, column: str, value: str, *,
        values: dict, db: JournalDBService | None = None,
    ) -> Path:
        if table == "entries":
            path = self.files.checked(value, relative=Path("recording_sessions"))
            parts = path.relative_to(self.root).parts
            if len(parts) != 4 or parts[2] != "snapshots" or path.suffix != ".jsonl":
                raise ProactiveError("invalid_snapshot", "Records must reference an immutable session snapshot.")
            self.files.session_path(parts[1], create=False)
            try:
                uuid.UUID(path.stem)
            except ValueError as exc:
                raise ProactiveError("invalid_snapshot", "Invalid snapshot identity.") from exc
            self.read_recording(path)
            return path
        if object_id is None:
            raise ProactiveError("invalid_file_path", "Commit the object before publishing its content file.")
        from siada.services.proactive.application_files import application_path
        target = application_path(self, table, {**values, "id": object_id}, column, db=db)
        if Path(value) != target:
            raise ProactiveError("invalid_file_path", "Content file does not belong to the requested object.")
        return self.files.checked(value)

    @staticmethod
    def _sql_values(table: str, values: dict) -> dict:
        return {
            key: encode(value) if key in JSON_COLUMNS
            else int(value) if type(value) is bool else value
            for key, value in values.items()
        }

    def _insert(self, db: JournalDBService, table: str, values: dict) -> dict:
        values = self._validate(db, table, values)
        if table == "reviews":
            self._check_review(db, values, [])
        if table == "goals" and values["lifecycle"] == "completed":
            raise ProactiveError("derived_status", "Goal completion is calculated from its todos.")
        if table == "goal_progress" and values["status"] != "todo":
            raise ProactiveError("derived_status", "Create progress before applying its completion state.")
        object_id = insert_business_row(db, table, self._sql_values(table, values))
        result = self._get(db, table, object_id)
        if table == "goals":
            from siada.services.proactive.application_files import check_application_paths
            check_application_paths(self, db, table, result)
        if table == "goal_progress":
            self._recompute(db, result)
        return result

    def create(self, table: str, values: dict, *, expected_versions: dict[tuple[str, int], int] | None = None) -> dict:
        with self.transaction() as db:
            return BusinessTransaction(self, db).create(table, values, expected_versions=expected_versions)

    def _check_versions(self, db: JournalDBService, versions: dict[tuple[str, int], int]) -> None:
        for (table, object_id), expected in versions.items():
            self._version(db, table, object_id, expected)

    def _require_parent_versions(self, db: JournalDBService, progress: dict, versions: dict) -> None:
        required = [("goals", progress["parent_id"])]
        for table, object_id in required:
            self._version(db, table, object_id, versions.get((table, object_id)))

    def _write_row(self, db: JournalDBService, table: str, object_id: int, values: dict) -> None:
        update_business_row(db, table, object_id, self._sql_values(table, values))

    def update(
        self, table: str, object_id: int, changes: dict, *,
        expected_row_version: int | None = None, expected_versions: dict | None = None,
    ) -> dict:
        with self.transaction() as db:
            return self._update(db, table, object_id, changes, expected_row_version, expected_versions or {})

    def _update(self, db, table, object_id, changes, expected_row_version=None, expected_versions=None,
                *, organize_image_note: bool = False, allow_goal_completion: bool = False,
                allow_goal_reopen: bool = False) -> dict:
        row = self._version(db, table, object_id, expected_row_version)
        versions = expected_versions or {}
        self._check_versions(db, versions)
        immutable = {"id", "create_time", "created_at", "row_version", "updated_at"}
        if table == "goal_progress":
            immutable |= {"progress_type", "completed_at"}
            self._require_parent_versions(db, row, versions)
        if table == "reviews":
            immutable |= {"start_date", "end_date", "review_type", "source_review_ids"}
        if table == "entries":
            immutable.update(("images", "application_generation_status", "application_generation_available_at"))
            if not (organize_image_note and row["record_type"] == "raw"
                    and changes.get("record_type") == "organized" and (row["images"] or db.scalar(
                        "SELECT 1 FROM markdown_imports WHERE entry_id=?", (object_id,)
                    ))):
                immutable |= {"record_type", "recording_session_path"}
        if table == "application_entry_relations":
            immutable |= {"application_type", "application_id", "entry_id", "relation_type"}
        if changes.keys() & immutable:
            raise ProactiveError("immutable_field", "This field is maintained by the business service.")
        if table == "goals" and "lifecycle" in changes and (
            changes["lifecycle"] == "completed" or row["lifecycle"] == "completed"
        ) and not (
            (allow_goal_completion and changes["lifecycle"] == "completed")
            or (allow_goal_reopen and row["lifecycle"] == "completed" and changes["lifecycle"] in {"active", "pending"})
        ):
            raise ProactiveError("derived_status", "Goal completion is calculated from progress.")
        merged = {key: value for key, value in row.items() if key != "id"}
        merged.update(changes)
        if table == "goal_progress":
            if "parent_id" in changes:
                self._require_parent_versions(db, merged, versions)
            if merged["status"] != row["status"]:
                merged["completed_at"] = now() if merged["status"] == "done" else None
        merged = self._validate(db, table, merged, object_id, skip_file_columns={
            column for column in FILE_COLUMNS.get(table, ()) if merged.get(column) == row.get(column)
        })
        if table == "reviews":
            relation_ids = self._related_ids(db, "review", object_id)
            self._check_review(db, merged, relation_ids)
        if merged == {key: value for key, value in row.items() if key != "id"}:
            return row
        if "updated_at" in merged:
            merged["updated_at"] = now()
        if table in VERSIONED:
            merged["row_version"] += 1
        if table in {"topics", "goals"} and not isinstance(db, CloudJournalDBService):
            from siada.services.proactive.application_files import move_application_files
            merged = move_application_files(self, db, table, row, merged)
        fields = merged
        if isinstance(db, CloudJournalDBService):
            fields = {key: value for key, value in merged.items() if value != row.get(key)}
        self._write_row(db, table, object_id, fields)
        if table == "entries" and changes.keys() & {"content", "occurred_time"}:
            self._invalidate_summary_entry(db, object_id)
            for related in db.all(
                "SELECT application_id FROM application_entry_relations WHERE application_type='review' AND entry_id=?",
                (object_id,),
            ):
                self._invalidate_review_source(db, related["application_id"], object_id)
            for related in db.all(
                "SELECT application_id FROM application_entry_relations WHERE application_type='goal' AND entry_id=?",
                (object_id,),
            ):
                self._invalidate_goal_plans(db, related["application_id"])
        if table == "goal_progress":
            self._recompute(db, row, merged)
        return self._get(db, table, object_id)

    def _touch(self, db: JournalDBService, table: str, object_id: int) -> None:
        if table in VERSIONED:
            db.write(f"UPDATE {table} SET row_version=row_version+1,updated_at=? WHERE id=?", (now(), object_id))
        elif table == "topics":
            db.write("UPDATE topics SET updated_at=? WHERE id=?", (now(), object_id))

    def _invalidate_goal_plans(self, db: JournalDBService, goal_id: int) -> None:
        clear_goal_plan_references(db, goal_id)
        self._touch(db, "goals", goal_id)

    def _recompute(self, db: JournalDBService, *progresses: dict) -> None:
        for goal_id in {progress["parent_id"] for progress in progresses}:
            rows = db.all(
                "SELECT status FROM goal_progress WHERE parent_id=?",
                (goal_id,),
            )
            goal = self._get(db, "goals", goal_id)
            lifecycle = goal["lifecycle"]
            if rows and all(row["status"] == "done" for row in rows):
                lifecycle = "completed"
            elif lifecycle == "completed":
                lifecycle = "active"
            elif lifecycle == "pending" and any(row["status"] == "done" for row in rows):
                lifecycle = "active"
            db.write(
                "UPDATE goals SET lifecycle=?,row_version=row_version+1,updated_at=? WHERE id=?",
                (lifecycle, now(), goal_id),
            )

    def _related_ids(self, db, application_type, application_id) -> list[int]:
        return [row["entry_id"] for row in read_all_pages(db,
            "SELECT entry_id FROM application_entry_relations WHERE application_type=? AND application_id=? ORDER BY id",
            (application_type, application_id),
        )]

    def relate(self, values: dict, *, expected_versions: dict | None = None) -> dict:
        with self.transaction() as db:
            return self._relate(db, values, expected_versions or {})

    def _relate(self, db, values, versions) -> dict:
        validated = self._validate(db, "application_entry_relations", values)
        kind, object_id = validated["application_type"], validated["application_id"]
        table = APPLICATION_TABLES[kind]
        if table in VERSIONED:
            self._version(db, table, object_id, versions.get((table, object_id)))
            if table == "goal_progress":
                self._require_parent_versions(db, self._get(db, table, object_id), versions)
        existing = db.one(
            "SELECT * FROM application_entry_relations WHERE application_type=? AND application_id=? AND entry_id=? AND relation_type=?",
            (kind, object_id, validated["entry_id"], validated["relation_type"]),
        )
        if existing:
            return self._decode(existing, "application_entry_relations")
        if kind in {"goal", "todo"}:
            goal_id = object_id if kind == "goal" else self._progress_goal(db, object_id)
            self._check_entry_goal(db, validated["entry_id"], goal_id)
            if kind != "goal" and self._entry_goal(db, validated["entry_id"]) is None:
                self._insert(db, "application_entry_relations", {
                    "application_type": "goal", "application_id": goal_id,
                    "entry_id": validated["entry_id"],
                })
        result = self._insert(db, "application_entry_relations", validated)
        self._touch(db, table, object_id)
        if table == "goal_progress":
            self._recompute(db, self._get(db, table, object_id))
        return result

    def _progress_goal(self, db: JournalDBService, progress_id: int) -> int:
        return self._get(db, "goal_progress", progress_id)["parent_id"]

    def _entry_goal(self, db: JournalDBService, entry_id: int) -> int | None:
        self._get(db, "entries", entry_id)
        return db.scalar(
            "SELECT application_id FROM application_entry_relations WHERE entry_id=? AND application_type='goal'",
            (entry_id,),
        )

    def _check_entry_goal(self, db: JournalDBService, entry_id: int, goal_id: int) -> None:
        if self._entry_goal(db, entry_id) not in {None, goal_id}:
            raise ProactiveError("goal_relation_conflict", "这条记录已关联其他目标，请先处理关联。", 409)

    def related_entries(self, application_type: str, application_id: int) -> list[dict]:
        with self.transaction(write=False) as db:
            self._application(db, application_type, application_id)
            return [self._decode(row, "entries") for row in db.all(
                """SELECT DISTINCT e.* FROM entries e JOIN application_entry_relations r ON e.id=r.entry_id
                   WHERE r.application_type=? AND r.application_id=? ORDER BY e.create_time DESC,e.id DESC""",
                (application_type, application_id),
            )]

    def _check_review(self, db, values, entry_ids, *, generated=True, allow_missing_sources=False) -> None:
        if values.get("source_review_ids"):
            from siada.services.proactive.reviews import ReviewService
            entry_ids = ReviewService(self).summary_source_ids(db, values["source_review_ids"])
        sources = {value: self._get(db, "entries", value) for value in entry_ids}
        self._validate_review_sources(db, values, sources, generated=generated,
                                      allow_missing_sources=allow_missing_sources)

    def _validate_review_sources(
        self, db: JournalDBService, values: dict, sources: dict[int, dict], *,
        generated: bool, allow_missing_sources: bool,
    ) -> None:
        if generated and not sources:
            raise ProactiveError("unknown_source", "生成回顾必须有记录依据。")
        if set(sources) & self.pending_entry_ids():
            raise ProactiveError("record_not_ready", "回顾来源尚未完成整理。", 409)
        for source in sources.values():
            if (not values.get("source_review_ids")
                    and review_record_time(source["occurred_time"], source["create_time"])[:10] > values["end_date"]):
                raise ProactiveError("future_evidence", "Review evidence cannot occur after its period.")
        content_sources = set(sources)
        if allow_missing_sources:
            # Reading and editing saved prose may retain deleted-note links.
            # Existing notes still require a relation; generation stays strict.
            references = {source_id(match[1]) for match in re.finditer(r"#journal/([^\s)<>\"']+)", values["content"])}
            unconfirmed = references - content_sources
            existing = read_id_batches(db, "SELECT id FROM entries WHERE id IN ({ids}) ORDER BY id", sorted(unconfirmed))
            content_sources.update(unconfirmed - {row["id"] for row in existing})
        validate_content(values["content"], content_sources)

    def save_review(self, values: dict, entry_ids: list[int], *, generated: bool = True) -> dict:
        with self.transaction() as db:
            return self._save_review(db, values, entry_ids, generated=generated)

    def _save_review(self, db, values, entry_ids, *, generated=True, allow_missing_sources=False) -> dict:
        from siada.services.proactive.reviews import ReviewService
        service = ReviewService(self)
        for entry_id in entry_ids:
            self._get(db, "entries", entry_id)
        entry_ids = sorted(set().union(*(service.expand(db, entry_id) for entry_id in entry_ids)))
        values = self._validate(db, "reviews", values)
        self._check_review(db, values, entry_ids, generated=generated,
                           allow_missing_sources=allow_missing_sources)
        old = db.one(
            "SELECT * FROM reviews WHERE review_type=? AND start_date=?", (values["review_type"], values["start_date"]),
        )
        if old:
            for removed in set(self._related_ids(db, "review", old["id"])) - set(entry_ids):
                self._invalidate_summary_entry(db, removed)
            values["create_time"] = old["create_time"]
            values["has_interactive_page"] = bool(old["has_interactive_page"]) if not values["source_review_ids"] else False
            values["interactive_page_url"] = old["interactive_page_url"] if not values["source_review_ids"] else None
            object_id = old["id"]
            self._write_row(db, "reviews", object_id, values)
            db.write("DELETE FROM application_entry_relations WHERE application_type='review' AND application_id=?", (object_id,))
        else:
            fields = self._sql_values("reviews", values)
            object_id = db.write(
                f"INSERT INTO reviews ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) RETURNING id",
                tuple(fields.values()),
                returning="id",
            )["id"]
        for entry_id in ([] if values["source_review_ids"] else dict.fromkeys(entry_ids)):
            self._insert(db, "application_entry_relations", {
                "application_type": "review", "application_id": object_id, "entry_id": entry_id,
            })
        return self._get(db, "reviews", object_id)

    def list(self, table: str, *, limit: int = 50, offset: int = 0, filters: dict | None = None) -> list[dict]:
        if table not in MODELS or type(limit) is not int or not 1 <= limit <= 200 or type(offset) is not int or offset < 0:
            raise ProactiveError("invalid_query", "Invalid object type or pagination.")
        filters = filters or {}
        allowed = set(MODELS[table].model_fields) | {"id"}
        if not set(filters).issubset(allowed):
            raise ProactiveError("invalid_query", "Unknown query field.")
        clauses, args = [], []
        for key, value in filters.items():
            clauses.append(f"{key} IS ?" if value is None else f"{key}=?")
            args.append(encode(value) if key in JSON_COLUMNS else value)
        order = "updated_at DESC,id DESC" if table == "goals" else (
            "position,id" if table == "goal_progress" else
            "create_time DESC,id DESC" if table in {"entries", "topics", "reviews"} else "id DESC"
        )
        with self.transaction(write=False) as db:
            rows = db.all(
                f"SELECT * FROM {table} {'WHERE ' + ' AND '.join(clauses) if clauses else ''} ORDER BY {order} LIMIT ? OFFSET ?",
                (*args, limit, offset),
            )
            results = [self._decode(row, table) for row in rows]
            if table == "reviews":
                for row in results:
                    self._check_review(db, row, self._related_ids(db, "review", row["id"]),
                                       generated=False, allow_missing_sources=True)
            return results

    def _invalidate_summary_entry(self, db: JournalDBService, entry_id: int) -> None:
        """Retain prose while flagging removed evidence for later regeneration."""
        from siada.services.proactive.business_services.journal import REVIEWS_WITH_SOURCES
        from siada.services.proactive.reviews import ReviewService
        for summary in db.all(REVIEWS_WITH_SOURCES):
            if entry_id in ReviewService(self).summary_source_ids(db, json.loads(summary["source_review_ids"])):
                self._invalidate_review_source(db, summary["id"], entry_id)

    def _invalidate_review_dependents(self, db: JournalDBService, review_id: int) -> None:
        """Preserve aggregate prose while releasing references to a removed review."""
        from siada.services.proactive.business_services.journal import REVIEWS_WITH_SOURCES
        from siada.services.proactive.reviews import ReviewService
        for entry_id in ReviewService(self).summary_source_ids(db, [review_id]):
            self._invalidate_summary_entry(db, entry_id)
        for row in db.all(REVIEWS_WITH_SOURCES):
            sources = json.loads(row["source_review_ids"])
            if review_id in sources:
                remaining = [value for value in sources if value != review_id]
                db.write("UPDATE reviews SET source_review_ids=? WHERE id=?", (encode(remaining), row["id"]))

    def _invalidate_review_source(self, db: JournalDBService, review_id: int, entry_id: int) -> None:
        original = db.scalar("SELECT content FROM reviews WHERE id=?", (review_id,))
        if original is None:
            return
        # Free prose has no reliable event boundaries. Preserve user edits and
        # make invalidated evidence explicit rather than guessing sentences to delete.
        content = re.sub(rf"#journal/{entry_id}(?=[\s)<>\"']|$)", "#source-unavailable", original)
        notice = "来源记录已变更，相关内容需重新核实。"
        if notice not in content:
            content = f"> {notice}\n\n{content}"
        db.write("UPDATE reviews SET content=?,has_interactive_page=0,interactive_page_url=NULL WHERE id=?",
                   (content, review_id))
        db.write("""DELETE FROM application_entry_relations
                      WHERE application_type='review' AND application_id=? AND entry_id=?""",
                   (review_id, entry_id))

    def goal_detail(self, goal_id: int) -> dict:
        with self.transaction(write=False) as db:
            goal = self._get(db, "goals", goal_id)
            todos = [self._decode(row, "goal_progress") for row in db.all(
                "SELECT * FROM goal_progress WHERE parent_id=? ORDER BY position,id",
                (goal_id,),
            )]
            return {"goal": goal, "todos": todos}

    def delete(
        self, table: str, object_id: int, *,
        expected_row_version: int | None = None, expected_versions: dict | None = None,
    ) -> None:
        with self.transaction() as db:
            row = self._version(db, table, object_id, expected_row_version)
            versions = expected_versions or {}
            self._check_versions(db, versions)
            targets = []
            if table == "goals":
                targets.extend(("todo", item["id"]) for item in db.all(
                    "SELECT id FROM goal_progress WHERE parent_id=?", (object_id,),
                ))
                for kind, item_id in targets:
                    db.write("DELETE FROM goal_progress WHERE id=?", (item_id,))
                targets.append(("goal", object_id))
            elif table == "goal_progress":
                self._require_parent_versions(db, row, versions)
                targets.append((row["progress_type"], object_id))
                for _, item_id in targets:
                    db.write("DELETE FROM goal_progress WHERE id=?", (item_id,))
                self._recompute(db, row)
            elif table in {"topics", "reviews"}:
                if table == "reviews":
                    self._invalidate_review_dependents(db, object_id)
                elif not isinstance(db, CloudJournalDBService):
                    from siada.services.proactive.application_files import stage_topic_content_deletion
                    stage_topic_content_deletion(self, row)
                targets.append(("topic" if table == "topics" else "review", object_id))
            elif table == "application_entry_relations":
                app_table = APPLICATION_TABLES[row["application_type"]]
                if row["application_type"] == "review":
                    self._invalidate_review_source(db, row["application_id"], row["entry_id"])
                if app_table in VERSIONED:
                    self._version(db, app_table, row["application_id"], versions.get((app_table, row["application_id"])))
                    if app_table == "goal_progress":
                        self._require_parent_versions(db, self._application(db, row["application_type"], row["application_id"]), versions)
                if row["application_type"] == "goal":
                    self._invalidate_goal_plans(db, row["application_id"])
                self._touch(db, app_table, row["application_id"])
                if app_table == "goal_progress":
                    self._recompute(db, self._application(db, row["application_type"], row["application_id"]))
            for kind, item_id in targets:
                db.write("DELETE FROM application_entry_relations WHERE application_type=? AND application_id=?", (kind, item_id))
            if table != "goal_progress":
                db.write(f"DELETE FROM {table} WHERE id=?", (object_id,))

    def read_recording(self, path: Path | str) -> list[dict]:
        with self.read_files():
            messages = self.files.read_session(path)
            for message in messages:
                if isinstance(message["content"], dict):
                    try:
                        message["content"] = legacy_card_markdown(message["content"])
                    except (ProactiveError, KeyError, TypeError) as exc:
                        raise ProactiveError("corrupt_recording", "Invalid structured recording message.", 409) from exc
            return messages

    def append_recording(self, session_id: str, role: str, content: str, expected_sequence: int,
                         *, images: list[str] | None = None) -> dict:
        with self.write_files():
            if not isinstance(content, str):
                raise ProactiveError("invalid_message", "Recording messages must be text.")
            return self.files.append(session_id, role, content, expected_sequence, images=images)

    def snapshot_recording(self, session_id: str) -> Path:
        with self.write_files():
            self.read_recording(self.files.session_path(session_id))
            path = self.files.snapshot(session_id)
            self._pending_snapshots.add(str(path))
            return path

    def release_snapshot(self, path: Path) -> None:
        """Release an unpublished snapshot after its caller abandons publication."""
        with self.write_files():
            self._pending_snapshots.discard(str(path))

    def publish_file(self, table: str, object_id: int, kind: str, content: str, *,
                     expected_row_version=None, topic_name: str | None = None) -> dict:
        kinds = {("topics", "content"): ("content_path", "content.md"),
                 ("goals", "overview"): ("overview_plan_path", "overview.md"),
                 ("goals", "detailed"): ("detailed_plan_path", "detailed.md")}
        if (table, kind) not in kinds or not isinstance(content, str) or not content.strip() or "\x00" in content:
            raise ProactiveError("invalid_file_content", "Expected a supported kind and nonempty Markdown text.")
        if len(content.encode("utf-8")) > 524288:
            raise ProactiveError("invalid_file_content", "Markdown exceeds the content size limit.")
        if topic_name is not None and table != "topics":
            raise ProactiveError("invalid_file_content", "A topic name is only supported for topic content.")
        column, filename = kinds[(table, kind)]
        with self.write_files():
            with self.transaction(write=False) as db:
                row = self._version(db, table, object_id, expected_row_version)
                if topic_name is not None:
                    self._validate(db, table, {**{key: value for key, value in row.items() if key != "id"},
                                              "name": topic_name}, object_id,
                                   skip_file_columns=set(FILE_COLUMNS.get(table, ())))
                if table == "goals":
                    self._check_plan_sources(db, object_id, content)
            from siada.services.proactive.application_files import application_path
            target = application_path(self, table, row, column)
            self.files.directory(str(target.parent.relative_to(self.root)))
            self.files.checked(target, exists=False)
            write_id = str(uuid.uuid4())
            directory = self.files.directory(f"tmp/{write_id}")
            staged = directory / "new"
            durable_write(staged, content.encode("utf-8"))
            had_previous = target.exists()
            if had_previous:
                durable_write(directory / "previous", target.read_bytes())
            # Commit the recovery intent BEFORE replacing a fixed path.
            with self.transaction() as db:
                db.write("INSERT INTO file_publications VALUES (?,?,?)", (write_id, str(target), int(had_previous)))
            try:
                os.replace(staged, target)
                sync_directory(target.parent)
                with self.transaction() as db:
                    row = self._version(db, table, object_id, expected_row_version)
                    if table == "goals":
                        self._check_plan_sources(db, object_id, content)
                    values = {key: value for key, value in row.items() if key != "id"}
                    values[column] = str(target)
                    values["updated_at"] = now()
                    if table in VERSIONED:
                        values["row_version"] += 1
                    self._write_row(db, table, object_id, self._validate(
                        db, table, values, object_id,
                        skip_file_columns=set(FILE_COLUMNS.get(table, ())) - {column},
                    ))
                    if topic_name is not None:
                        # Rename the newly published content in the same commit.
                        # Move recovery restores its old path before publication
                        # recovery restores its old bytes if this commit fails.
                        self._update(db, table, object_id, {"name": topic_name})
                    db.write("DELETE FROM file_publications WHERE write_id=?", (write_id,))
                shutil.rmtree(directory)
                return self.get(table, object_id)
            except BaseException:
                # The journal remains durable if restoration itself fails.
                self.recover_files()
                raise

    def _check_plan_sources(self, db: JournalDBService, goal_id: int, content: str) -> None:
        for match in re.finditer(r"(?:#journal/|(?:/api)?/entries/)([1-9][0-9]*)", content):
            entry_id = self._id(int(match.group(1)))
            if self._entry_goal(db, entry_id) != goal_id:
                raise ProactiveError("goal_relation_conflict", "方案引用的记录须先关联当前目标。", 409)

    def read_file(self, table: str, object_id: int, kind: str) -> str | None:
        columns = {("topics", "content"): "content_path", ("goals", "overview"): "overview_plan_path",
                   ("goals", "detailed"): "detailed_plan_path"}
        if (table, kind) not in columns:
            raise ProactiveError("invalid_file_kind", "Unknown business file kind.")
        with self.read_files():
            row = self.get(table, object_id)
            return self._read_markdown(table, row, columns[(table, kind)])

    def _read_markdown(self, table: str, row: dict, column: str) -> str | None:
        if row[column] is None:
            return None
        path = self._file_reference(table, row["id"], column, row[column], values=row)
        try:
            content = path.read_text(encoding="utf-8")
            if not content.strip() or "\x00" in content:
                raise ValueError()
            return content
        except (UnicodeError, ValueError) as exc:
            raise ProactiveError("corrupt_file", "The business Markdown file is corrupt.", 409) from exc

    def recover_files(self) -> None:
        with self.write_files():
            with self.transaction(write=False) as db:
                publications = db.all("SELECT * FROM file_publications")
            for publication in publications:
                if publication["write_id"].startswith("production-"):
                    continue
                directory = self.files.checked(self.root / "tmp" / publication["write_id"], exists=False)
                target = Path(publication["target"])
                self.files.checked(target, exists=False)
                if publication["had_previous"]:
                    previous = self.files.checked(directory / "previous")
                    restored = directory / "restored"
                    if restored.exists():
                        restored.unlink()
                    durable_write(restored, previous.read_bytes())
                    os.replace(restored, target)
                elif target.exists():
                    target.unlink()
                sync_directory(target.parent)
                with self.transaction() as db:
                    db.write("DELETE FROM file_publications WHERE write_id=?", (publication["write_id"],))
                shutil.rmtree(directory)

    def verify_files(self) -> None:
        with self.transaction(write=False) as db:
            if isinstance(db, CloudJournalDBService):
                # Object references are owned and validated by the cloud endpoints.
                return
            for table, columns in FILE_COLUMNS.items():
                for row in db.all(f"SELECT * FROM {table}"):
                    for column in columns:
                        if row[column] is not None:
                            try:
                                self._file_reference(table, row["id"], column, row[column], values=row, db=db)
                            except ProactiveError as exc:
                                if table == "goals" and exc.code in {"missing_file", "corrupt_file"}:
                                    continue
                                raise ProactiveError(
                                    exc.code, f"{table} id={row['id']} field={column}: {exc.message}", exc.status,
                                ) from exc

    def cleanup_files(self) -> list[str]:
        """Delete unreferenced snapshots/content only; current sessions are retained."""
        with self.write_files():
            if self._production_writers:
                return []
            with self.transaction(write=False) as db:
                refs = {row[column] for table, columns in FILE_COLUMNS.items() for column in columns
                        for row in db.all(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL")}
                # A committed reference now owns the snapshot instead of its publisher.
                self._pending_snapshots.difference_update(refs)
                if db.scalar("SELECT 1 FROM file_publications LIMIT 1"):
                    return []
            removed = []
            for pattern in ("recording_sessions/*/snapshots/*.jsonl", "topics/*.md", "topics/*/*.md", "goals/*/*.md"):
                for path in self.root.glob(pattern):
                    self.files.checked(path)
                    if str(path) not in refs and str(path) not in self._pending_snapshots:
                        if path.suffix == ".jsonl":
                            metadata = path.with_suffix(".sources.json")
                            self.files.checked(metadata, exists=False)
                            if metadata.exists():
                                metadata.unlink()
                                removed.append(str(metadata))
                        path.unlink()
                        removed.append(str(path))
            for directory in (self.root / "tmp").iterdir():
                self.files.checked(directory, exists=False)
                if directory.is_dir():
                    shutil.rmtree(directory)
                    removed.append(str(directory))
            return removed

    def backup(self, destination: Path) -> Path:
        """Publish a consistent complete backup into a new directory."""
        with self.write_files():
            if self._production_writers:
                raise ProactiveError("production_busy", "Retry backup after application file editing finishes.", 409)
            destination = destination.resolve()
            if destination.exists() or destination.is_relative_to(self.root) or self.root.is_relative_to(destination):
                raise ProactiveError("invalid_backup_path", "Backup requires a new directory outside the live data root.")
            destination.parent.mkdir(parents=True, exist_ok=True)
            staging = destination.parent / f".{destination.name}-{uuid.uuid4()}"
            staging.mkdir()
            try:
                self.recover_files()
                self.verify_files()
                with self.transaction(write=False) as db:
                    current_refs = {row[column] for table, columns in FILE_COLUMNS.items() for column in columns
                                    for row in db.all(f"SELECT {column} FROM {table} WHERE {column} IS NOT NULL")}
                SQLiteJournalDBService.backup(self.path, staging / "proactive.sqlite3")
                for directory in ("recording_sessions", "goals", "topics", "code"):
                    for path in (self.root / directory).rglob("*"):
                        if directory == "code":
                            parts = path.relative_to(self.root / "code").parts
                            if parts[0] == "cloud" or any(part.startswith((".build-", ".snapshots-")) for part in parts):
                                continue
                        self.files.checked(path, exists=False)
                        if path.is_file() and (directory in {"recording_sessions", "code"} or str(path) in current_refs):
                            target = staging / path.relative_to(self.root)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            durable_write(target, path.read_bytes())
                (staging / "tmp").mkdir()
                os.replace(staging, destination)
                sync_directory(destination.parent)
                return destination
            except BaseException:
                shutil.rmtree(staging)
                raise

    def begin_production(self) -> None:
        """Protect files being created outside database transactions from cleanup."""
        with self.write_files():
            self._production_writers += 1

    def queue_page_supplement(self, topic_id: int, run_id: str, content: str) -> None:
        """Hand successful feedback to page production without changing topic content."""
        with self.write_files():
            pending = self._page_supplements.setdefault(f"topic:{topic_id}", [])
            if not any(item["run_id"] == run_id for item in pending):
                pending.append({"run_id": run_id, "content": content})
            self._notify_application_commit()

    def end_production(self) -> None:
        with self.write_files():
            self._production_writers -= 1
            self._notify_application_commit()

    def submit(
        self, request_id: str, operation: str, payload: dict,
        command: Callable[[BusinessTransaction], dict] | None = None, *,
        run_kind: str | None = None, scope: str | None = None, run_input: dict | None = None,
    ) -> dict:
        """Publish process-local receipts and work only after the business commit succeeds."""
        identity(request_id)
        identity(operation)
        if not isinstance(payload, dict) or (run_input is not None and not isinstance(run_input, dict)):
            raise ProactiveError("invalid_input", "Request and run inputs must be JSON objects.")
        if run_kind is not None:
            identity(run_kind)
            identity(scope)
        encoded = encode(payload)
        with self.transaction() as db:
            old = self.request_record(request_id)
            if old:
                if old["operation"] != operation or old["payload"] != encoded:
                    raise ProactiveError("request_conflict", "This request identity was used with different content.", 409)
                return old["result"]
            result = command(BusinessTransaction(self, db)) if command is not None else {}
            if not isinstance(result, dict):
                raise ProactiveError("invalid_result", "Business command results must be JSON objects.")
            result = {**result, "requestId": request_id}
            run_id = str(uuid.uuid4()) if run_kind is not None else None
            if run_id:
                result.update(runId=run_id, status="queued")
            self._local.pending_requests[request_id] = {
                "operation": operation, "payload": encoded, "result": deepcopy(result), "created_at": now(),
            }
            if run_id:
                self._local.pending_runs[run_id] = {
                    "run_id": run_id, "request_id": request_id, "kind": run_kind, "scope": scope,
                    "status": "queued", "input": deepcopy(run_input if run_input is not None else payload),
                    "input_sequence": 1, "interaction": None, "result": None, "error": None,
                    "created_at": now(), "updated_at": now(),
                }
            return result

    def request_record(self, request_id: str) -> dict | None:
        identity(request_id)
        with self._run_lock:
            row = getattr(self._local, "pending_requests", {}).get(request_id, self._requests.get(request_id))
        return deepcopy(row) if row is not None else None

    def request(self, request_id: str) -> dict:
        row = self.request_record(request_id)
        if row is None:
            raise ProactiveError("request_not_found", "The request is not available in this process.", 404)
        return row["result"]

    def _run(self, db: JournalDBService | None, run_id: str) -> dict:
        identity(run_id)
        with self._run_lock:
            row = getattr(self._local, "pending_runs", {}).get(run_id, self._runs.get(run_id))
        if row is None:
            raise ProactiveError("run_not_found", "The requested run does not exist.", 404)
        return deepcopy(row)

    def run(self, run_id: str) -> dict:
        return self._run(None, run_id)

    def run_records(self) -> list[dict]:
        with self._run_lock:
            rows = {**self._runs, **getattr(self._local, "pending_runs", {})}
        return deepcopy(list(rows.values()))

    def update_run(self, run_id: str, **changes) -> dict:
        """Stage a run change inside the current business transaction."""
        if not getattr(self._local, "write_transaction", False):
            raise RuntimeError("Run changes require an owning business transaction")
        run = self._run(None, run_id)
        if set(changes) - set(run):
            raise ProactiveError("invalid_input", "Unknown run field.")
        run.update(deepcopy(changes), updated_at=now())
        self._local.pending_runs[run_id] = run
        return deepcopy(run)

    def pending_entry_ids(self) -> set[int]:
        return {entry_id for run in self.run_records()
                if run["kind"] == "recording" and run["status"] != "succeeded"
                and (run["input"].get("phase") == "tags" or run["input"].get("imageCapture"))
                for entry_id in run["input"].get("sourceIds", [])}

    def queued_runs(self) -> list[dict]:
        return [run for run in self.run_records() if run["status"] == "queued"]

    def recover_runs(self) -> list[dict]:
        """Never replay an agent call whose external effects may already have happened."""
        with self.transaction():
            for run in self.run_records():
                if run["status"] in {"running", "input_required", "cancel_requested"}:
                    self.update_run(run["run_id"],
                                    status="cancelled" if run["status"] == "cancel_requested" else "interrupted",
                                    error="process_interrupted")
        return self.queued_runs()

    def claim_run(self, run_id: str) -> dict | None:
        with self.transaction() as db:
            run = self._run(db, run_id)
            if run["status"] != "queued":
                return None
            return self.update_run(run_id, status="running")

    def complete_run(
        self, run_id: str, sequence: int, result: dict,
        publish: Callable[[BusinessTransaction], dict] | None = None,
    ) -> dict:
        """Commit business output before exposing the process-local completion receipt."""
        with self.transaction() as db:
            run = self._run(db, run_id)
            if run["status"] == "succeeded":
                return run
            if run["status"] != "running" or run["input_sequence"] != sequence:
                raise ProactiveError("input_conflict", "Run input or status changed before publication.", 409)
            if publish is not None:
                result = publish(BusinessTransaction(self, db))
            if not isinstance(result, dict):
                raise ProactiveError("invalid_result", "Run results must be JSON objects.")
            return self.update_run(run_id, status="succeeded", result=result, interaction=None, error=None)

    def set_run_state(self, run_id: str, status: str, *, error: str | None = None, sequence: int | None = None) -> dict:
        with self.transaction() as db:
            run = self._run(db, run_id)
            if run["status"] in TERMINAL_STATUSES or run["status"] == status:
                return run
            if sequence is not None and run["input_sequence"] != sequence:
                raise ProactiveError("input_conflict", "Run input has changed.", 409)
            allowed = {
                "failed": {"running"}, "interrupted": {"running", "input_required"},
                "cancel_requested": {"running", "input_required"},
                "cancelled": {"queued", "cancel_requested", "input_required"},
            }
            if run["status"] not in allowed.get(status, set()):
                raise ProactiveError("invalid_run_transition", "Invalid run state transition.", 409)
            return self.update_run(run_id, status=status, error=error)

    def require_input(self, run_id: str, sequence: int, interaction: dict) -> dict:
        identity(interaction.get("interactionId"))
        if set(interaction) - {"interactionId", "prompt", "options"} or not isinstance(interaction.get("prompt"), str):
            raise ProactiveError("invalid_interaction", "Invalid pending interaction.")
        options = interaction.get("options")
        if options is not None and (not isinstance(options, list) or not options or any(not isinstance(item, str) for item in options)):
            raise ProactiveError("invalid_interaction", "Interaction options must be nonempty strings.")
        with self.transaction() as db:
            run = self._run(db, run_id)
            if run["status"] != "running" or run["input_sequence"] != sequence:
                raise ProactiveError("input_conflict", "Run input changed before asking for a response.", 409)
            return self.update_run(run_id, status="input_required", interaction=interaction)

    def respond(self, request_id: str, run_id: str, interaction_id: str, sequence: int, answer: str) -> dict:
        def command(transaction):
            db = transaction.journal_db
            run = self._run(db, run_id)
            if run["status"] != "input_required" or run["input_sequence"] != sequence or run["interaction"]["interactionId"] != interaction_id:
                raise ProactiveError("input_conflict", "This interaction is no longer awaiting a response.", 409)
            if not isinstance(answer, str) or not 1 <= len(answer) <= 10000:
                raise ProactiveError("invalid_answer", "A response must be nonempty text.")
            options = run["interaction"].get("options")
            if options is not None and answer not in options:
                raise ProactiveError("invalid_answer", "Choose an allowed interaction option.")
            inputs = run["input"]
            if "responses" in inputs and not isinstance(inputs["responses"], list):
                raise ProactiveError("invalid_input", "Run response history must be an array.")
            inputs.setdefault("responses", []).append({"interactionId": interaction_id, "answer": answer})
            return self.update_run(run_id, status="running", input=inputs,
                                   input_sequence=run["input_sequence"] + 1, interaction=None)
        return self.submit(request_id, "run_response", {
            "runId": run_id, "interactionId": interaction_id, "sequence": sequence, "answer": answer,
        }, command)