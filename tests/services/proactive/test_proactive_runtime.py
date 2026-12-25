"""Exercise loop-owned background execution with real storage and fake model work."""

import asyncio
import threading

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from siada.agent_hub.proactive.web.runtime import ProactiveWebRuntime
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config.config_loader import ClientConfig
from siada.provider.provider_factory import get_provider, provider_runtime, provider_map
from siada.services.proactive.db.journal_db import CloudJournalDBService, SQLiteJournalDBService
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.runtime import ProactiveRunRuntime, RunOutput
from siada.services.proactive.storage import ProactiveStorage


async def until(function, predicate, timeout=3):
    async with asyncio.timeout(timeout):
        while True:
            result = await function()
            if predicate(result):
                return result
            await asyncio.sleep(0.01)


@pytest_asyncio.fixture
async def runtime(tmp_path):
    owner = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await owner.initialize()
    owner.start()
    try:
        yield owner
    finally:
        await owner.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("enable_cloud", [False, True], ids=["sqlite", "cloud"])
async def test_goal_http_read_finishes_while_topic_navigation_is_blocked(tmp_path, monkeypatch, enable_cloud):
    services = ProactiveWebServices(tmp_path, enable_cloud=enable_cloud)
    loop = asyncio.get_running_loop()
    navigation_started = asyncio.Event()
    release_navigation = threading.Event()
    sqlite_all = SQLiteJournalDBService.all

    def pause_navigation(sql):
        if "AS topic_updated_at" in sql:
            loop.call_soon_threadsafe(navigation_started.set)
            assert release_navigation.wait(timeout=10)

    def sqlite_read(db, sql, *args, **kwargs):
        pause_navigation(sql)
        return sqlite_all(db, sql, *args, **kwargs)

    def cloud_read(db, method, path, body):
        assert method == "POST" and path == "/execute"
        pause_navigation(body["sql"])
        if body["resultMode"] == "scalar":
            return {"value": 0}
        assert body["resultMode"] == "all"
        return {"rows": []}

    monkeypatch.setattr(SQLiteJournalDBService, "all", sqlite_read)
    monkeypatch.setattr(CloudJournalDBService, "_send", cloud_read)
    await services.initialize()
    services.runtime.start()
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            navigation = asyncio.create_task(client.get("/api/topics/navigation"))
            try:
                await asyncio.wait_for(navigation_started.wait(), timeout=3)
                goals = await asyncio.wait_for(client.get("/api/goals?offset=0&limit=20"), timeout=3)
                assert goals.status_code == 200
                assert goals.json()["items"] == []
                assert not navigation.done()
            finally:
                release_navigation.set()
                assert (await navigation).status_code == 200
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_cloud_read_does_not_join_write_executor_or_wait_for_write_lock(tmp_path):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    owner = ProactiveRunRuntime(storage)
    loop = asyncio.get_running_loop()
    write_started = asyncio.Event()
    release_write = threading.Event()
    writes = []

    def write(name):
        with storage.transaction():
            if name == "first":
                loop.call_soon_threadsafe(write_started.set)
                assert release_write.wait(timeout=10)
            writes.append(name)

    def read():
        with storage.transaction(write=False) as db:
            return db.read_only

    await owner.initialize()
    owner.start()
    first = asyncio.create_task(owner.call(write, "first"))
    second = asyncio.create_task(owner.call(write, "second"))
    try:
        await asyncio.wait_for(write_started.wait(), timeout=3)
        assert await asyncio.wait_for(owner.read(read), timeout=3) is True
        assert not first.done() and not second.done()
        with pytest.raises(RuntimeError, match="cannot open a write transaction"):
            await owner.read(write, "read")
    finally:
        release_write.set()
        try:
            await asyncio.gather(first, second)
        finally:
            await owner.close()
    assert writes == ["first", "second"]
    assert owner._read_executor is None


