"""Type-level status follows real scheduling and HTTP without persistent task state."""

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive import production
from siada.services.proactive.business_services import production as generation
from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.production import Note
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.test_production import content, ready, settled
from tests.services.proactive.test_reviews import ready as review_ready, saved
from tests.services.proactive.test_review_summaries import summarize, write_generated_review


@pytest_asyncio.fixture
async def services(tmp_path):
    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    service.runtime.start()
    service.production.agent = AsyncMock()
    app = FastAPI()
    service.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                     base_url="http://local") as client:
            yield service, client
    finally:
        await service.close()


def status(engine):
    return {kind: value["generating"] for kind, value in engine.generation_status().items()}


async def entry_status(client, entry_id):
    response = await client.get(f"/api/entries/{entry_id}")
    assert response.status_code == 200
    return response.json()["application_generation_status"]


@pytest.mark.asyncio
async def test_status_endpoint_checks_notes_outside_requested_ids(services):
    service, client = services
    entry = service.runtime.storage.create("entries", {"content": "A visible note"})
    other = service.runtime.storage.create("entries", {"content": "An off-page note"})
    with service.runtime.storage.transaction() as db:
        db.write("UPDATE entries SET application_generation_status='completed' WHERE id=?", (entry["id"],))
    path = "/api/entries/generation-status"

    assert (await client.get(path)).json() == {"entries": {}, "unfinished": True}
    response = await client.get(path, params=[("entry_id", entry["id"]), ("entry_id", 1000)])
    assert response.json() == {"entries": {str(entry["id"]): "completed"}, "unfinished": True}
    response = await client.get(path, params=[
        ("entry_id", entry["id"]), ("entry_id", other["id"]),
        ("pending_entry_id", entry["id"]), ("pending_entry_id", other["id"]),
        ("pending_entry_id", 1000),
    ])
    assert response.json() == {
        "entries": {str(entry["id"]): "completed", str(other["id"]): "pending"},
        "unfinished": True,
        "application_references": {str(entry["id"]): []},
    }
    with service.runtime.storage.transaction() as db:
        db.write("UPDATE entries SET application_generation_status='completed' WHERE id=?", (other["id"],))
    assert (await client.get(path)).json() == {"entries": {}, "unfinished": False}


