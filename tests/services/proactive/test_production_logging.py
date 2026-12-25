"""Verify production receipts and correlation through real storage and file logging."""

import asyncio
import logging
from datetime import datetime, timedelta

import pytest

from siada.foundation import logging as foundation_logging
from siada.foundation.log_context import log_fields, log_scope
from siada.services.proactive.business_services.journal import CreateNote
from siada.services.proactive.models import encode
from tests.services.proactive.test_production import engine, ready, content, settled
from tests.services.proactive.production_helpers import save_topic, save_review


@pytest.fixture
def production_logs(tmp_path, monkeypatch):
    # Use the same rotating handler and formatter as the daemon, isolated from user logs.
    monkeypatch.setattr(foundation_logging, "log_dir", str(tmp_path))
    handler = foundation_logging.get_named_file_handler("siada_daemon.log")
    records = []

    class Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    capture = Capture()
    logger = logging.getLogger("siada.daemon")
    monkeypatch.setattr(logger, "level", logging.INFO)
    logger.addHandler(handler)
    logger.addHandler(capture)
    try:
        yield records, tmp_path / "siada_daemon.log"
    finally:
        logger.removeHandler(capture)
        logger.removeHandler(handler)
        handler.close()


def events(records, event, run_id=None):
    return [r for r in records if r.getMessage().startswith(f"[production] event={event} ")
            and (run_id is None or f'run_id="{run_id}"' in r.getMessage())]


@pytest.mark.asyncio
@pytest.mark.parametrize("application_type", ["topic", "goal"])
async def test_file_only_update_reports_application_id_and_backfills_topic_source(
    engine, production_logs, application_type,
):
    from tests.services.proactive.production_helpers import write_native_file

    records, path = production_logs
    entry = ready(engine, "Synthetic source")
    table = "topics" if application_type == "topic" else "goals"
    values = {"name": "Synthetic topic"} if table == "topics" else {"title": "Synthetic goal"}
    row = engine.storage.create(table, values)
    column = "content_path" if table == "topics" else "overview_plan_path"
    target = (engine.storage.root / "topics/Synthetic topic.md" if table == "topics" else
              engine.storage.root / "goals/Synthetic goal/overview.md")
    write_native_file(engine.storage.root, target, "# Original")
    engine.storage.update(table, row["id"], {column: str(target)},
                          expected_row_version=row.get("row_version"))

    async def agent(task, snapshot, database):
        if task["application_type"] == application_type:
            write_native_file(engine.storage.root, target, "# Synthetic private updated text")

    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    run = next(r for r in runs if r["input"]["task"]["application_type"] == application_type)
    assert run["status"] == "succeeded"
    assert run["result"][f"{application_type}Ids"] == []
    if application_type == "topic":
        relation, = engine.storage.list("application_entry_relations")
        assert (relation["application_id"], relation["entry_id"]) == (row["id"], entry["id"])
        assert run["result"]["relationIds"] == [relation["id"]]
    else:
        assert not any(run["result"].values())
    committed = events(records, "strategy_committed", run["run_id"])[0].getMessage()
    assert f'"{application_type}Ids":[{row["id"]}]' in committed
    assert 'outcome="saved"' in committed and "file_change_count=1" in committed
    assert '"change":"updated"' in committed and f'"field":"{column}"' in committed
    assert str(target) in committed
    assert "Synthetic private updated text" not in path.read_text()


@pytest.mark.asyncio
async def test_unchanged_native_file_write_is_not_reported_as_update(engine, production_logs):
    from tests.services.proactive.production_helpers import write_native_file

    records, _ = production_logs
    entry = ready(engine, "Synthetic source")
    topic = engine.storage.create("topics", {"name": "Unchanged"})
    target = engine.storage.root / "topics/Unchanged.md"
    write_native_file(engine.storage.root, target, "# Same")
    engine.storage.update("topics", topic["id"], {"content_path": str(target)})

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            write_native_file(engine.storage.root, target, "# Same")

    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    run = next(r for r in runs if r["input"]["task"]["application_type"] == "topic")
    committed = events(records, "strategy_committed", run["run_id"])[0].getMessage()
    assert "file_change_count=0" in committed and 'outcome="empty"' in committed
    assert '"topicIds":[]' in committed
    assert not engine.storage.list("application_entry_relations")