@pytest.mark.asyncio
async def test_read_worker_rejects_recording_file_writes(runtime):
    from uuid import uuid4

    storage = runtime.storage
    session = str(uuid4())
    path = storage.files.session_path(session, create=False)
    with pytest.raises(RuntimeError, match="cannot write files"):
        await runtime.read(storage.append_recording, session, "user", "first", 1)
    with pytest.raises(RuntimeError, match="cannot write files"):
        await runtime.read(storage.files.append, session, "user", "first", 1)
    assert not path.parent.exists()

    await runtime.call(storage.append_recording, session, "user", "first", 1)
    snapshot = await runtime.call(storage.snapshot_recording, session)
    with pytest.raises(RuntimeError, match="cannot write files"):
        await runtime.read(storage.files.save_sources, snapshot, [1])
    assert not snapshot.with_suffix(".sources.json").exists()
    await runtime.call(storage.files.save_sources, snapshot, [1])
    assert await runtime.read(storage.files.read_sources, snapshot) == [1]
    await runtime.call(storage.create, "entries", {
        "content": "first", "record_type": "organized", "recording_session_path": str(snapshot),
    })
    await runtime.read(storage.verify_files)
    messages = await runtime.read(storage.read_recording, snapshot)
    assert messages[0]["content"] == "first"


@pytest.mark.asyncio
async def test_runtime_close_drains_completed_io_before_done_callbacks(tmp_path):
    owner = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await owner.initialize()
    loop = asyncio.get_running_loop()
    completed = loop.create_future()
    owner._io.add(completed)
    completed.add_done_callback(owner._io.discard)
    completed.set_result(None)

    await owner.close()

    assert not owner._io
    assert owner._read_executor is None


@pytest.mark.asyncio
async def test_accepted_memory_work_is_discovered_and_scopes_are_serial(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    first = storage.submit("first", "test", {"value": 1}, run_kind="test", scope="shared")
    second = storage.submit("second", "test", {"value": 2}, run_kind="test", scope="shared")
    third = storage.submit("third", "test", {"value": 3}, run_kind="test", scope="other")
    owner = ProactiveRunRuntime(storage)
    started = []
    release = asyncio.Event()
    async def handler(context):
        started.append(context.run["input"]["value"])
        assert await context.runtime.call(storage.list, "entries") == []
        if context.run["input"]["value"] == 1:
            await release.wait()
        return RunOutput({"value": context.run["input"]["value"]})
    owner.register("test", handler)
    await owner.initialize()
    owner.start()
    try:
        await until(lambda: asyncio.sleep(0, result=started), lambda values: 1 in values and 3 in values)
        assert 2 not in started
        release.set()
        for receipt in (first, second, third):
            result = await until(lambda: owner.call(storage.run, receipt["runId"]), lambda run: run["status"] == "succeeded")
            assert result["result"]["value"] in {1, 2, 3}
        assert started.index(1) < started.index(2)
    finally:
        await owner.close()
    assert owner._executor is None


@pytest.mark.asyncio
async def test_cancel_queued_running_and_late_output_do_not_publish(runtime):
    begun = asyncio.Event()
    async def handler(context):
        begun.set()
        await asyncio.Event().wait()
        return RunOutput({"should": "never publish"})
    runtime.register("test", handler)
    receipt = await runtime.submit("running", "test", {}, run_kind="test", scope="shared")
    await begun.wait()
    other = await runtime.submit("queued", "test", {}, run_kind="test", scope="shared")
    assert (await runtime.cancel(other["runId"]))["status"] == "cancelled"
    assert (await runtime.cancel(receipt["runId"]))["status"] == "cancel_requested"
    result = await until(lambda: runtime.call(runtime.storage.run, receipt["runId"]), lambda run: run["status"] == "cancelled")
    assert result["result"] is None
    assert (await runtime.cancel(receipt["runId"]))["status"] == "cancelled"
    with pytest.raises(ProactiveError):
        await runtime.call(runtime.storage.complete_run, receipt["runId"], 1, {"late": True})


@pytest.mark.asyncio
async def test_input_sequence_allowed_options_and_response_idempotency(runtime):
    async def handler(context):
        answer = await context.wait_for_input({"interactionId": "permission", "prompt": "Continue?", "options": ["yes", "no"]})
        return RunOutput({"answer": answer})
    runtime.register("test", handler)
    receipt = await runtime.submit("asking", "test", {}, run_kind="test", scope="shared")
    run_id = receipt["runId"]
    waiting = await until(lambda: runtime.call(runtime.storage.run, run_id), lambda run: run["status"] == "input_required")
    assert waiting["input_sequence"] == 1
    with pytest.raises(ProactiveError):
        await runtime.respond("invalid", run_id, "permission", 1, "maybe")
    with pytest.raises(ProactiveError):
        await runtime.respond("stale", run_id, "permission", 2, "yes")
    saved = await runtime.respond("answer", run_id, "permission", 1, "yes")
    done = await until(lambda: runtime.call(runtime.storage.run, run_id), lambda run: run["status"] == "succeeded")
    assert done["result"] == {"answer": "yes"} and done["input_sequence"] == 2
    assert await runtime.respond("answer", run_id, "permission", 1, "yes") == saved
    with pytest.raises(ProactiveError):
        await runtime.respond("answer", run_id, "permission", 1, "no")


@pytest.mark.asyncio
async def test_handler_failure_has_process_local_status_and_diagnostic(runtime, caplog, monkeypatch):
    from siada.services.proactive.runtime import logger
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, caplog.handler])
    async def handler(context):
        raise RuntimeError("fake model failure")
    runtime.register("test", handler)
    receipt = await runtime.submit("failure-request", "test", {}, run_kind="test", scope="shared")
    failed = await until(lambda: runtime.call(runtime.storage.run, receipt["runId"]), lambda run: run["status"] == "failed")
    assert failed["error"] == "run_failed" and failed["result"] is None
    assert "failure-request" in caplog.text and receipt["runId"] in caplog.text


