"""Real journal storage, file and runtime boundaries; only model output is fake."""

import asyncio
import json
import sqlite3
from contextlib import closing

import httpx
import pytest
import pytest_asyncio

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.config import conf_store
from siada.config.desktop_settings import save_settings
from siada.services.proactive.business_services.journal import (
    Answer, CreateImageNote, CreateNote, RunCommand, OrganizeNotes,
)
from siada.services.proactive.models import ProactiveError
from tests.fixtures.compaction_images import png_data_url, synthetic_images
from tests.services.proactive.production_helpers import save_topic


class Model:
    def __init__(self):
        self.calls = []
        self.needs = False
        self.fail = None
        self.release = None

    async def __call__(self, stage, messages, current_time):
        self.calls.append((stage, messages))
        if self.release and stage != "deciding":
            await self.release.wait()
        if self.fail == stage:
            raise RuntimeError("synthetic failure")
        if stage == "question" and not self.needs:
            stage = "summary"
        return {
            "deciding": {"needsQuestion": self.needs},
            "question": {"question": "这次尝试具体改变了什么？"},
            "time": {"occurred_time": None},
            "summary": {"content": "用户尝试了新的阅读方法，感觉更容易理解。",
                        "occurred_time": None},
        }[stage]


def enable_followup(tmp_path, monkeypatch):
    monkeypatch.setattr(conf_store, "SIADA_HOME", tmp_path)
    save_settings({"journal.followup_before_save": True})


@pytest_asyncio.fixture
async def services(tmp_path, monkeypatch):
    enable_followup(tmp_path, monkeypatch)
    service = ProactiveWebServices(tmp_path)
    await service.initialize()
    service.journal.model = Model()
    async def agent(task, snapshot, read):
        return {"cards": []} if task["strategy"] == "ReviewStrategy" else {}
    service.production.agent = agent
    service.start()
    try:
        yield service
    finally:
        await service.close()


async def until(service, run_id, status):
    async with asyncio.timeout(3):
        while True:
            snapshot = await service.runtime.call(service.journal.snapshot, run_id)
            if snapshot["status"] == status:
                return snapshot
            await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_listing_reads_page_and_shared_topic_once(services, monkeypatch):
    journal = services.journal
    storage = journal.storage
    topic = storage.create("topics", {"name": "共同主题"})
    ids = []
    for _ in range(6):
        entry = storage.create("entries", {"content": "同一天的记录", "create_time": "2026-10-20 12:00:00"})
        ids.append(entry["id"])
        storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})

    queries = []
    open_db = storage._open_journal_db

    def trace_db():
        db = open_db()
        db._connection.set_trace_callback(queries.append)
        return db

    # Count only listing queries; the background runtime also opens connections.
    with storage._lock, monkeypatch.context() as trace:
        trace.setattr(storage, "_open_journal_db", trace_db)
        page = journal.listing(limit=3, offset=1)
    assert page["total"] == 6
    assert [row["entry"]["id"] for row in page["items"]] == ids[-2:-5:-1]
    assert all(row["topic"] == topic for row in page["items"])

    selects = [query for query in queries if query.startswith("SELECT")]
    assert len(selects) == 6
    assert sum(" FROM topics WHERE id IN " in query for query in selects) == 1
    assert any("LIMIT 3 OFFSET 1" in query for query in selects)


@pytest.mark.asyncio
async def test_import_history_excludes_only_current_id(services, monkeypatch):
    journal = services.journal
    content = "周五上线"
    previous = await journal.create(CreateNote(requestId="previous", content=content))
    await until(services, previous["runId"], "complete")
    seen = {}

    async def model(stage, messages, current_time, *, recent_records, **kwargs):
        seen[stage] = [record["id"] for record in recent_records]
        assert messages[0]["content"] == content
        return {"needsQuestion": True} if stage == "deciding" else {"question": "哪个版本？"}

    monkeypatch.setattr("siada.services.proactive.business_services.journal.configured_model", model)
    journal.model = journal.model_with_background
    monkeypatch.setattr("siada.services.proactive.business_services.journal.get_conf_value",
                        lambda key, default: True if key == "journal.followup_before_save" else default)
    current = await journal.create(CreateNote(requestId="import-current", content=content))
    await until(services, current["runId"], "awaiting")
    assert seen == {stage: [previous["entry"]["id"]] for stage in ("deciding", "question")}


@pytest.mark.asyncio
@pytest.mark.parametrize("images,needs", [(False, False), (True, True), (True, False)])
async def test_markdown_import_preserves_original_and_identity(services, synthetic_images, images, needs):
    journal = services.journal
    journal.model.needs = needs
    body = (CreateImageNote(requestId="md-import", content="# Notes\n![chart](attachment:0)",
                            images=[png_data_url(synthetic_images["flat"])]) if images else
            CreateNote(requestId="md-import", content="# Notes"))
    receipt = await journal.create(body)
    entry_id = receipt["entry"]["id"]
    run_id = receipt["runId"]
    if needs:
        pending = await until(services, run_id, "awaiting")
        await journal.command(run_id, RunCommand(requestId="finish-md", inputSequence=pending["inputSequence"]), "finish")
    await until(services, run_id, "complete")
    detail = journal.detail(entry_id)
    assert "markdownImport" not in detail
    assert detail["entry"]["record_type"] == ("organized" if needs or images else "raw")
    assert len(detail["images"]) == int(images)
    assert (await journal.create(body))["entry"]["id"] == entry_id
    page = journal.listing()
    assert page["total"] == 1
    assert "markdownImport" not in page["items"][0]
    with journal.storage.transaction() as db:
        assert db.scalar("SELECT COUNT(*) FROM markdown_imports") == 0
        db.write("INSERT INTO markdown_imports VALUES(?,?,?)", (entry_id, "old original", "{}"))
    assert journal.detail(entry_id)["markdownImport"] == {"content": "old original", "imageRefs": {}}