@pytest.mark.asyncio
async def test_failed_agent_reports_partial_file_changes_without_success_event(engine, production_logs):
    from tests.services.proactive.production_helpers import write_native_file

    records, _ = production_logs
    entry = ready(engine, "Synthetic source")
    target = engine.storage.root / "topics/Partial.md"
    engine.storage.create("topics", {"name": "Partial"})

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            write_native_file(engine.storage.root, target, "# Partial")
            raise RuntimeError("synthetic failure after file write")

    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    run = next(r for r in runs if r["input"]["task"]["application_type"] == "topic")
    assert run["status"] == "failed"
    failure = events(records, "run_failed", run["run_id"])[0].getMessage()
    assert '"change":"created"' in failure and str(target) in failure
    assert not events(records, "strategy_committed", run["run_id"])


@pytest.mark.asyncio
async def test_saved_note_logs_complete_dispatch_and_products_once(engine, production_logs):
    records, path = production_logs
    private_text = "Synthetic confidential journal body"

    async def model(phase, messages, current_time):
        return {"needsQuestion": False} if phase == "deciding" else {"occurred_time": None}

    async def agent(task, snapshot, read):
        return await save_topic(read, snapshot["entries"]) if task["strategy"] == "TopicStrategy" else {}

    journal = engine.goals.journal
    journal.model, engine.agent = model, agent
    receipt = await journal.create(CreateNote(requestId="logging-note", content=private_text))
    await settled(engine, [receipt["runId"]])
    async with asyncio.timeout(5):
        while not engine._runs:
            await asyncio.sleep(0.01)
    runs = await settled(engine, list(engine._runs))
    assert all(run["status"] == "succeeded" for run in runs)
    assert len(events(records, "record_saved", receipt["runId"])) == 1
    assert len(events(records, "record_available", receipt["runId"])) == 1
    assert len(events(records, "dispatch_committed", receipt["runId"])) == 1
    for run in runs:
        assert len(events(records, "strategy_committed", run["run_id"])) == 1
    topic = next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")
    goal = next(r for r in runs if r["input"]["task"]["strategy"] == "GoalStrategy")
    assert len(runs) == 2
    topic_commit = events(records, "strategy_committed", topic["run_id"])[0]
    assert 'outcome="saved"' in topic_commit.getMessage()
    assert '"topicIds":[1]' in topic_commit.getMessage()
    assert 'outcome="empty"' in events(records, "strategy_committed", goal["run_id"])[0].getMessage()
    text = path.read_text()
    assert f"requestId={topic['request_id']}" in text
    assert f"agentRunId={topic['run_id']}" in text
    assert private_text not in text
    available = events(records, "record_available", receipt["runId"])[0]
    dispatched = events(records, "dispatch_committed", receipt["runId"])[0]
    assert records.index(available) < records.index(dispatched) < records.index(topic_commit)