@pytest.mark.asyncio
async def test_caller_disconnect_does_not_interrupt_admitted_io_or_background(runtime):
    started = threading.Event()
    release = threading.Event()
    def submit():
        started.set()
        assert release.wait(2)
        return runtime.storage.submit("disconnected", "test", {}, run_kind="test", scope="shared")
    async def handler(context):
        return RunOutput({"saved": True})
    runtime.register("test", handler)
    caller = asyncio.create_task(runtime.call(submit))
    await asyncio.to_thread(started.wait, 2)
    caller.cancel()
    await asyncio.gather(caller, return_exceptions=True)
    release.set()
    receipt = await until(lambda: runtime.call(runtime.storage.request, "disconnected"), lambda value: "runId" in value)
    done = await until(lambda: runtime.call(runtime.storage.run, receipt["runId"]), lambda run: run["status"] == "succeeded")
    assert done["result"] == {"saved": True}


@pytest.mark.asyncio
async def test_provider_lifetime_drains_handler_before_closing_pool(tmp_path, monkeypatch):
    monkeypatch.setattr("siada.provider.provider_factory._providers_discovered", True)
    events = []
    class Provider:
        async def aclose(self):
            events.append(("close", asyncio.get_running_loop()))
    monkeypatch.setitem(provider_map, "v3-test", Provider())
    async with provider_runtime():
        owner = ProactiveRunRuntime(ProactiveStorage(tmp_path))
        begun = asyncio.Event()
        async def handler(context):
            get_provider("v3-test")
            events.append(("model", asyncio.get_running_loop()))
            begun.set()
            try:
                await asyncio.Event().wait()
            finally:
                events.append(("cancel", asyncio.get_running_loop()))
                assert not any(name == "close" for name, _ in events)
        owner.register("test", handler)
        await owner.initialize()
        owner.start()
        receipt = await owner.submit("provider", "test", {}, run_kind="test", scope="shared")
        await begun.wait()
        await owner.close()
        assert owner.storage.run(receipt["runId"])["status"] == "interrupted"
        assert [name for name, _ in events] == ["model", "cancel"]
    assert [name for name, _ in events] == ["model", "cancel", "close"]
    assert len({loop for _, loop in events}) == 1


