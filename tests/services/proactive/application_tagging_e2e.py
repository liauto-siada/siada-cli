"""Explicit live-model test that retains tags in the running Journal's database.

Run with ``poetry run python -m tests.services.proactive.application_tagging_e2e``.
This module is deliberately outside default test discovery because it calls the
configured model and writes to existing user data. Results are not rolled back.
"""

import asyncio
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from time import perf_counter

import httpx
import pytest

from siada.foundation.ipc_client import DaemonIPCClient
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.journal_prompts import application_tagging_task
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage


DEFAULT_APPLICATION_LIMIT = 10
DEFAULT_HTTP_TIMEOUT_SECONDS = 10
pytestmark = pytest.mark.e2e
APPLICATIONS = {"topic": ("topics", "name"), "goal": ("goals", "title")}


def discover_page() -> dict:
    """Use the owning service's actual data root and dynamically allocated URL."""
    client = DaemonIPCClient(timeout=DEFAULT_HTTP_TIMEOUT_SECONDS)
    try:
        if not client.connect():
            raise RuntimeError("Start the local Siada Journal service before running this test.")
        status = client.proactive_web_status()
    finally:
        client.disconnect()
    if not status or not status.get("http_ready") or not status.get("business_ready"):
        raise RuntimeError(f"The local Journal service is not ready: {status}")
    return status


def read_applications(database_path: Path) -> dict[str, list[dict]]:
    """Read saved objects on a fresh connection without creating an empty database."""
    uri = database_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        return {
            kind: [dict(row) for row in db.execute(
                f"SELECT * FROM {table} ORDER BY updated_at DESC,id DESC LIMIT ?",
                (DEFAULT_APPLICATION_LIMIT,),
            )]
            for kind, (table, _) in APPLICATIONS.items()
        }


def read_saved_tags(database_path: Path, selected: dict[str, list[dict]]) -> list[dict]:
    """Read durable tag identities and links after the agent runtime has closed."""
    uri = database_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.row_factory = sqlite3.Row
        saved = []
        for kind, objects in selected.items():
            table, title_field = APPLICATIONS[kind]
            for application in objects:
                current = db.execute(
                    f"SELECT * FROM {table} WHERE id=?", (application["id"],),
                ).fetchone()
                assert current is not None, (kind, application["id"])
                assert dict(current) == application, (
                    "Tagging must preserve the existing application row.",
                    kind, application["id"],
                )
                tags = [dict(row) for row in db.execute(
                    """SELECT t.id,t.name,r.id AS relation_id
                       FROM tags t JOIN application_tag_relations r ON r.tag_id=t.id
                       WHERE r.application_type=? AND r.application_id=? ORDER BY t.id""",
                    (kind, application["id"]),
                )]
                assert tags, ("The agent did not persist a tag.", kind, application["id"])
                assert all(tag["name"].strip() for tag in tags), tags
                saved.append({
                    "application_type": kind, "id": application["id"],
                    "title": application[title_field], "tags": tags,
                })
        return saved


async def run_all() -> dict:
    """Tag up to ten existing objects of each type with the configured real model."""
    started = perf_counter()
    status = await asyncio.to_thread(discover_page)
    storage = ProactiveStorage(Path(status["data_space"]))
    selected = await asyncio.to_thread(read_applications, storage.path)
    assert all(selected.values()), "This test needs at least one existing topic and goal."
    print(json.dumps({
        "page_url": status["url"], "database_path": str(storage.path),
        "selected_ids": {kind: [row["id"] for row in rows] for kind, rows in selected.items()},
    }, ensure_ascii=False), flush=True)

    runtime = ProactiveRunRuntime(storage)
    runs = []
    try:
        await runtime.initialize()
        runtime.start()
        for kind, applications in selected.items():
            ids = [row["id"] for row in applications]
            task = {
                "strategy": "ApplicationTaggingTest",
                "application_type": kind, "tagging_application_ids": ids,
                "instructions": application_tagging_task(),
                "work_dir": str(storage.root),
            }
            database = ApplicationDatabase(runtime, task, {"entries": []})
            task["storage"] = await runtime.call(database.description)
            run_started = perf_counter()
            result = await run_production_agent(task, {"entries": []}, database)
            result_key = "topicIds" if kind == "topic" else "goalIds"
            assert set(result[result_key]) <= set(ids), result
            assert all(not value for key, value in result.items() if key != result_key), result
            run = {
                "application_type": kind, "selected_ids": ids, "result": result,
                "elapsed_seconds": round(perf_counter() - run_started, 3),
            }
            runs.append(run)
            print(json.dumps({"run": run}, ensure_ascii=False), flush=True)
    finally:
        await runtime.close()

    saved = await asyncio.to_thread(read_saved_tags, storage.path, selected)
    async with httpx.AsyncClient(
        base_url=status["url"], timeout=DEFAULT_HTTP_TIMEOUT_SECONDS, trust_env=False,
    ) as client:
        response = await client.get("/api/topics/navigation")
        response.raise_for_status()
        navigation = response.json()["items"]
    navigation_by_tag = {tag["id"]: tag for tag in navigation}
    for application in saved:
        for tag in application["tags"]:
            assert navigation_by_tag[tag["id"]]["name"] == tag["name"], tag
            if application["application_type"] == "topic":
                assert application["id"] in {
                    topic["id"] for topic in navigation_by_tag[tag["id"]]["topics"]
                }, application
    report = {
        "passed": True, "cases": 1, "runs": runs, "applications": saved,
        "page_url": status["url"].rstrip("/") + "/#topics/tags",
        "database_path": str(storage.path),
        "elapsed_seconds": round(perf_counter() - started, 3),
    }
    print(json.dumps(report, ensure_ascii=False, indent=2), flush=True)
    return report


@pytest.mark.asyncio
async def test_live_existing_topics_and_goals_receive_persistent_tags():
    await run_all()


if __name__ == "__main__":
    asyncio.run(run_all())