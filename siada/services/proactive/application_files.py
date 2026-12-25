"""Name-based application paths and recoverable moves during database edits."""

import json
import os
import shutil
import unicodedata
import uuid
from pathlib import Path

from siada.services.proactive.files import durable_write, sync_directory
from siada.services.proactive.models import ProactiveError, encode

APPLICATION_FILE_COLUMNS = {
    "topics": {"content_path": None},
    "goals": {"overview_plan_path": "overview.md", "detailed_plan_path": "detailed.md"},
}


def application_name(value: str) -> str:
    """Keep business names legible without allowing path traversal."""
    if (not isinstance(value, str) or not value.strip() or value != value.strip()
            or value in {".", ".."} or any(c in '/\\' or ord(c) < 32 for c in value)
            or len(value.encode("utf-8")) > 230):
        raise ProactiveError("invalid_application_name", "Use a nonempty filename-safe application name.")
    return value


def application_path(storage, table: str, row: dict, column: str, *, db=None) -> Path:
    name = application_name(row["name"] if table == "topics" else row["title"])
    if table == "goals" and row.get("id") is not None:
        def duplicate(journal_db):
            return any(other["id"] < row["id"] and unicodedata.normalize("NFC", other["title"]).casefold()
                       == unicodedata.normalize("NFC", name).casefold()
                       for other in journal_db.all("SELECT id,title FROM goals"))
        if db is None:
            with storage.transaction(write=False) as journal_db:
                repeated = duplicate(journal_db)
        else:
            repeated = duplicate(db)
        if repeated:
            name = f"{name} ({row['id']})"
        else:
            # A repeated title keeps its already assigned directory after an
            # earlier goal is renamed/deleted; readers must retain valid paths.
            previous = row.get("overview_plan_path") or row.get("detailed_plan_path")
            if previous and Path(previous).parent.name == f"{name} ({row['id']})":
                name = f"{name} ({row['id']})"
    filename = APPLICATION_FILE_COLUMNS[table][column]
    relative = Path("topics") / f"{name}.md" if table == "topics" else Path("goals") / name / filename
    return storage.files.checked(storage.root / relative, exists=False)


def check_application_name(db, table: str, row: dict, object_id: int | None = None) -> None:
    field = "name" if table == "topics" else "title"
    name = application_name(row[field])
    if table == "goals":
        return
    key = unicodedata.normalize("NFC", name).casefold()
    for other in db.all(f"SELECT id,{field} FROM {table}"):
        if other["id"] != object_id and unicodedata.normalize("NFC", other[field]).casefold() == key:
            raise ProactiveError("application_name_conflict", "Application names must have distinct file paths.", 409)


def check_application_paths(storage, db, table: str, row: dict) -> None:
    """Reject a literal title that would alias another goal's duplicate-name directory."""
    if table != "goals":
        return
    target = application_path(storage, table, row, "overview_plan_path", db=db).parent
    for other in db.all("SELECT * FROM goals WHERE id<>?", (row["id"],)):
        if application_path(storage, table, other, "overview_plan_path", db=db).parent == target:
            raise ProactiveError("application_name_conflict", "Another goal owns this plan directory.", 409)


def recover_application_moves(storage) -> None:
    """Finish committed changes or restore files whose database edit rolled back."""
    for directory in storage.root.glob("tmp/application-move-*"):
        storage.files.checked(directory, exists=False)
        manifest = storage.files.checked(directory / "manifest.json", exists=False)
        if not manifest.exists():
            directory.rmdir()
            continue
        intent = json.loads(manifest.read_text(encoding="utf-8"))
        table = intent["table"]
        if table not in APPLICATION_FILE_COLUMNS:
            raise ProactiveError("invalid_file_path", "Invalid application move table.", 503)
        with storage.transaction(write=False) as db:
            row = db.one(f"SELECT * FROM {table} WHERE id=?", (storage._id(intent["id"]),))
        if "deleted_content" in intent:
            if table != "topics":
                raise ProactiveError("invalid_file_path", "Invalid topic deletion manifest.", 503)
            staged = storage.files.checked(directory / "deleted.md", exists=False)
            if row is not None and staged.exists():
                source = application_path(storage, table, row, "content_path")
                if intent["deleted_content"] != str(source.relative_to(storage.root)) or source.exists():
                    raise ProactiveError("file_move_conflict", "Cannot restore the original topic file.", 409)
                os.replace(staged, source)
                sync_directory(source.parent)
            staged.unlink(missing_ok=True)
            sync_directory(directory)
            manifest.unlink()
            directory.rmdir()
            continue
        committed = row is not None and all(row[key] == value for key, value in intent["expected"].items())
        for move in reversed(intent["moves"]):
            source = storage.files.checked(storage.root / move["source"], relative=Path(table), exists=False)
            target = storage.files.checked(storage.root / move["target"], relative=Path(table), exists=False)
            if not committed and target.exists():
                if source.exists():
                    raise ProactiveError("file_move_conflict", "Both application move paths exist; files were retained.", 409)
                source.parent.mkdir(parents=True, exist_ok=True)
                os.replace(target, source)
                sync_directory(source.parent)
                sync_directory(target.parent)
            empty = source.parent if committed else target.parent
            if empty != storage.root / table and empty.exists() and not any(empty.iterdir()):
                empty.rmdir()
        shutil.rmtree(directory)