@pytest.mark.asyncio
async def test_events_register_before_snapshot_and_slow_subscriber_resets(runtime):
    subscription = runtime.events.subscribe("shared")
    for value in range(129):
        runtime.events.publish("shared", {"type": "conversation.delta", "sequence": value})
    assert (await subscription.queue.get())["type"] == "subscription.reset"
    assert "shared" not in runtime.events._subscribers
    receipt = await runtime.submit("unknown-handler", "test", {}, run_kind="later-stage", scope="shared")
    await asyncio.sleep(0.05)
    assert (await runtime.call(runtime.storage.run, receipt["runId"]))["status"] == "queued"


def test_real_http_infrastructure_readiness_and_unconnected_product_boundary(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        assert status["status"] == "ready" and status["business_ready"], status
        async def submit():
            # This infrastructure test deliberately leaves its synthetic run unclaimed.
            services.runtime.handlers.pop("recording")
            return await services.runtime.submit("http-request", "test", {}, run_kind="recording", scope="session")
        future = asyncio.run_coroutine_threadsafe(submit(), web._loop)
        receipt = future.result(3)
        with httpx.Client(base_url=status["url"]) as client:
            assert client.get("/api/requests/http-request").json() == receipt
            assert client.get("/api/runs/" + receipt["runId"]).json()["status"] == "queued"
            assert client.get("/api/requests/missing").status_code == 404
            assert client.get("/api/events").status_code == 422
            assert client.get("/api/events?sessionId=a&recordingRunId=b").status_code == 422
            assert client.get("/api/events?sessionId=session").status_code == 503
            assert client.get("/api/entries").json()["items"] == []
            headers = {"Origin": status["url"]}
            response = client.post("/api/runs/" + receipt["runId"] + "/cancel", json={}, headers=headers)
            assert response.status_code == 202 and response.json()["status"] == "cancelled"
            assert client.post("/api/runs/" + receipt["runId"] + "/cancel", json={"extra": True}, headers=headers).status_code == 422
    finally:
        web.stop()
    assert services.runtime._executor is None
    reconnected = ProactiveStorage(tmp_path)
    reconnected.initialize()
    with pytest.raises(ProactiveError):
        reconnected.run(receipt["runId"])
    with pytest.raises(ProactiveError):
        reconnected.request("http-request")
    assert reconnected.queued_runs() == []


def test_real_sse_snapshot_disconnect_does_not_cancel_run(tmp_path):
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    web.start()
    try:
        status = web.wait_for_listener()
        async def submit():
            services.runtime.handlers.pop("recording")
            return await services.runtime.submit("sse", "test", {}, run_kind="recording", scope="session")
        receipt = asyncio.run_coroutine_threadsafe(submit(), web._loop).result(3)
        with httpx.stream("GET", status["url"] + "/api/events", params={"recordingRunId": receipt["runId"]}, timeout=2) as response:
            lines = response.iter_lines()
            assert response.status_code == 200
            snapshot = next(lines)
            assert "recording.snapshot" in snapshot and receipt["runId"] in snapshot
            assert next(lines) == ""
            assert "subscription.ready" in next(lines)
        assert httpx.get(status["url"] + "/api/runs/" + receipt["runId"]).json()["status"] == "queued"
    finally:
        web.stop()


def test_storage_initialization_failure_reports_unavailable_and_cleans_worker(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    with storage.transaction() as db:
        db.write("PRAGMA user_version=999")
    services = ProactiveWebServices(tmp_path)
    web = ProactiveWebRuntime(ClientConfig(True, 0), tmp_path, services=services)
    try:
        web.start()
        status = web.wait_for_listener()
        assert status["status"] == "unavailable"
        assert not status["business_ready"] and not status["http_ready"]
        assert "unsupported_schema" in status["error"]
        assert services.runtime._executor is None
    finally:
        web.stop()