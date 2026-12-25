"""Content-free correlation and events for application data production."""

import hashlib
import logging
from typing import TYPE_CHECKING

from siada.foundation.log_context import log_fields
from siada.services.proactive.application_files import APPLICATION_FILE_COLUMNS, application_path
from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.models import encode

if TYPE_CHECKING:
    from siada.services.proactive.storage import ProactiveStorage

logger = logging.getLogger("siada.daemon.proactive.production")


def production_event(event: str, run: dict | None = None, *, level: int = logging.INFO,
                     task: dict | None = None, **details) -> None:
    """Log identifiers and counts only; never pass note bodies or model proposals."""
    run = run or {}
    inputs = run.get("input", {})
    task = task if task is not None else inputs.get("task", inputs)
    fields = {
        "run_id": run.get("run_id", log_fields()["agentRunId"]),
        "request_id": run.get("request_id", log_fields()["requestId"]),
        "strategy": task.get("strategy"),
        "trigger_reason": task.get("trigger_reason"),
        "entry_ids": [note["id"] for note in task.get("trigger_content", {}).get("content", [])],
        "attempt": inputs.get("attempts"),
        **details,
    }
    extra = log_fields()
    extra.update(requestId=fields["request_id"], agentRunId=fields["run_id"])
    if fields["strategy"]:
        extra["agent"] = "ApplicationDataUpdate"
    logger.log(level, "[production] event=%s %s", event,
               " ".join(f"{key}={encode(value)}" for key, value in fields.items()), extra=extra)


def application_file_snapshot(storage: "ProactiveStorage", application_type: str) -> dict:
    """Hash registered and prospective application files without retaining their text."""
    table = {"topic": "topics", "goal": "goals"}.get(application_type)
    if table is None:
        return {}
    files = {}
    with storage.read_files(), storage.transaction(write=False) as db:
        if isinstance(db, CloudJournalDBService) and table == "topics":
            return files
        for row in db.all(f"SELECT * FROM {table}"):
            for column in APPLICATION_FILE_COLUMNS[table]:
                paths = {application_path(storage, table, row, column, db=db)}
                if row.get(column):
                    paths.add(storage.files.checked(row[column], exists=False))
                for path in paths:
                    digest = None
                    if path.is_file():
                        hasher = hashlib.sha256()
                        with path.open("rb") as source:
                            for chunk in iter(lambda: source.read(65536), b""):
                                hasher.update(chunk)
                        digest = hasher.hexdigest()
                    files[str(path)] = {"application_type": application_type,
                                        "application_id": row["id"], "field": column, "digest": digest}
    return files


def application_file_changes(before: dict, after: dict) -> list[dict]:
    """Report actual creates, updates and deletes, including moves as delete/create."""
    changes = []
    for path in sorted(before.keys() | after.keys()):
        previous, current = before.get(path, {}), after.get(path, {})
        if previous.get("digest") == current.get("digest"):
            continue
        metadata = current or previous
        changes.append({key: metadata[key] for key in ("application_type", "application_id", "field")}
                       | {"path": path, "change": "created" if previous.get("digest") is None else
                          "deleted" if current.get("digest") is None else "updated"})
    return changes


def production_result(result: dict, file_changes: list[dict] | None = None) -> dict:
    """Describe committed products without serializing a recording's full result."""
    ids = {key: list(result[key]) for key in ("topicIds", "goalIds", "reviewIds", "progressIds", "relationIds")
           if key in result}
    for change in file_changes or []:
        key = {"topic": "topicIds", "goal": "goalIds"}[change["application_type"]]
        values = ids.setdefault(key, [])
        if change["application_id"] not in values:
            values.append(change["application_id"])
    return {"product_ids": ids, "product_count": sum(len(value) for value in ids.values()),
            "outcome": "saved" if any(ids.values()) else "empty",
            **({"file_changes": file_changes, "file_change_count": len(file_changes)}
               if file_changes is not None else {})}