@pytest.mark.asyncio
async def test_no_question_preserves_words_and_dispatches_directly_after_time(services, monkeypatch):
    journal = services.journal
    dispatched = []
    async def dispatch(reason, payload):
        dispatched.append((reason, json.loads(payload)))
        return []
    monkeypatch.setattr(services.production, "trigger", dispatch)
    journal.model.release = asyncio.Event()
    body = CreateNote(requestId="note", content="  今天试着阅读。\n", important=True, important_meaning="值得记住")
    receipt = await journal.create(body)
    assert receipt["needsQuestion"] is False
    assert receipt["entry"]["content"] == body.content
    assert receipt["entry"]["recording_session_path"] is None
    assert journal.listing(summarized_only=True)["total"] == 0
    assert not list(journal.storage.root.glob("recording_sessions/*"))
    assert dispatched == []
    journal.model.release.set()
    result = await until(services, receipt["runId"], "complete")
    entry = result["result"]["entry"]
    assert entry["id"] == receipt["entry"]["id"]
    assert entry["record_type"] == "raw" and entry["tags"] == []
    assert entry["content"] == body.content and entry["occurred_time"] is None
    assert entry["important_meaning"] == "值得记住"
    assert journal.listing(summarized_only=True)["total"] == 0
    assert [call[0] for call in journal.model.calls] == ["deciding", "time"]
    async with asyncio.timeout(3):
        while not dispatched:
            await asyncio.sleep(0.01)
    assert dispatched == [("record_persisted", {"type": "user_note", "content": [entry]})]
    assert await services.runtime.call(journal.storage.queued_runs) == []
    assert (await journal.create(body))["runId"] == receipt["runId"]
    assert len(journal.model.calls) == 2


@pytest.mark.asyncio
async def test_text_followup_setting_applies_to_new_submissions(services):
    journal = services.journal
    journal.model.needs = True
    save_settings({"journal.followup_before_save": None})
    first = await journal.create(CreateNote(requestId="default-off", content="一次尝试"))
    assert first["needsQuestion"] is False
    assert first["entry"]["content"] == "一次尝试"
    await until(services, first["runId"], "complete")
    assert [stage for stage, _ in journal.model.calls] == ["time"]

    save_settings({"journal.followup_before_save": True})
    pending = await journal.create(CreateNote(requestId="followup-on", content="又一次尝试"))
    assert pending["needsQuestion"] is True
    assert pending["entry"] is None
    await until(services, pending["runId"], "awaiting")

    save_settings({"journal.followup_before_save": False})
    last = await journal.create(CreateNote(requestId="followup-off", content="第三次尝试"))
    assert last["needsQuestion"] is False
    assert last["entry"]["content"] == "第三次尝试"
    await until(services, last["runId"], "complete")
    assert [stage for stage, _ in journal.model.calls] == ["time", "deciding", "question", "time"]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["ready", "inferring_time", "organizing_image", "archived"])
async def test_http_markdown_resave_produces_from_the_same_entry(services, state, synthetic_images):
    journal = services.journal
    if state in {"inferring_time", "organizing_image"}:
        journal.model.release = asyncio.Event()
    if state in {"organizing_image", "archived"}:
        created = await journal.create(CreateImageNote(
            requestId="image-markdown", content="原始图片说明",
            images=[png_data_url(synthetic_images["flat"])],
        ))
    else:
        created = await journal.create(CreateNote(requestId="text-markdown", content="原文"))
    run_id, original = created["runId"], created["entry"]
    if state in {"ready", "archived"}:
        original = (await until(services, run_id, "complete"))["result"]["entry"]
        # Wait for the original admission and its strategies to finish before observing the edit.
        async with asyncio.timeout(3):
            while services.production.generation_status()["topic"]["generating"] or not services.production._runs:
                await asyncio.sleep(0.01)
        if state == "archived":
            # Restart restores the stored recording snapshot without a live run.
            journal.storage._runs.clear()
    else:
        async with asyncio.timeout(3):
            while len(journal.model.calls) < 2:
                await asyncio.sleep(0.01)

    revised = "\n# 修改后的随手记\n\n- **进展**\n"
    calls = []
    async def agent(task, snapshot, read):
        note = task["trigger_content"]["content"][0]
        assert task["trigger_content"]["previous_content"] == original["content"]
        assert "The user edited and saved an existing notebook record." in task["instructions"]
        calls.append((task["strategy"], note))
        if task["strategy"] == "TopicStrategy":
            return await save_topic(read, [note], "随手记重存", f"{note['content']}\n[原文](#journal/{note['id']})")
        return {}
    services.production.agent = agent
    app = create_app(locate_public_directory(), 4173, lambda: {"business_ready": True}, services.configure_routes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:4173",
                                 headers={"Origin": "http://127.0.0.1:4173"}) as client:
        path = f"/api/entries/{original['id']}"
        if journal.model.release:
            intermediate = (await client.post(
                f"{path}/resave", json={"content": "整理结束前第一次修改"},
            )).raise_for_status().json()
            assert intermediate["production_status"] == "awaiting_recording"
        response = (await client.post(f"{path}/resave", json={"content": revised})).raise_for_status().json()
        assert response["entry"]["content"] == revised
        if journal.model.release:
            assert response["production_status"] == "awaiting_recording"
            journal.model.release.set()
            await until(services, run_id, "complete")
        else:
            assert response["production_status"] == "accepted"
        async with asyncio.timeout(3):
            while len(calls) < 2 or services.production.generation_status()["topic"]["generating"]:
                await asyncio.sleep(0.01)
        # A repeat save of the same payload reuses the existing production receipts.
        assert (await client.post(f"{path}/resave", json={"content": revised})).json()["production_status"] == "accepted"
        assert not services.production.generation_status()["goal"]["generating"]
        assert [strategy for strategy, _ in calls] == ["GoalStrategy", "TopicStrategy"]
        assert all(note["id"] == original["id"] and note["content"] == revised for _, note in calls)
        assert all("previous_content" not in call.args[0]["trigger_content"]
                   for call in services.production.memory_agent.call_args_list)
        detail = (await client.get(path)).raise_for_status().json()
        assert detail["entry"]["id"] == original["id"]
        assert detail["entry"]["content"] == revised
        assert detail["entry"]["create_time"] == original["create_time"]
        assert detail["images"] == original["images"]
        assert (await client.get("/api/entries")).json()["total"] == 1
        topic = detail["topic"]
        assert topic["name"] == "随手记重存"
        assert revised in (await client.get(f"/api/topics/{topic['id']}/content")).json()["content"]
        if state == "inferring_time":
            assert journal.model.calls[-1][1][0]["content"] == revised
        if state in {"organizing_image", "archived"}:
            history = (await client.get(f"{path}/recording")).raise_for_status().json()
            assert history["messages"][0]["content"] == "原始图片说明"


