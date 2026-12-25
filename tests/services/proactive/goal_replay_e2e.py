"""Opt-in live replay of saved Journal notes. Run explicitly with pytest -s."""

import json
import sqlite3
from contextlib import closing
from itertools import batched
from time import perf_counter
from uuid import uuid4

import pytest

from siada.foundation.constants import SIADA_HOME
from siada.services.proactive import production_agent
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.db.journal_db import SQLiteJournalDBService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.production import GoalStrategy, Trigger
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage

pytestmark = pytest.mark.e2e
DEFAULT_BATCH_SIZE = 12


class ReplayStorage(ProactiveStorage):
    """Reuse production transactions with connections to a shared memory store."""

    def __init__(self, data_root):
        super().__init__(data_root)
        self.uri = f"file:goal-replay-{uuid4().hex}?mode=memory&cache=shared"

    def initialize(self):
        self.files.directory("goals")

    def _open_journal_db(self):
        return SQLiteJournalDBService(self.uri, uri=True)


def read_goals_and_todos(db):
    goals = [dict(row) for row in db.execute("SELECT * FROM goals ORDER BY id")]
    todos = [dict(row) for row in db.execute(
        """SELECT p.id, p.parent_id AS goal_id, g.title AS goal_title,
                  p.title, p.content, p.status
           FROM goal_progress p JOIN goals g ON g.id=p.parent_id
           WHERE p.progress_type='todo' ORDER BY p.id"""
    )]
    for todo in todos:
        todo["source_ids"] = [row[0] for row in db.execute(
            """SELECT entry_id FROM application_entry_relations
               WHERE application_type='todo' AND application_id=? AND relation_type='source'
               ORDER BY entry_id""", (todo["id"],)
        )]
    return {"goals": goals, "todos": todos}


def replay_state(storage):
    with closing(sqlite3.connect(storage.uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        return read_goals_and_todos(db)


async def replay_batch(runtime, rows):
    entries = [runtime.storage._decode(row, "entries") for row in rows]
    trigger = Trigger.model_validate({
        "trigger_reason": "record_persisted",
        "trigger_content": {"type": "user_note", "content": entries},
    }).checked()
    task = GoalStrategy().build_task(trigger)
    snapshot = {"entries": entries}
    database = ApplicationDatabase(runtime, task, snapshot)
    task.update(work_dir=str(runtime.storage.root), reference={},
                storage=await runtime.call(database.description))
    validation_errors = []
    try:
        await production_agent.run_production_agent(task, snapshot, database)
    except ProactiveError as exc:
        if exc.code != "application_tag_required":
            raise
        validation_errors.append(exc.code)
    try:
        await runtime.call(database.validate_goal_sources)
    except ProactiveError as exc:
        if exc.code != "missing_todo_source":
            raise
        validation_errors.append(exc.code)
    return {"note_ids": [entry["id"] for entry in entries], "writes": database.result,
            "validation_errors": validation_errors}


@pytest.mark.asyncio
async def test_live_goal_replay(tmp_path, monkeypatch):
    """Compare a fresh replay with saved goals and todos without disk-backed writes."""
    source_path = SIADA_HOME / "proactive" / "proactive.sqlite3"
    storage = ReplayStorage(tmp_path)
    assert not storage.path.exists()
    tools = production_agent.get_production_tools

    def replay_tools(model, database):
        # Historical records are data. The live model can only access the memory store.
        return [tool for tool in tools(model, database)
                if getattr(tool, "name", None) in {"application_database", "application_tags"}]

    monkeypatch.setattr(production_agent, "get_production_tools", replay_tools)
    started = perf_counter()
    with closing(sqlite3.connect(source_path.as_uri() + "?mode=ro", uri=True)) as source, \
            closing(sqlite3.connect(storage.uri, uri=True, isolation_level=None)) as memory:
        memory.execute("PRAGMA foreign_keys=ON")
        source.row_factory = sqlite3.Row
        source.execute("PRAGMA query_only=ON")
        source.execute("BEGIN")
        baseline = read_goals_and_todos(source)
        entries = list(source.execute("SELECT * FROM entries ORDER BY create_time, id"))
        assert entries, "No saved Journal notes to replay."
        source.backup(memory)
        source.rollback()
        memory.executescript("""
            DELETE FROM application_entry_relations WHERE application_type='todo';
            DELETE FROM application_entry_relations;
            DELETE FROM application_tag_relations;
            DELETE FROM goal_progress;
            DELETE FROM goals;
            DELETE FROM reviews;
            DELETE FROM topics;
            DELETE FROM entries;
        """)
        columns = ", ".join(entries[0].keys())
        placeholders = ", ".join("?" for _ in entries[0])
        runtime = ProactiveRunRuntime(storage)
        await runtime.initialize()
        runtime.start()
        batches = []
        try:
            for batch in batched(entries, DEFAULT_BATCH_SIZE):
                memory.executemany(f"INSERT INTO entries ({columns}) VALUES ({placeholders})", batch)
                ids = [row["id"] for row in batch]
                print(f"replaying notes {ids}", flush=True)
                receipt = await replay_batch(runtime, batch)
                batches.append(receipt)
                print(json.dumps({"batch": receipt}, ensure_ascii=False), flush=True)
                current = await runtime.call(replay_state, storage)
                print(f"replayed {len(current['goals'])} goals and {len(current['todos'])} todos so far",
                      flush=True)
            replayed = await runtime.call(replay_state, storage)
        finally:
            await runtime.close()

        source.execute("BEGIN")
        assert read_goals_and_todos(source) == baseline
        assert not storage.path.exists(), "Replay unexpectedly created a disk-backed database."

    for todo in replayed["todos"]:
        todo["matching_saved_ids"] = [
            old["id"] for old in baseline["todos"]
            if set(todo["source_ids"]).intersection(old["source_ids"])
        ]
    print(json.dumps({"notes": len(entries), "elapsed_s": round(perf_counter() - started, 2),
                      "batches": batches, "saved": baseline, "replayed": replayed},
                     ensure_ascii=False), flush=True)