def test_cloud_generation_status_uses_only_the_needed_reads(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    storage.initialize()
    calls = []
    status = "generating"

    def request(method, path, body):
        assert (method, path) == ("POST", "/execute")
        calls.append(body)
        sql = body["sql"]
        if "FROM application_entry_relations" in sql:
            assert body["params"][:1] == [5]
            return {"rows": [{"entry_id": 5, "application_type": "topic", "application_id": 2}]}
        if "FROM topics" in sql:
            return {"rows": [{"id": 2, "name": "Reading", "has_interactive_page": False}]}
        if body["resultMode"] == "all":
            return {"rows": [{"id": 5, "application_generation_status": status}]}
        return {"value": 7}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    assert generation.generation_statuses(storage, [5]) == {"entries": {5: "generating"}, "unfinished": True}
    assert [call["resultMode"] for call in calls] == ["all"]
    status = "completed"
    assert generation.generation_statuses(storage, [5]) == {"entries": {5: "completed"}, "unfinished": True}
    assert [call["resultMode"] for call in calls] == ["all", "all", "scalar"]
    assert calls[-1]["sql"].endswith("LIMIT 1")
    calls.clear()
    assert generation.generation_statuses(storage, [5], pending_entry_ids=[5]) == {
        "entries": {5: "completed"}, "unfinished": True,
        "application_references": {
            5: [{"application_type": "topic", "application_id": 2, "title": "Reading", "indirect": False}],
        },
    }
    assert [call["resultMode"] for call in calls] == ["all", "scalar", "all", "all"]


def stored_statuses(storage, entry_ids):
    with storage.transaction(write=False) as db:
        return {entry_id: db.scalar(
            "SELECT application_generation_status FROM entries WHERE id=?", (entry_id,),
        ) for entry_id in entry_ids}


@pytest.mark.asyncio
async def test_startup_recovers_new_notes_and_expired_claims(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    clock = 1_000_000
    monkeypatch.setattr(generation, "_generation_clock", lambda: clock)
    mobile = storage.create("entries", {
        "content": "Saved while the PC was offline", "create_time": "2026-12-11 10:00:00",
    })
    interrupted = storage.create("entries", {
        "content": "Interrupted production", "create_time": "2026-12-11 09:00:00",
    })
    done = storage.create("entries", {"content": "Already finished"})
    interrupted_note = Note.model_validate(interrupted).model_dump()
    lease = generation.claim_generation(storage, interrupted_note)
    assert lease is not None
    assert generation.claim_generation(ProactiveStorage(tmp_path), interrupted_note) is None
    done_note = Note.model_validate(done).model_dump()
    done_lease = generation.claim_generation(storage, done_note)
    assert done_lease is not None
    generation.finish_generation(storage, done_note, done_lease, completed=True)
    clock = lease + 1

    monkeypatch.setattr(production, "GENERATION_SCAN_SECONDS", 0.01)
    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def agent(task, snapshot, database):
        entry_id = task["trigger_content"]["content"][0]["id"]
        calls.append((entry_id, task["application_type"]))
        if entry_id == mobile["id"] and task["application_type"] == "goal":
            entered.set()
            await release.wait()

    service.production.agent = agent
    service.start()
    try:
        await asyncio.wait_for(entered.wait(), timeout=3)
        assert stored_statuses(storage, [mobile["id"], interrupted["id"]]) == {
            mobile["id"]: "generating", interrupted["id"]: "generating",
        }
        release.set()
        online = storage.create("entries", {"content": "Saved from another device after startup"})
        entry_ids = [mobile["id"], interrupted["id"], done["id"], online["id"]]
        async with asyncio.timeout(3):
            while set(stored_statuses(storage, entry_ids).values()) != {"completed"}:
                await asyncio.sleep(0.01)
        assert calls == [
            (mobile["id"], "goal"), (mobile["id"], "topic"),
            (interrupted["id"], "goal"), (interrupted["id"], "topic"),
            (online["id"], "goal"), (online["id"], "topic"),
        ]
    finally:
        await service.close()


def test_pending_generation_paginates_newest_first_with_same_second_entries(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    older_time = "2026-12-11 09:00:00"
    newer_time = "2026-12-11 10:00:00"
    first = storage.create("entries", {"content": "First newer note", "create_time": newer_time})
    older = storage.create("entries", {"content": "Older note", "create_time": older_time})
    second = storage.create("entries", {"content": "Second newer note", "create_time": newer_time})

    page = generation.pending_generation(storage, limit=1)
    assert [entry["id"] for entry in page] == [second["id"]]
    cursor = (page[-1]["create_time"], page[-1]["id"])
    page = generation.pending_generation(storage, cursor, limit=2)
    assert [entry["id"] for entry in page] == [first["id"], older["id"]]


@pytest.mark.asyncio
async def test_recovery_waits_to_query_until_the_active_task_finishes(services, monkeypatch):
    service, _ = services
    engine = service.production
    entered, release, waiting = asyncio.Event(), asyncio.Event(), asyncio.Event()
    join_queue = engine._queue.join
    query = []

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            entered.set()
            await release.wait()

    async def join():
        waiting.set()
        await join_queue()

    def pending(storage, before):
        query.append(before)
        return generation.pending_generation(storage, before)

    engine.agent = agent
    await engine.trigger("record_persisted", content([ready(engine, "PC note")]))
    await asyncio.wait_for(entered.wait(), timeout=3)
    assert engine._queue.empty()
    monkeypatch.setattr(engine._queue, "join", join)
    monkeypatch.setattr(production, "pending_generation", pending)
    pending_note = engine.storage.create("entries", {"content": "Mobile note"})
    engine.start(recover_pending=True)
    await asyncio.wait_for(waiting.wait(), timeout=3)
    assert query == []
    release.set()
    async with asyncio.timeout(3):
        while stored_statuses(engine.storage, [pending_note["id"]])[pending_note["id"]] != "completed":
            await asyncio.sleep(0.01)
    assert query[0] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "interrupted"])
async def test_automatic_status_tracks_queue_terminal_states_and_retry(services, outcome):
    service, client = services
    engine = service.production
    entered, release = asyncio.Event(), asyncio.Event()
    should_fail = outcome == "failed"

    async def agent(task, snapshot, database):
        if task["application_type"] == "topic":
            entered.set()
            await release.wait()
            if should_fail:
                raise ProactiveError("synthetic_failure", "Synthetic failure.")

    engine.agent = agent
    assert status(engine) == {"topic": False, "goal": False, "review": False}
    entry = ready(engine, "Synthetic note")
    assert await entry_status(client, entry["id"]) == "pending"
    ids = await engine.trigger("record_persisted", content([entry]))
    await asyncio.wait_for(entered.wait(), 3)
    assert status(engine) == {"topic": True, "goal": False, "review": False}
    assert await entry_status(client, entry["id"]) == "generating"
    # A repeated trigger shares the existing tasks.
    assert await engine.trigger("record_persisted",
                                engine.run(ids[0])["input"]["task"]["trigger_content"]) == ids
    if outcome == "interrupted":
        await engine.close()
    else:
        release.set()
        runs = await settled(engine, ids)
        assert runs[1]["status"] == outcome
    await asyncio.wait_for(engine._queue.join(), timeout=3)
    assert await entry_status(client, entry["id"]) == ("completed" if outcome == "succeeded" else "pending")
    assert status(engine) == {"topic": False, "goal": False, "review": False}
    if outcome == "failed":
        should_fail = False
        entered.clear()
        release.clear()
        await engine.retry(ids[1])
        await asyncio.wait_for(entered.wait(), 3)
        assert status(engine) == {"topic": True, "goal": False, "review": False}
        release.set()
        await settled(engine, [ids[1]])
        await asyncio.wait_for(engine._queue.join(), timeout=3)
        assert await entry_status(client, entry["id"]) == "completed"
        assert not any(status(engine).values())


@pytest.mark.asyncio
async def test_one_finished_task_does_not_hide_another_queued_task(services):
    service, _ = services
    engine = service.production
    entered = [asyncio.Event(), asyncio.Event()]
    release = [asyncio.Event(), asyncio.Event()]
    calls = 0

    async def agent(task, snapshot, database):
        nonlocal calls
        if task["application_type"] == "topic":
            index = calls
            calls += 1
            entered[index].set()
            await release[index].wait()

    engine.agent = agent
    first = await engine.trigger("record_persisted", content([ready(engine, "First note")]))
    await asyncio.wait_for(entered[0].wait(), 3)
    second = await engine.trigger("record_persisted", content([ready(engine, "Second note")]))
    release[0].set()
    await asyncio.wait_for(entered[1].wait(), 3)
    assert engine.run(first[1])["status"] == "succeeded"
    assert status(engine) == {"topic": True, "goal": False, "review": False}
    release[1].set()
    await settled(engine, first + second)
    assert not any(status(engine).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["weekly", "monthly"])
@pytest.mark.parametrize("outcome", ["succeeded", "failed", "interrupted"])
async def test_manual_summary_is_included_and_removed_on_every_exit(services, kind, outcome):
    service, client = services
    store = service.runtime.storage
    saved(store, review_ready(store))
    if kind == "monthly":
        summarize(store, "weekly", "2026-10-20", ["2026-10-20"], "# Synthetic week")
    entered, release = asyncio.Event(), asyncio.Event()

    async def model(task, snapshot, database):
        entered.set()
        await release.wait()
        if outcome == "failed":
            raise RuntimeError("Synthetic model failure")
        await write_generated_review(database, snapshot, "# Synthetic summary")

    service.production.agent = model
    task = asyncio.create_task(client.post("/api/reviews/generate", json={
        "review_type": kind, "date": "2026-10-20",
        "source_dates": ["2026-10-20" if kind == "weekly" else "2026-10-19"],
    }))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        assert status(service.production) == {"topic": False, "goal": False, "review": True}
        if outcome == "interrupted":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert status(service.production)["review"]
            release.set()
            await asyncio.wait_for(service.production._queue.join(), 3)
        else:
            release.set()
            response = await task
            assert response.status_code == (200 if outcome == "succeeded" else 502)
        assert not any(status(service.production).values())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_restart_has_no_stale_activity(services, tmp_path):
    service, _ = services
    engine = service.production
    entered = asyncio.Event()

    async def agent(task, snapshot, database):
        entered.set()
        await asyncio.Event().wait()

    engine.agent = agent
    await engine.trigger("record_persisted", content([ready(engine, "Interrupted note")]))
    await asyncio.wait_for(entered.wait(), 3)
    assert any(status(engine).values())
    await service.close()
    restarted = ProactiveWebServices(tmp_path)
    await restarted.initialize()
    try:
        assert restarted.production.generation_status() == {
            kind: {"generating": False} for kind in ("topic", "goal", "review")}
    finally:
        await restarted.close()