@pytest.mark.asyncio
@pytest.mark.parametrize("edited_body", [None, "用户写下的图片说明"])
async def test_image_resave_preserves_only_actual_body_edits(services, synthetic_images, monkeypatch, edited_body):
    journal = services.journal
    journal.model.needs = True
    dispatched = asyncio.Future()

    async def dispatch(reason, payload):
        dispatched.set_result((reason, json.loads(payload)))
        return []

    monkeypatch.setattr(services.production, "trigger", dispatch)
    receipt = await journal.create(CreateImageNote(
        requestId="image-resave-importance", images=[png_data_url(synthetic_images["flat"])],
    ))
    run_id, original = receipt["runId"], receipt["entry"]
    pending = await until(services, run_id, "awaiting")
    if edited_body:
        await journal.resave(original["id"], {"content": edited_body})
    saved = await journal.resave(original["id"], {"content": edited_body or original["content"], "important": True})
    assert saved["production_status"] == "awaiting_recording"
    assert saved["recording"]["question"] == pending["question"]

    await journal.command(run_id, RunCommand(
        requestId="finish-image-resave", inputSequence=pending["inputSequence"],
    ), "finish")
    completed = await until(services, run_id, "complete")
    entry = completed["result"]["entry"]
    assert entry["id"] == original["id"]
    assert entry["important"] is True
    assert entry["content"] == (edited_body or "用户尝试了新的阅读方法，感觉更容易理解。")
    reason, trigger = await asyncio.wait_for(dispatched, timeout=3)
    assert reason == "record_persisted"
    assert trigger["content"] == [entry]
    if edited_body:
        assert trigger["previous_content"] == original["content"]
    else:
        assert "previous_content" not in trigger


