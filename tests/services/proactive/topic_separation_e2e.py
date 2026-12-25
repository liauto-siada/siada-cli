"""Opt-in live topic regression reading selected records from the local journal."""

import asyncio
import json
import re
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from time import perf_counter
from unittest.mock import patch

import pytest

from siada.config import conf_store
from siada.foundation.constants import SIADA_HOME
from siada.services.proactive import work_logging
from siada.services.proactive.business_services.goals import GoalService
from siada.services.proactive.business_services.journal import JournalService
from siada.services.proactive.production import ProductionEngine, TopicStrategy
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.topics import TopicService


DEFAULT_SOURCE_DATABASE = SIADA_HOME / "proactive" / "proactive.sqlite3"
DEFAULT_SOURCE_ENTRY_IDS = tuple(range(1, 11))
DEFAULT_EXPECTED_TOPIC_COUNT = (3, 4)
DEFAULT_RUN_TIMEOUT_SECONDS = 300
pytestmark = pytest.mark.e2e


def load_source_entries() -> list[dict]:
    """Read existing finalized text without copying conversations or topic owners."""
    uri = DEFAULT_SOURCE_DATABASE.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as database:
        database.row_factory = sqlite3.Row
        entries = []
        for entry_id in DEFAULT_SOURCE_ENTRY_IDS:
            row = database.execute(
                """SELECT id,content,tags,occurred_time,important,important_meaning
                   FROM entries WHERE id=?""", (entry_id,),
            ).fetchone()
            if row is None:
                raise ValueError(f"Required source entry {entry_id} is missing.")
            entry = dict(row)
            entry["tags"] = json.loads(entry["tags"])
            entry["important"] = bool(entry["important"])
            entries.append(entry)
    return entries


async def replay_sources(sources: list[dict], *, batch: bool = False) -> dict:
    """Run real topic production; batch mode is opt-in for independent datasets."""
    data_root = Path(tempfile.mkdtemp(prefix="siada-topic-separation-"))
    print(json.dumps({
        "data_root": str(data_root),
        "source_entry_ids": [source["id"] for source in sources],
        "batch": batch,
    }, ensure_ascii=False), flush=True)
    runtime = ProactiveRunRuntime(ProactiveStorage(data_root))
    engine = journal = None
    started = perf_counter()
    runs, source_by_replay = [], {}
    read_section = conf_store.get_conf_section

    def test_config(section, *args, **kwargs):
        config = read_section(section, *args, **kwargs)
        # Use the production no-memory branch to isolate the topic prompt's effect.
        return {**config, "enabled": False} if section == "memory" else config

    with (
        patch.object(conf_store, "get_conf_section", test_config),
        patch.object(work_logging, "_log_directory", lambda: data_root / "work-logs"),
    ):
        try:
            await runtime.initialize()
            journal = JournalService(runtime)
            engine = ProductionEngine(
                runtime, GoalService(runtime.storage, journal),
                agent=run_production_agent, strategies=[TopicStrategy()],
            )
            runtime.start()
            service = TopicService(runtime.storage)
            batches = [sources] if batch else [[source] for source in sources]
            for current_sources in batches:
                entries = []
                for source in current_sources:
                    # Replay finalized text as a raw note; original snapshots remain private.
                    values = {key: value for key, value in source.items() if key != "id"}
                    entry = await runtime.call(runtime.storage.create, "entries", values)
                    source_by_replay[str(entry["id"])] = source
                    entries.append(entry)
                run_ids = await engine.trigger("record_persisted", {
                    "type": "user_note",
                    "content": [{key: entry[key] for key in ("id", "record_type", "content", "tags")}
                                for entry in entries],
                })
                async with asyncio.timeout(DEFAULT_RUN_TIMEOUT_SECONDS):
                    await engine._queue.join()
                run = engine.run(run_ids[0])
                listing = await runtime.call(service.listing)
                row = {
                    "source_entry_ids": [source["id"] for source in current_sources],
                    "replay_entry_ids": [entry["id"] for entry in entries],
                    "run_id": run["run_id"], "status": run["status"],
                    "error": run["error"], "result": run["result"],
                    "topic_count": len(listing["items"]),
                    "topics": [{"id": topic["id"], "name": topic["name"],
                                "entry_count": topic["entryCount"]} for topic in listing["items"]],
                }
                runs.append(row)
                print(json.dumps({"run": row}, ensure_ascii=False), flush=True)
            topics = await runtime.call(service.listing)
            contents = [
                await runtime.call(service.content, topic["id"])
                for topic in topics["items"]
            ]
            result = {
                "data_root": str(data_root), "runs": runs, "topics": contents,
                "source_ids_by_replay": {entry_id: source["id"]
                                         for entry_id, source in source_by_replay.items()},
                "unowned_source_entry_ids": [
                    source["id"] for entry_id, source in source_by_replay.items()
                    if not any(entry_id in topic["sourceIds"] for topic in contents)
                ],
                "elapsed_seconds": round(perf_counter() - started, 3),
            }
            print(json.dumps({"result": result}, ensure_ascii=False), flush=True)
            return result
        finally:
            if engine is not None:
                await engine.close()
            if journal is not None:
                await journal.close()
            await runtime.close()
            # Retain the database, Markdown and transcript for inspecting live output.
            logger = work_logging._work_logger()
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


def validate_topic_content(result: dict) -> None:
    """Check saved content and ownership without imposing dataset-specific clusters."""
    assert all(run["status"] == "succeeded" for run in result["runs"]), result["runs"]
    contents = result["topics"]
    owned_ids = [entry_id for topic in contents for entry_id in topic["sourceIds"]]
    assert len(owned_ids) == len(set(owned_ids))
    assert set(owned_ids) <= set(result["source_ids_by_replay"])
    for topic in contents:
        assert topic["status"] == "ready" and topic["content"] and topic["sourceIds"], topic
        prose = re.sub(r"(?m)^#{1,6} .*$", "", topic["content"])
        prose = re.sub(r"\[[^\]]*\]\(#journal/\d+\)", "", prose)
        assert prose.strip(), "A topic needs meaningful content beyond headings and source links."
        for entry_id in topic["sourceIds"]:
            assert f"#journal/{entry_id}" in topic["content"], topic


async def run_all() -> dict:
    """Replay ten existing notes and observe whether they condense into 3–4 topics."""
    result = await replay_sources(load_source_entries())
    validate_topic_content(result)
    lower, upper = DEFAULT_EXPECTED_TOPIC_COUNT
    assert lower <= len(result["topics"]) <= upper, {
        "expected_topic_count": DEFAULT_EXPECTED_TOPIC_COUNT,
        "actual_topic_count": len(result["topics"]),
    }
    owners = {
        result["source_ids_by_replay"][entry_id]: topic["topic"]["id"]
        for topic in result["topics"] for entry_id in topic["sourceIds"]
    }
    assert owners[8] == owners[9], "The evaluation notes should share a topic."
    assert len({owners[1], owners[8], owners[10]}) == 3, (
        "Notebook optimization, evaluation and project memory must stay separate."
    )
    return result


@pytest.mark.asyncio
async def test_live_ten_records_condense_into_three_or_four_topics():
    await run_all()


if __name__ == "__main__":
    asyncio.run(run_all())