@pytest.mark.asyncio
async def test_failed_commit_never_logs_saved_products(engine, production_logs, monkeypatch):
    records, _ = production_logs
    entry = ready(engine, "Synthetic publication source")
    original = engine.storage._commit

    def fail(db):
        if db.execute("SELECT 1 FROM topics WHERE content_path IS NOT NULL").fetchone():
            raise OSError("synthetic commit failure")
        original(db)

    async def agent(task, snapshot, read):
        return await save_topic(read, [entry]) if task["strategy"] == "TopicStrategy" else {}

    monkeypatch.setattr(engine.storage, "_commit", fail)
    engine.agent = agent
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    run = next(r for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")
    assert run["status"] == "failed" and engine.storage.list("topics")[0]["content_path"] is None
    assert run["result"]["topicIds"] == [1]
    assert not events(records, "strategy_committed", run["run_id"])
    failure = events(records, "run_failed", run["run_id"])[-1].getMessage()
    assert 'phase="agent"' in failure and "retry_eligible=false" in failure


@pytest.mark.asyncio
async def test_retries_log_attempts_deduplication_and_exhaustion(engine, production_logs):
    records, _ = production_logs
    entry = ready(engine, "Synthetic retry source")

    async def agent(task, snapshot, read):
        if task["strategy"] == "TopicStrategy":
            raise RuntimeError("synthetic model failure")
        return {}

    engine.agent = agent
    ids = await engine.trigger("record_persisted", content([entry]))
    runs = await settled(engine, ids)
    run_id = next(r["run_id"] for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")
    assert [f"attempt={i}" in r.getMessage() for i, r in enumerate(
        events(records, "strategy_started", run_id), 1)] == [True, True, True]
    failure = events(records, "run_failed", run_id)[-1].getMessage()
    assert 'phase="agent"' in failure and "retry_exhausted=true" in failure
    assert len(events(records, "retry_queued", run_id)) == 2
    assert len(events(records, "retry_queued", run_id)) == 2
    assert await engine.trigger("record_persisted", content([entry])) == ids
    assert 'queue_status="existing"' in events(records, "strategy_matched", run_id)[-1].getMessage()


@pytest.mark.asyncio
async def test_engine_shutdown_cancels_work_and_preserves_log_context(engine, production_logs):
    records, _ = production_logs
    entry = ready(engine, "Synthetic concurrent source")
    started = asyncio.Event()
    observed = {}
    before = log_fields()

    async def agent(task, snapshot, read):
        observed[task["strategy"]] = log_fields()
        if task["strategy"] == "TopicStrategy":
            started.set()
            await asyncio.Event().wait()
        return {}

    engine.agent = agent
    ids = await engine.trigger("record_persisted", content([entry]))
    await asyncio.wait_for(started.wait(), 5)
    runs = [engine.run(run_id) for run_id in ids]
    topic_id = next(r["run_id"] for r in runs if r["input"]["task"]["strategy"] == "TopicStrategy")
    await engine.close()
    async with asyncio.timeout(5):
        while not events(records, "run_stopped", topic_id):
            await asyncio.sleep(0.01)
    for run in runs:
        strategy = run["input"]["task"]["strategy"]
        if strategy in observed:
            assert observed[strategy]["agentRunId"] == run["run_id"]
            assert observed[strategy]["requestId"] == run["request_id"]
    assert log_fields() == before
    assert not events(records, "strategy_committed", topic_id)
    assert engine.run(topic_id)["status"] == "interrupted"


@pytest.mark.asyncio
async def test_stale_trigger_has_no_dispatch_receipt(engine, production_logs):
    records, _ = production_logs
    entry = ready(engine, "Synthetic dispatch source")
    engine.storage.update("entries", entry["id"], {"content": "Edited before dispatch"})
    from siada.services.proactive.models import ProactiveError
    with pytest.raises(ProactiveError, match="触发记录已更新"):
        await engine.trigger("record_persisted", content([entry]))
    assert not events(records, "strategy_matched")
    assert not events(records, "dispatch_committed")
    assert not events(records, "strategy_committed")


@pytest.mark.asyncio
async def test_review_database_update_logs_period_and_committed_id(engine, production_logs):
    from siada.services.proactive.reviews import DailyReviewGenerate
    from tests.services.proactive.test_reviews import ready as review_ready, prose

    records, _ = production_logs
    day = (datetime.now() - timedelta(days=1)).date().isoformat()
    entry = review_ready(engine.storage, text="Synthetic review source", day=day)
    calls = 0

    async def agent(task, snapshot, read):
        nonlocal calls
        if task["strategy"] != "ReviewStrategy":
            return {}
        calls += 1
        return await save_review(read, snapshot, prose(entry))

    engine.agent = agent
    receipt = await engine.submit_review(DailyReviewGenerate(date=day))
    review, = await settled(engine, [receipt["run_id"]])
    assert review["status"] == "succeeded" and calls == 1
    committed = events(records, "strategy_committed", review["run_id"])[0].getMessage()
    assert "agent_calls=1" in committed and '"reviewIds":[1]' in committed
    assert f'"start_date":"{day}"' in committed


@pytest.mark.asyncio
async def test_sdk_invocation_is_logged_with_task_correlation(tmp_path, production_logs, monkeypatch):
    from tests.services.proactive.test_production_agent import DatabaseModel, Provider
    from siada.services.proactive.application_database import ApplicationDatabase
    from siada.services.proactive.runtime import ProactiveRunRuntime
    from siada.services.proactive.storage import ProactiveStorage
    from siada.provider import provider_factory
    from siada.services.proactive import production_references
    from siada.services.proactive.production_agent import run_production_agent

    records, path = production_logs
    monkeypatch.setattr(provider_factory, "get_provider", lambda name: Provider(DatabaseModel()))

    async def references(profile_reader=None):
        return {}

    monkeypatch.setattr(production_references, "production_references", references)
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    database = ApplicationDatabase(runtime, {}, {})
    try:
        with log_scope(request_id="sdk-request", agent_run_id="sdk-run"):
            result = await run_production_agent(
                {"work_dir": str(runtime.storage.root), "strategy": "TopicStrategy",
                 "storage": await runtime.call(database.description)}, {"entries": []}, database)
            assert result["topicIds"] == [1]
    finally:
        await runtime.close()
    assert len(events(records, "model_run_started", "sdk-run")) == 1
    completed = events(records, "model_run_completed", "sdk-run")[0].getMessage()
    assert "database_updated=true" in completed and "duration_seconds=" in completed
    assert "requestId=sdk-request" in path.read_text()