@pytest.mark.asyncio
@pytest.mark.parametrize("action", ["answer", "finish"])
async def test_image_note_preserves_originals_through_followup_and_restart(
    services, tmp_path, synthetic_images, action,
):
    journal = services.journal
    model = journal.model
    model.needs = True
    originals = [synthetic_images["flat"], synthetic_images["detailed"]]
    body = CreateImageNote(
        requestId="image-note", content="  今天试着阅读。\n", images=[png_data_url(path) for path in originals],
    )
    receipt = await journal.create(body)
    assert receipt["entry"]["record_type"] == "raw"
    run_id = receipt["runId"]
    assert (await journal.create(body))["runId"] == run_id
    with pytest.raises(ProactiveError, match="请求身份已用于其他内容"):
        await journal.create(body.model_copy(update={"images": body.images[::-1]}))
    pending = await until(services, run_id, "awaiting")
    references = pending["messages"][0]["images"]
    assert len(references) == 2 and all(url.startswith("/api/recording-images/") for url in references)
    if action == "answer":
        model.needs = False
        command = Answer(requestId="answer-image", inputSequence=pending["inputSequence"],
                         interactionId=pending["question"]["interactionId"], answer="先读了目录。")
    else:
        command = RunCommand(requestId="finish-image", inputSequence=pending["inputSequence"])
    await journal.command(run_id, command, action)
    completed = await until(services, run_id, "complete")
    entry = completed["result"]["entry"]
    assert entry["record_type"] == "organized"
    assert entry["id"] == receipt["entry"]["id"]
    assert entry["images"] == receipt["entry"]["images"] == references
    assert [stage for stage, _ in model.calls] == ["deciding", "question", "question" if action == "answer" else "summary"]
    assert all(turns[0]["images"] == body.images for _, turns in model.calls)

    await services.close()
    if action == "finish":
        # Older completed image notes kept their references in the session snapshot only.
        with closing(sqlite3.connect(journal.storage.path)) as db:
            db.executescript("ALTER TABLE entries DROP COLUMN images; PRAGMA user_version=16;")
    reopened = ProactiveWebServices(tmp_path)
    await reopened.initialize()
    reopened.runtime.start()
    try:
        app = create_app(locate_public_directory(), 7321, lambda: {}, reopened.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:7321") as client:
            detail = (await client.get(f"/api/entries/{entry['id']}")).raise_for_status().json()
            assert detail["images"] == references
            assert detail["entry"]["images"] == ([] if action == "finish" else references)
            response = (await client.get(f"/api/entries/{entry['id']}/recording")).raise_for_status().json()
            assert response["messages"][0]["content"] == body.content
            assert response["messages"][0]["images"] == references
            for url, original in zip(references, originals, strict=True):
                image = (await client.get(url)).raise_for_status()
                assert image.headers["content-type"] == "image/png"
                assert image.content == original.read_bytes()
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_phase", ["deciding", "summary"])
async def test_image_note_remains_viewable_when_model_fails(services, tmp_path, synthetic_images, failed_phase):
    journal = services.journal
    journal.model.fail = failed_phase
    original = synthetic_images["flat"]
    receipt = await journal.create(CreateImageNote(requestId="image-failed", images=[png_data_url(original)]))
    entry_id = receipt["entry"]["id"]
    failed = await until(services, receipt["runId"], "error")
    assert failed["phase"] == failed_phase
    image_url, = receipt["entry"]["images"]
    assert journal.detail(entry_id)["images"] == [image_url]

    await services.close()
    reopened = ProactiveWebServices(tmp_path)
    await reopened.initialize()
    reopened.runtime.start()
    try:
        app = create_app(locate_public_directory(), 7321, lambda: {}, reopened.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost:7321") as client:
            detail = (await client.get(f"/api/entries/{entry_id}")).raise_for_status().json()
            assert detail["entry"]["record_type"] == "raw"
            assert detail["images"] == [image_url]
            assert detail["recording"] is None
            assert (await client.get(image_url)).raise_for_status().content == original.read_bytes()
    finally:
        await reopened.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("explicit_time", [None, "2026-10-21 10:00:00"])
async def test_time_inference_and_organization_preserve_history_without_generating_tags(services, explicit_time):
    journal = services.journal
    model = journal.model
    raw_time = "2026-10-20 09:00:00"
    summary_time = "2026-10-20 09:30:00"

    async def infer_time(stage, messages, current_time):
        output = await model(stage, messages, current_time)
        if stage in {"time", "summary"}:
            output["occurred_time"] = raw_time if stage == "time" else summary_time
        return output

    journal.model = infer_time
    receipt = await journal.create(CreateNote(
        requestId="infer-time", content="昨天阅读了一章", occurred_time=explicit_time,
    ))
    completed = await until(services, receipt["runId"], "complete")
    raw = completed["result"]["entry"]
    assert raw["tags"] == []
    assert raw["occurred_time"] == (explicit_time or raw_time)
    await services.runtime.call(journal.edit, raw["id"], {"tags": ["历史标签"]})
    organized = await journal.organize(raw["id"], OrganizeNotes(requestId="organize-tagged-history"))
    completed = await until(services, organized["runId"], "complete")
    result = completed["result"]["entry"]
    assert result["tags"] == []
    assert result["occurred_time"] == raw["occurred_time"]
    assert journal.storage.get("entries", raw["id"])["tags"] == ["历史标签"]
    assert journal.listing(tag="历史标签")["total"] == 1
    assert journal.listing(tag="历史标签", summarized_only=True)["total"] == 0
    assert [stage for stage, _ in model.calls] == ["deciding", "time", "deciding", "summary"]


@pytest.mark.asyncio
async def test_questions_save_only_summary_and_keep_immutable_conversation(services):
    journal = services.journal
    journal.model.needs = True
    note = CreateNote(requestId="question", content="试了不同的阅读方式", important=True,
                      important_meaning="值得记住", occurred_time="2026-10-21 10:00:00")
    receipt = await journal.create(note)
    assert receipt["entry"] is None
    assert await journal.create(note) == receipt
    assert journal.storage.list("entries") == []
    pending = await until(services, receipt["runId"], "awaiting")
    assert journal.listing()["pendingRecordings"][0]["recordingRunId"] == receipt["runId"]
    assert pending["sourceIds"] == []
    assert [m["role"] for m in pending["messages"]] == ["user", "assistant"]
    journal.model.needs = False
    journal.model.release = asyncio.Event()
    body = Answer(requestId="answer", interactionId=pending["question"]["interactionId"],
                  inputSequence=pending["inputSequence"], answer="逐段回忆，更容易理解")
    accepted = await asyncio.wait_for(journal.command(receipt["runId"], body, "answer"), timeout=3)
    assert accepted["answerSaved"]
    await until(services, receipt["runId"], "checking")
    assert journal.storage.list("entries") == []
    journal.model.release.set()
    complete = await until(services, receipt["runId"], "complete")
    organized = complete["result"]["entry"]
    assert organized["record_type"] == "organized"
    assert organized["tags"] == []
    assert organized["important"] and organized["important_meaning"] == note.important_meaning
    assert organized["occurred_time"] == note.occurred_time
    snapshot = await services.runtime.call(journal.recording, organized["id"])
    assert [m["sequence"] for m in snapshot["messages"]] == [1, 2, 3]
    assert [m["role"] for m in snapshot["messages"]] == ["user", "assistant", "user"]
    assert snapshot["messages"][0]["content"] == note.content
    assert snapshot["sources"] == []
    assert journal.listing()["pendingRecordings"] == []
    await journal.command(receipt["runId"], body, "answer")
    assert len((await services.runtime.call(journal.storage.list, "entries"))) == 1
    assert [call[0] for call in journal.model.calls] == ["deciding", "question", "question"]


@pytest.mark.asyncio
@pytest.mark.parametrize("feedback", ["", " \n ", None])
async def test_optional_feedback_saves_original_without_requesting_input(services, feedback):
    journal = services.journal
    model = journal.model
    model.needs = True

    async def optional_feedback(stage, messages, current_time):
        result = await model(stage, messages, current_time)
        if stage == "time":
            return {"occurred_time": "2026-10-21 10:00:00"}
        if stage == "question" and feedback is None:
            return {"content": "有个初步想法。", "occurred_time": "2026-10-21 10:00:00"}
        return {"question": feedback} if stage == "question" else result

    journal.model = optional_feedback
    receipt = await journal.create(CreateNote(
        requestId="optional-feedback", content="有个初步想法", important=True, important_meaning="原始标记",
    ))
    complete = await until(services, receipt["runId"], "complete")
    assert complete["phase"] == "summary"
    assert complete["needsQuestion"] is False
    assert complete["question"] is None
    assert [m["role"] for m in complete["messages"]] == ["user"]
    entry = complete["result"]["entry"]
    assert entry["record_type"] == "raw"
    assert entry["content"] == "有个初步想法"
    assert entry["important"] and entry["important_meaning"] == "原始标记"
    assert entry["occurred_time"] == "2026-10-21 10:00:00"
    assert entry["recording_session_path"] is None
    recording = await services.runtime.call(journal.recording, entry["id"])
    assert not recording["hasRecording"]
    expected_stages = ["deciding", "question"]
    if feedback is not None:
        expected_stages.append("time")
    assert [stage for stage, _ in model.calls] == expected_stages


@pytest.mark.asyncio
async def test_suggestion_is_saved_as_feedback(services):
    journal = services.journal
    model = journal.model
    model.needs = True
    suggestion = "可以先用一个小原型验证这个想法。"

    async def suggest(stage, messages, current_time):
        result = await model(stage, messages, current_time)
        return {"question": suggestion} if stage == "question" else result

    journal.model = suggest
    receipt = await journal.create(CreateNote(requestId="suggestion", content="有个初步想法"))
    pending = await until(services, receipt["runId"], "awaiting")
    assert pending["question"]["prompt"] == suggestion
    assert pending["messages"][-1]["content"] == suggestion


@pytest.mark.asyncio
async def test_session_only_summary_can_continue_without_creating_raw_source(services):
    journal = services.journal
    journal.model.needs = True
    receipt = await journal.create(CreateNote(requestId="session-only", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    await journal.command(receipt["runId"], RunCommand(
        requestId="session-finish", inputSequence=pending["inputSequence"]), "finish")
    completed = await until(services, receipt["runId"], "complete")
    entry = completed["result"]["entry"]
    old = journal.recording(entry["id"])
    journal.model.needs = False
    continued = await journal.organize(entry["id"], OrganizeNotes(
        requestId="session-continue", supplement="后来有了新的认识"))
    latest = await until(services, continued["runId"], "complete")
    assert latest["messages"][:len(old["messages"])] == old["messages"]
    assert latest["messages"][-1]["content"] == "后来有了新的认识"
    assert latest["result"]["entry"]["id"] != entry["id"]
    assert all(item["record_type"] == "organized" for item in journal.storage.list("entries"))
    assert journal.recording(entry["id"]) == old


@pytest.mark.asyncio
@pytest.mark.parametrize("summary_fails", [False, True])
async def test_fifth_answer_skips_decision_and_summarizes_full_conversation(services, summary_fails):
    journal = services.journal
    model = journal.model
    model.needs = True

    async def distinct_questions(stage, messages, current_time):
        result = await model(stage, messages, current_time)
        if stage == "question":
            number = sum(item["role"] == "assistant" for item in messages) + 1
            return {"question": f"请补充第 {number} 项细节？"}
        return result

    journal.model = distinct_questions
    receipt = await journal.create(CreateNote(requestId="five-questions", content="一次尝试"))
    run_id = receipt["runId"]
    for number in range(1, 6):
        pending = await until(services, run_id, "awaiting")
        assert sum(item["role"] == "assistant" for item in pending["messages"]) == number
        assert [stage for stage, _ in model.calls].count("deciding") == 1
        if number == 5:
            # Any extra decision would fail rather than silently ending the dialogue.
            model.fail = "summary" if summary_fails else "deciding"
        body = Answer(
            requestId=f"answer-{number}", interactionId=pending["question"]["interactionId"],
            inputSequence=pending["inputSequence"], answer=f"第 {number} 项补充",
        )
        accepted = await journal.command(run_id, body, "answer")
        assert accepted["answerSaved"]
        assert accepted["needsQuestion"] is (number < 5)

    if summary_fails:
        failed = await until(services, run_id, "error")
        assert failed["phase"] == "summary"
        model.fail = "deciding"
        await journal.command(run_id, RunCommand(
            requestId="retry-capped-summary", inputSequence=failed["inputSequence"]), "retry")
    complete = await until(services, run_id, "complete")
    stages = [stage for stage, _ in model.calls]
    assert stages.count("deciding") == 1
    assert stages.count("question") == 5
    assert stages.count("summary") == (2 if summary_fails else 1)
    messages = complete["messages"]
    assert len(messages) == 11
    assert [item["content"] for item in messages if item["role"] == "user"] == [
        "一次尝试", *[f"第 {number} 项补充" for number in range(1, 6)],
    ]
    assert model.calls[-1] == ("summary", messages)
    entry = complete["result"]["entry"]
    assert entry["record_type"] == "organized"
    assert journal.recording(entry["id"])["messages"] == messages

    # Reusing the saved conversation must not restart the question allowance.
    continued = await journal.organize(entry["id"], OrganizeNotes(
        requestId="continue-capped", supplement="后续补充"))
    assert not continued["needsQuestion"]
    latest = await until(services, continued["runId"], "complete")
    assert latest["messages"][:-1] == messages
    assert latest["messages"][-1]["content"] == "后续补充"
    assert [stage for stage, _ in model.calls].count("deciding") == 1
    assert [stage for stage, _ in model.calls].count("question") == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["edit", "delete"])
async def test_session_only_continuation_rejects_late_summary_after_source_change(services, change):
    journal = services.journal
    journal.model.needs = True
    receipt = await journal.create(CreateNote(requestId="guarded-session", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    await journal.command(receipt["runId"], RunCommand(
        requestId="guarded-finish", inputSequence=pending["inputSequence"]), "finish")
    completed = await until(services, receipt["runId"], "complete")
    entry_id = completed["result"]["entry"]["id"]
    journal.model.needs = False
    journal.model.release = asyncio.Event()
    continued = await journal.organize(entry_id, OrganizeNotes(
        requestId="guarded-continue", supplement="后续补充"))
    if change == "edit":
        await services.runtime.call(journal.edit, entry_id, {"content": "已校正的内容"})
    else:
        await services.runtime.call(journal.storage.delete, "entries", entry_id)
    journal.model.release.set()
    await until(services, continued["runId"], "error")
    assert len(journal.storage.list("entries")) == (1 if change == "edit" else 0)


@pytest.mark.asyncio
async def test_http_question_admission_has_no_record_until_summary_is_committed(services):
    services.journal.model.needs = True
    app = create_app(locate_public_directory(), 4173, lambda: {"business_ready": True}, services.configure_routes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:4173",
                                 headers={"Origin": "http://127.0.0.1:4173"}) as client:
        response = await client.post("/api/entries", json={"requestId": "http-question", "content": "一次尝试"})
        assert response.status_code == 201 and response.json()["entry"] is None
        run_id = response.json()["recordingRunId"]
        pending = await until(services, run_id, "awaiting")
        listing = (await client.get("/api/entries")).json()
        assert listing["items"] == [] and listing["total"] == 0
        assert listing["pendingRecordings"][0]["recordingRunId"] == run_id
        services.journal.model.needs = False
        response = await client.post(f"/api/recording-runs/{run_id}/answers", json={
            "requestId": "http-answer", "interactionId": pending["question"]["interactionId"],
            "inputSequence": pending["inputSequence"], "answer": "具体的补充",
        })
        assert response.status_code == 200
        await until(services, run_id, "complete")
        listing = (await client.get("/api/entries")).json()
        assert listing["total"] == 1 and listing["pendingRecordings"] == []
        assert listing["items"][0]["entry"]["record_type"] == "organized"


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["question", "time", "summary"])
async def test_failure_retries_only_failed_generation(services, phase):
    journal = services.journal
    journal.model.needs = phase != "time"
    journal.model.fail = phase
    receipt = await journal.create(CreateNote(requestId="retry", content="一次尝试"))
    if phase == "summary":
        pending = await until(services, receipt["runId"], "awaiting")
        await journal.command(receipt["runId"], RunCommand(requestId="finish", inputSequence=pending["inputSequence"]), "finish")
    failed = await until(services, receipt["runId"], "error")
    assert len(journal.storage.list("entries")) == (1 if phase == "time" else 0)
    assert not services.production._runs
    journal.model.fail = None
    await journal.command(receipt["runId"], RunCommand(requestId="retry-stage", inputSequence=failed["inputSequence"]), "retry")
    await until(services, receipt["runId"], "awaiting" if phase == "question" else "complete")
    stages = [call[0] for call in journal.model.calls]
    assert stages.count("deciding") == 1 and stages.count(phase) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_decision", [False, True])
async def test_answer_feedback_failure_keeps_answer_and_retry_does_not_append(services, legacy_decision):
    journal = services.journal
    journal.model.needs = True
    receipt = await journal.create(CreateNote(requestId="decision", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    journal.model.fail = "question"
    body = Answer(requestId="saved-answer", interactionId=pending["question"]["interactionId"],
                  inputSequence=pending["inputSequence"], answer="我的补充")
    accepted = await journal.command(receipt["runId"], body, "answer")
    assert accepted["answerSaved"]
    failed = await until(services, receipt["runId"], "error")
    assert len(failed["messages"]) == 3
    if legacy_decision:
        def save_legacy_decision():
            run_id = receipt["runId"]
            with journal.storage.transaction():
                run = journal.storage.run(run_id)
                journal.storage.update_run(
                    run_id, status="input_required", error="model_failed",
                    input={**run["input"], "phase": "deciding"},
                )

        await services.runtime.call(save_legacy_decision)
    journal.model.fail = None
    journal.model.needs = False
    await journal.command(receipt["runId"], RunCommand(requestId="retry-feedback", inputSequence=failed["inputSequence"]), "retry")
    complete = await until(services, receipt["runId"], "complete")
    assert len(complete["messages"]) == 3
    assert [stage for stage, _ in journal.model.calls].count("deciding") == 1
    assert len(journal.recording(complete["result"]["entry"]["id"])["messages"]) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("interrupted", [False, True])
async def test_time_retry_after_edit_uses_current_words_and_keeps_original_identity(services, interrupted):
    journal = services.journal
    if interrupted:
        journal.model.release = asyncio.Event()
    else:
        journal.model.fail = "time"
    receipt = await journal.create(CreateNote(requestId="edit-time", content="旧原文"))
    if interrupted:
        async with asyncio.timeout(3):
            while len(journal.model.calls) < 2:
                await asyncio.sleep(0.01)
    else:
        await until(services, receipt["runId"], "error")
    original_message = journal.snapshot(receipt["runId"])["messages"][0]
    edited = await services.runtime.call(journal.edit, receipt["entry"]["id"], {
        "content": "最新保存的原文", "tags": ["历史标签"],
    })
    failed = edited["recording"]
    if interrupted:
        journal.model.release.set()
    journal.model.fail = None
    body = RunCommand(requestId="retry-edited-time", inputSequence=failed["inputSequence"])
    accepted = await journal.command(receipt["runId"], body, "retry")
    complete = await until(services, receipt["runId"], "complete")
    assert accepted["inputSequence"] == failed["inputSequence"] + 1
    assert complete["sourceContents"] == ["最新保存的原文"]
    assert complete["messages"] == [{**original_message, "content": "最新保存的原文"}]
    entry = complete["result"]["entry"]
    assert entry["id"] == receipt["entry"]["id"]
    assert entry["content"] == "最新保存的原文" and entry["record_type"] == "raw"
    assert entry["recording_session_path"] is None and entry["tags"] == ["历史标签"]
    assert entry["create_time"] == receipt["entry"]["create_time"]
    assert [stage for stage, _ in journal.model.calls] == ["deciding", "time", "time"]
    assert journal.model.calls[-1][1][0]["content"] == "最新保存的原文"
    await journal.command(receipt["runId"], body, "retry")
    assert len(journal.model.calls) == 3
    with pytest.raises(ProactiveError, match="输入已变化"):
        await journal.command(receipt["runId"], RunCommand(
            requestId="stale-time-retry", inputSequence=failed["inputSequence"]), "retry")
    assert len(journal.storage.list("entries")) == 1
    assert not list(journal.storage.root.glob("recording_sessions/*"))


@pytest.mark.asyncio
async def test_question_retry_after_source_edit_keeps_conflict_guard(services):
    journal = services.journal
    original = await journal.create(CreateNote(requestId="edit-question-source", content="旧原文"))
    await until(services, original["runId"], "complete")
    journal.model.calls.clear()
    journal.model.needs = True
    journal.model.fail = "question"
    receipt = await journal.organize(original["entry"]["id"], OrganizeNotes(requestId="edit-question"))
    await until(services, receipt["runId"], "error")
    edited = await services.runtime.call(journal.edit, receipt["entry"]["id"], {"content": "新的原文"})
    with pytest.raises(ProactiveError, match="原文已修改"):
        await journal.command(receipt["runId"], RunCommand(
            requestId="retry-edited-question", inputSequence=edited["recording"]["inputSequence"]), "retry")
    assert [stage for stage, _ in journal.model.calls] == ["deciding", "question"]
    assert journal.snapshot(receipt["runId"])["sourceContents"] == ["旧原文"]


@pytest.mark.asyncio
async def test_first_decision_failure_does_not_save_and_parallel_retry_is_unique(services):
    journal = services.journal
    journal.model.fail = "deciding"
    body = CreateNote(requestId="first", content="原话")
    with pytest.raises(ProactiveError):
        await journal.create(body)
    assert await services.runtime.call(journal.storage.list, "entries") == []
    journal.model.fail = None
    first, second = await asyncio.gather(journal.create(body), journal.create(body))
    assert first == second
    assert len(await services.runtime.call(journal.storage.list, "entries")) == 1
    with pytest.raises(ProactiveError, match="身份"):
        await journal.create(CreateNote(requestId="first", content="不同内容"))


@pytest.mark.asyncio
async def test_late_generation_after_edit_is_rejected(services):
    journal = services.journal
    journal.model.release = asyncio.Event()
    receipt = await journal.create(CreateNote(requestId="late", content="旧原文"))
    while len(journal.model.calls) < 2:
        await asyncio.sleep(0.01)
    await services.runtime.call(journal.edit, receipt["entry"]["id"], {"content": "新原文"})
    journal.model.release.set()
    await until(services, receipt["runId"], "error")
    entry = await services.runtime.call(journal.storage.get, "entries", receipt["entry"]["id"])
    assert entry["content"] == "新原文" and entry["tags"] == []
    assert await services.runtime.call(journal.storage.queued_runs) == []


@pytest.mark.asyncio
async def test_multi_source_summary_and_continuation_keep_old_snapshot(services):
    journal = services.journal
    first = await journal.create(CreateNote(requestId="source-one", content="一次阅读尝试"))
    second = await journal.create(CreateNote(requestId="source-two", content="另一次阅读尝试"))
    await until(services, first["runId"], "complete")
    await until(services, second["runId"], "complete")
    receipt = await journal.organize(first["entry"]["id"], OrganizeNotes(
        requestId="combine", sourceIds=[first["entry"]["id"], second["entry"]["id"], first["entry"]["id"]],
    ))
    complete = await until(services, receipt["runId"], "complete")
    organized = complete["result"]["entry"]
    old = journal.recording(organized["id"])
    assert [source["id"] for source in old["sources"]] == [first["entry"]["id"], second["entry"]["id"]]
    assert len(old["messages"]) == 2
    journal.model.needs = True
    continued = await journal.organize(organized["id"], OrganizeNotes(requestId="continue"))
    pending = await until(services, continued["runId"], "awaiting")
    assert len(pending["messages"]) == 3
    await journal.command(continued["runId"], RunCommand(requestId="stop-continue", inputSequence=pending["inputSequence"]), "finish")
    latest = await until(services, continued["runId"], "complete")
    assert latest["result"]["entry"]["recording_session_path"] != organized["recording_session_path"]
    assert journal.recording(organized["id"]) == old


@pytest.mark.asyncio
async def test_recording_append_failure_retries_without_repeating_question(services, monkeypatch):
    journal = services.journal
    journal.model.needs = True
    append = journal.storage.append_recording
    def fail_question(session_id, role, content, expected_sequence):
        if role == "assistant":
            raise OSError("synthetic disk failure")
        return append(session_id, role, content, expected_sequence)
    monkeypatch.setattr(journal.storage, "append_recording", fail_question)
    receipt = await journal.create(CreateNote(requestId="file-failure", content="一次尝试"))
    failed = await until(services, receipt["runId"], "error")
    assert len(failed["messages"]) == 2
    monkeypatch.setattr(journal.storage, "append_recording", append)
    await journal.command(receipt["runId"], RunCommand(requestId="retry-file", inputSequence=failed["inputSequence"]), "retry")
    pending = await until(services, receipt["runId"], "awaiting")
    assert len(pending["messages"]) == 2
    assert [stage for stage, _ in journal.model.calls].count("question") == 1


@pytest.mark.asyncio
async def test_summary_commit_failure_keeps_facts_and_does_not_dispatch(services, monkeypatch):
    journal = services.journal
    journal.model.needs = True
    receipt = await journal.create(CreateNote(requestId="commit", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    commit = journal.storage._commit
    failed_once = False
    def fail_publish(db):
        nonlocal failed_once
        if not failed_once and db.execute("SELECT count(*) FROM entries WHERE record_type='organized'").fetchone()[0]:
            failed_once = True
            raise OSError("synthetic commit failure")
        commit(db)
    monkeypatch.setattr(journal.storage, "_commit", fail_publish)
    await journal.command(receipt["runId"], RunCommand(requestId="finish-commit", inputSequence=pending["inputSequence"]), "finish")
    failed = await until(services, receipt["runId"], "error")
    assert len(journal.storage.list("entries")) == 0
    assert journal.storage.queued_runs() == []
    assert not services.production._runs
    monkeypatch.setattr(journal.storage, "_commit", commit)
    await journal.command(receipt["runId"], RunCommand(requestId="retry-commit", inputSequence=failed["inputSequence"]), "retry")
    await until(services, receipt["runId"], "complete")
    assert len(journal.storage.list("entries")) == 1
    assert journal.storage.queued_runs() == []


@pytest.mark.asyncio
async def test_waiting_question_restart_preserves_file_but_has_no_live_task(tmp_path, monkeypatch):
    enable_followup(tmp_path, monkeypatch)
    first = ProactiveWebServices(tmp_path)
    await first.initialize()
    first.journal.model = Model()
    first.journal.model.needs = True
    first.start()
    receipt = await first.journal.create(CreateNote(requestId="restart", content="一次尝试"))
    pending = await until(first, receipt["runId"], "awaiting")
    session_id = first.journal.storage.run(receipt["runId"])["input"]["sessionId"]
    await first.close()
    second = ProactiveWebServices(tmp_path)
    await second.initialize()
    second.journal.model = Model()
    second.start()
    try:
        with pytest.raises(ProactiveError):
            await second.runtime.call(second.journal.snapshot, receipt["runId"])
        messages = second.journal.storage.read_recording(second.journal.storage.files.session_path(session_id))
        assert [(m["role"], m["content"]) for m in messages] == [(m["role"], m["content"]) for m in pending["messages"]]
        assert second.journal.storage.list("entries") == []
        assert second.journal.listing()["pendingRecordings"] == []
        assert second.journal.model.calls == []
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_completed_recording_can_be_read_searched_and_organized_after_restart(tmp_path, monkeypatch):
    from siada.services.proactive.runtime import ProactiveRunRuntime
    from siada.services.proactive.storage import ProactiveStorage
    from siada.services.proactive.business_services.journal import JournalService
    calls = []
    async def model(stage, messages, current_time):
        calls.append((stage, messages))
        return {"needsQuestion": False} if stage == "deciding" else {
            **({"content": "总结保留的经历"} if stage == "summary" else {}),
            "occurred_time": "2026-10-20 12:00:00",
        }
    async def wait(journal, run_id):
        async with asyncio.timeout(5):
            while (state := journal.snapshot(run_id))["status"] != "complete":
                await asyncio.sleep(0.01)
        return state["result"]["entry"]
    first_runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await first_runtime.initialize()
    first = JournalService(first_runtime, model=model)
    first_runtime.start()
    raw_receipt = await first.create(CreateNote(requestId="source-before-restart", content="最初的真实原话"))
    raw = await wait(first, raw_receipt["runId"])
    receipt = await first.organize(raw["id"], OrganizeNotes(requestId="organize-before-restart", supplement="迁移后可搜索的补充"))
    organized = await wait(first, receipt["runId"])
    await first.close()
    await first_runtime.close()
    second_runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await second_runtime.initialize()
    second = JournalService(second_runtime, model=model)
    second_runtime.start()
    try:
        detail = second.detail(organized["id"])
        assert detail["sources"] == [raw]
        assert detail["recording"]["status"] == "complete"
        assert detail["recording"]["recordingRunId"] is None
        assert {item["entry"]["id"] for item in second.listing(search="迁移后可搜索的补充")["items"]} == {raw["id"], organized["id"]}
        second.storage.create("entries", {"content": "还没有总结的原话"})
        def unexpected_archive_read(path):
            pytest.fail(f"Listing opened a recording archive: {path}")

        with monkeypatch.context() as patch:
            patch.setattr(second.storage, "read_recording", unexpected_archive_read)
            patch.setattr(second.storage.files, "read_sources", unexpected_archive_read)
            page = second.listing(summarized_only=True, limit=1)
        assert page["total"] == 1
        assert [item["entry"]["id"] for item in page["items"]] == [organized["id"]]
        assert "sources" not in page["items"][0]
        assert second.listing(summarized_only=True, limit=1, offset=1)["items"] == []
        assert second.listing(summarized_only=True, search="迁移后可搜索的补充")["items"] == page["items"]
        continuation = await second.organize(organized["id"], OrganizeNotes(
            requestId="organize-after-restart", supplement="重启后的新增补充"))
        assert second.detail(organized["id"])["recording"]["recordingRunId"] == continuation["runId"]
        result = await wait(second, continuation["runId"])
        assert second.detail(result["id"])["sources"] == [raw]
        assert second.storage.files.read_sources(result["recording_session_path"]) == [raw["id"]]
        assert any(m["content"] == "重启后的新增补充" for stage, messages in calls if stage == "summary" for m in messages)
        topic = second.storage.create("topics", {"name": "总结关联主题"})
        second.storage.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": organized["id"]})
        unlinked = second.listing(summarized_only=True, unlinked_only=True, limit=1)
        assert unlinked["total"] == 1
        assert [item["entry"]["id"] for item in unlinked["items"]] == [result["id"]]
        assert second.listing(summarized_only=True, unlinked_only=True, limit=1, offset=1)["items"] == []
        second.storage.delete("topics", topic["id"])
        assert second.listing(summarized_only=True, unlinked_only=True)["total"] == 2
    finally:
        await second.close()
        await second_runtime.close()


@pytest.mark.asyncio
async def test_deleted_source_rejects_late_question(services):
    journal = services.journal
    original = await journal.create(CreateNote(requestId="deleted-source", content="一次尝试"))
    await until(services, original["runId"], "complete")
    journal.model.calls.clear()
    journal.model.needs = True
    journal.model.release = asyncio.Event()
    receipt = await journal.organize(original["entry"]["id"], OrganizeNotes(requestId="deleted"))
    while len(journal.model.calls) < 2:
        await asyncio.sleep(0.01)
    await services.runtime.call(journal.storage.delete, "entries", receipt["entry"]["id"])
    journal.model.release.set()
    await until(services, receipt["runId"], "error")
    run = journal.storage.run(receipt["runId"])
    assert len(run["input"]["messages"]) == 1
    assert journal.storage.queued_runs() == []


@pytest.mark.asyncio
async def test_answer_append_failure_returns_saved_receipt_and_retry_preserves_single_answer(services, monkeypatch):
    journal = services.journal
    journal.model.needs = True
    receipt = await journal.create(CreateNote(requestId="answer-disk", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    append = journal.storage.append_recording
    def fail_answer(session_id, role, content, expected_sequence):
        if expected_sequence == 3:
            raise OSError("synthetic disk failure")
        return append(session_id, role, content, expected_sequence)
    monkeypatch.setattr(journal.storage, "append_recording", fail_answer)
    body = Answer(requestId="saved-disk-answer", interactionId=pending["question"]["interactionId"],
                  inputSequence=pending["inputSequence"], answer="我的补充")
    accepted = await journal.command(receipt["runId"], body, "answer")
    assert accepted["answerSaved"]
    failed = await until(services, receipt["runId"], "error")
    assert failed["error"] == "recording_storage_failed"
    monkeypatch.setattr(journal.storage, "append_recording", append)
    journal.model.needs = False
    await journal.command(receipt["runId"], RunCommand(
        requestId="retry-disk-answer", inputSequence=failed["inputSequence"]), "retry")
    completed = await until(services, receipt["runId"], "complete")
    assert [m["content"] for m in completed["messages"]].count("我的补充") == 1
    results = journal.listing(search="我的补充")
    assert results["total"] == 1
    assert journal.listing(search="这次尝试具体改变")["total"] == 0


@pytest.mark.asyncio
async def test_first_decision_timeout_returns_504_and_no_saved_record(services):
    async def timed_out(stage, messages, current_time):
        raise TimeoutError()
    services.journal.model = timed_out
    with pytest.raises(ProactiveError) as caught:
        await services.journal.create(CreateNote(requestId="timeout", content="原话"))
    assert caught.value.status == 504 and caught.value.code == "decision_timeout"
    assert services.journal.storage.list("entries") == []


@pytest.mark.asyncio
async def test_finish_after_answer_cancels_pending_next_question_and_publishes_summary(services):
    journal = services.journal
    original = journal.model
    original.needs = True
    question_started = asyncio.Event()
    question_cancelled = asyncio.Event()
    questions = 0
    async def model(stage, messages, current_time):
        nonlocal questions
        if stage == "question":
            questions += 1
            if questions == 2:
                question_started.set()
                try:
                    await asyncio.Event().wait()
                finally:
                    question_cancelled.set()
        return await original(stage, messages, current_time)
    journal.model = model
    receipt = await journal.create(CreateNote(requestId="finish-race", content="一次尝试"))
    pending = await until(services, receipt["runId"], "awaiting")
    accepted = await journal.command(receipt["runId"], Answer(
        requestId="answer-before-finish", interactionId=pending["question"]["interactionId"],
        inputSequence=pending["inputSequence"], answer="补充到这里"), "answer")
    await asyncio.wait_for(question_started.wait(), timeout=3)
    await journal.command(receipt["runId"], RunCommand(
        requestId="finish-while-generating", inputSequence=accepted["inputSequence"]), "finish")
    completed = await until(services, receipt["runId"], "complete")
    assert question_cancelled.is_set()
    assert [m["role"] for m in completed["messages"]] == ["user", "assistant", "user"]
    assert completed["result"]["entry"]["record_type"] == "organized"


@pytest.mark.asyncio
async def test_http_crud_dates_calendar_tags_and_meaning(services):
    app = create_app(locate_public_directory(), 4173, lambda: {"business_ready": True}, services.configure_routes)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:4173",
                                 headers={"Origin": "http://127.0.0.1:4173"}) as client:
        response = await client.post("/api/entries", json={"requestId": "http", "content": "测试内容"})
        assert response.status_code == 201
        entry = response.json()["entry"]
        await until(services, response.json()["runId"], "complete")
        assert (await client.get("/api/entries?tag=阅读")).json()["total"] == 0
        tagged = await client.patch(f"/api/entries/{entry['id']}", json={"tags": ["阅读"]})
        assert tagged.status_code == 200
        assert (await client.get("/api/entries?tag=阅读")).json()["total"] == 1
        assert (await client.get("/api/entries?time_field=occurred_time&start=2020-01-01")).json()["total"] == 0
        calendar = (await client.get("/api/entries/calendar", params={"month": entry["create_time"][:7]})).json()
        assert calendar["days"][entry["create_time"][:10]] == 1
        marked = await client.put(f"/api/entries/{entry['id']}/meaning",
                                  json={"important": True, "important_meaning": "我的意义"})
        assert marked.json()["entry"]["important_meaning"] == "我的意义"
        edited = await client.patch(f"/api/entries/{entry['id']}", json={"important": False, "content": "已修改"})
        assert edited.json()["entry"]["important_meaning"] == "我的意义"
        assert edited.json()["entry"]["create_time"] == entry["create_time"]
        assert (await client.post("/api/entries", json={"requestId": "invalid", "content": "x", "extra": 1})).status_code == 422
        assert (await client.get("/api/entries/calendar?month=2026-13")).status_code == 422
        assert (await client.request("DELETE", f"/api/entries/{entry['id']}", json={})).status_code == 200
        assert (await client.get(f"/api/entries/{entry['id']}")).status_code == 404