"""Opt-in live regeneration that overwrites only saved Journal goal descriptions."""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from agents import Agent, Runner
from pydantic import BaseModel, ConfigDict

from siada.foundation.constants import SIADA_HOME
from siada.foundation.context import agent_name_scope
from siada.services.proactive.journal_prompts import (
    GOAL_DESCRIPTION_MAX_CHARS,
    goal_description_regeneration_instructions,
)
from siada.services.proactive.production_agent import create_production_context

pytestmark = pytest.mark.e2e


class GoalDescription(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: int
    content: str


class GoalDescriptions(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    goals: list[GoalDescription]


def read_goals(db: sqlite3.Connection) -> list[dict]:
    db.row_factory = sqlite3.Row
    return [dict(row) for row in db.execute("SELECT * FROM goals ORDER BY id")]


def goal_inputs(db: sqlite3.Connection, goals: list[dict]) -> list[dict]:
    return [
        {
            "id": goal["id"],
            "title": goal["title"],
            "content": goal["content"],
            "todos": [dict(row) for row in db.execute(
                """SELECT title, content FROM goal_progress
                   WHERE parent_id=? AND progress_type='todo' ORDER BY id""", (goal["id"],),
            )],
            "source_notes": [dict(row) for row in db.execute(
                """SELECT id, content FROM entries WHERE id IN (
                       SELECT entry_id FROM application_entry_relations
                       WHERE relation_type='source' AND (
                           (application_type='goal' AND application_id=?) OR
                           (application_type='todo' AND application_id IN (
                               SELECT id FROM goal_progress WHERE parent_id=? AND progress_type='todo'
                           ))
                       )
                   ) ORDER BY id""", (goal["id"], goal["id"]),
            )],
        }
        for goal in goals
    ]


def description_only_authorizer(action, table, column, database, trigger):
    if action in {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_TRANSACTION}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_UPDATE and (database, table, column) == ("main", "goals", "content"):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@pytest.mark.asyncio
async def test_regenerate_saved_goal_descriptions(tmp_path: Path):
    """Run explicitly to regenerate and overwrite the local Journal's goal descriptions."""
    database_uri = (SIADA_HOME / "proactive" / "proactive.sqlite3").as_uri()
    with closing(sqlite3.connect(database_uri + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        before = read_goals(db)
        inputs = goal_inputs(db, before)
    assert before, "No saved goals to regenerate."

    name = "JournalGoalDescriptionRegeneration"
    _, run_config, context = create_production_context(name, str(tmp_path))
    agent = Agent(
        name=name, instructions=goal_description_regeneration_instructions(), output_type=GoalDescriptions,
    )
    with agent_name_scope(name):
        async with asyncio.timeout(120):
            result = await Runner.run(agent, json.dumps({"goals": inputs}, ensure_ascii=False),
                                      context=context, run_config=run_config, max_turns=1)
    descriptions = {goal.id: goal.content.strip() for goal in result.final_output.goals}
    assert len(descriptions) == len(result.final_output.goals), "Duplicate goal IDs in model output."
    assert descriptions.keys() == {goal["id"] for goal in before}, "Model output must cover exactly the saved goals."
    for goal_id, content in descriptions.items():
        assert 0 < len(content) <= GOAL_DESCRIPTION_MAX_CHARS, f"Goal {goal_id}: invalid length {len(content)}."

    backup = tmp_path / "previous-goal-descriptions.json"
    backup.write_text(json.dumps(
        [{"id": goal["id"], "content": goal["content"]} for goal in before],
        ensure_ascii=False, indent=2,
    ), encoding="utf-8")

    expected = [goal | {"content": descriptions[goal["id"]]} for goal in before]
    with closing(sqlite3.connect(database_uri + "?mode=rw", uri=True)) as db, db:
        db.set_authorizer(description_only_authorizer)
        db.execute("BEGIN IMMEDIATE")
        current = read_goals(db)
        assert current == before and goal_inputs(db, current) == inputs, "Goal data changed during generation."
        db.executemany("UPDATE goals SET content=? WHERE id=?",
                       [(content, goal_id) for goal_id, content in descriptions.items()])
        assert db.total_changes == len(before)
        assert read_goals(db) == expected

    print(f"Previous goal descriptions: {backup}")
    for old, new in zip(before, expected, strict=True):
        print(json.dumps({
            "id": new["id"], "title": new["title"], "before_chars": len(old["content"]),
            "after_chars": len(new["content"]), "description": new["content"],
        }, ensure_ascii=False))