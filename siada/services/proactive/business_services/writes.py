"""Write business rows through the active journal database."""

from collections.abc import Mapping

from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalDBService, WriteResult
from siada.services.proactive.models import ProactiveError

LOCAL_COLUMNS = {
    "goals": {"overview_plan_path", "detailed_plan_path"},
    "goal_progress": {"estimated_hours"},
}
CLOUD_COLLABORATION_COLUMNS = {
    "goals": ("source_type", "collaborator", "collaboration_source_id"),
    "goal_progress": ("source_type", "collaborator", "collaboration_source_id", "collaboration_status"),
}
CLOUD_INSERT_ONLY_COLUMNS = {
    "goals": {"created_at"},
    "topics": {"create_time"},
    "goal_progress": {"created_at", "progress_type"},
    "reviews": {"review_type", "start_date", "end_date", "create_time"},
}


def insert_business_row(db: JournalDBService, table: str, values: Mapping) -> int:
    fields = values
    if isinstance(db, CloudJournalDBService):
        fields = {key: value for key, value in values.items() if key not in LOCAL_COLUMNS.get(table, ())}
    result = db.write(
        f"INSERT INTO {table} ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) RETURNING id",
        tuple(fields.values()), returning="id",
    )
    return result["id"]


def update_business_row(db: JournalDBService, table: str, object_id: int, values: Mapping) -> None:
    fields = values
    predicate = "id=?"
    target = (object_id,)
    if isinstance(db, CloudJournalDBService):
        excluded = LOCAL_COLUMNS.get(table, set()) | CLOUD_INSERT_ONLY_COLUMNS.get(table, set())
        fields = {key: value for key, value in values.items() if key not in excluded}
        if "row_version" in fields:
            predicate += " AND row_version=?"
            target = (object_id, fields["row_version"] - 1)
    if not fields:
        return
    result: WriteResult = db.write(
        f"UPDATE {table} SET {','.join(f'{key}=?' for key in fields)} WHERE {predicate}",
        (*fields.values(), *target),
    )
    if len(target) > 1 and result["affectedRows"] == 0:
        raise ProactiveError("version_conflict", "The object was edited; reload before submitting.", 409)


def clear_goal_plan_references(db: JournalDBService, goal_id: int) -> None:
    if not isinstance(db, CloudJournalDBService):
        db.write("UPDATE goals SET overview_plan_path=NULL,detailed_plan_path=NULL WHERE id=?", (goal_id,))