def stage_topic_content_deletion(storage, row: dict) -> None:
    """Hold the topic Markdown until the database settles the deletion."""
    if row["content_path"] is None:
        return
    source = application_path(storage, "topics", row, "content_path")
    if Path(row["content_path"]) != source:
        raise ProactiveError("invalid_file_path", "Content file does not belong to the requested topic.")
    if not source.exists():
        return
    if not source.is_file():
        raise ProactiveError("invalid_file_path", "Topic Markdown is not a file.")
    directory = storage.files.directory(f"tmp/application-move-{uuid.uuid4()}")
    intent = {"table": "topics", "id": row["id"],
              "deleted_content": str(source.relative_to(storage.root))}
    durable_write(directory / "manifest.json", encode(intent).encode("utf-8"))
    storage._local.application_moves = True
    sync_directory(directory.parent)
    os.replace(source, directory / "deleted.md")
    sync_directory(directory)
    sync_directory(source.parent)


def move_application_files(storage, db, table: str, old: dict, values: dict) -> dict:
    """Move files before commit; a durable manifest allows rollback after a crash."""
    field = "name" if table == "topics" else "title"
    check_application_name(db, table, values, old["id"])
    check_application_paths(storage, db, table, {**values, "id": old["id"]})
    moves = []
    result = dict(values)
    for column in APPLICATION_FILE_COLUMNS[table]:
        # Explicit path updates register or invalidate content; they do not
        # request relocation of the previously referenced file.
        if values[column] != old[column]:
            continue
        target = application_path(storage, table, {**values, "id": old["id"]}, column, db=db)
        # An unreferenced ID-directory file may belong to a deleted object.
        # Only a stored reference establishes ownership of a legacy file.
        source = Path(old[column]) if old[column] else application_path(storage, table, old, column, db=db)
        storage.files.checked(source, relative=Path(table), exists=False)
        if source != target and source.exists():
            if target.exists():
                raise ProactiveError("application_name_conflict", "The destination application file already exists.", 409)
            moves.append({"source": str(source.relative_to(storage.root)),
                          "target": str(target.relative_to(storage.root))})
        if old[column] is not None and values[column] == old[column]:
            result[column] = str(target)
    if not moves:
        return result
    directory = storage.files.directory(f"tmp/application-move-{uuid.uuid4()}")
    intent = {"table": table, "id": old["id"], "moves": moves,
              "expected": {field: result[field], **{c: result[c] for c in APPLICATION_FILE_COLUMNS[table]}}}
    durable_write(directory / "manifest.json", encode(intent).encode("utf-8"))
    storage._local.application_moves = True
    for move in moves:
        source, target = storage.root / move["source"], storage.root / move["target"]
        storage.files.directory(str(target.parent.relative_to(storage.root)))
        os.replace(source, target)
        sync_directory(source.parent)
        sync_directory(target.parent)
    return result


def migrate_application_files(storage) -> None:
    """Upgrade ID directories without changing business identities or content."""
    for table in APPLICATION_FILE_COLUMNS:
        with storage.transaction() as db:
            for row in db.all(f"SELECT * FROM {table}"):
                values = move_application_files(storage, db, table, row, row)
                if values != row:
                    storage._write_row(db, table, row["id"], {k: v for k, v in values.items() if k != "id"})