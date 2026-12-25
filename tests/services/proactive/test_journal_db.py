"""Exercise result shapes through the production journal transaction."""

import asyncio
import base64
import json

import httpx
import pytest

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.business_services.goals import GoalEdit, GoalService
from siada.services.proactive.business_services.journal import JournalService
from siada.services.proactive.business_services.writes import insert_business_row, update_business_row
from siada.services.proactive.db.journal_db import CloudJournalDBService, JournalSQL, SQLiteJournalDBService, read_all_pages
from siada.services.proactive.models import Goal, ProactiveError
from siada.services.proactive.production_logging import application_file_snapshot
from siada.services.proactive.reviews import DailyReviewGenerate
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from tests.fixtures.compaction_images import png_data_url, synthetic_images


def test_cloud_production_uses_object_storage_for_topic_markdown(tmp_path, monkeypatch):
    calls = []
    goal = {"id": 1, "title": "Goal without cloud plans"}
    topic = {"id": 2, "name": "Topic", "content_path": "journal/old", "has_interactive_page": 0}

    def request(method, path, body):
        calls.append((method, path, body))
        if method == "PUT":
            assert body == {"content": "# New body", "expectedReference": topic["content_path"]}
            return {"affectedRows": 1}
        if method == "GET":
            return {"content": "# Old body"}
        if body["resultMode"] == "one":
            return {"row": topic}
        return {"rows": [goal] if "FROM goals" in body["sql"] else []}

    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    storage.initialize()
    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    snapshot = application_file_snapshot(storage, "goal")
    assert {item["field"] for item in snapshot.values()} == {"overview_plan_path", "detailed_plan_path"}
    calls_before = len(calls)
    assert not application_file_snapshot(storage, "topic")
    storage.verify_files()
    assert len(calls) == calls_before

    database = ApplicationDatabase(ProactiveRunRuntime(storage), {"application_type": "topic"}, {})
    current = database.execute({"operation": "get", "table": "topics", "id": 2})
    assert current["content"] == "# Old body"
    saved = database.execute({"operation": "save_topic_content", "table": "topics", "id": 2,
                              "content": "# New body", "expected_reference": current["row"]["content_path"]})
    assert saved["_changed_topic_ids"] == [2]
    assert calls[-1][:2] == ("PUT", "/topics/2/content")


def test_cloud_goal_writes_ignore_plan_references_before_validation(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    writes = []
    row = Goal(title="Synthetic goal").model_dump(exclude={"overview_plan_path", "detailed_plan_path"})

    def request(method, path, body):
        assert (method, path) == ("POST", "/execute")
        if body["resultMode"] == "write":
            writes.append(body["sql"])
            return {"affectedRows": 1, "id": 7}
        if body["resultMode"] == "all":
            return {"rows": []}
        return {"row": {"id": 7, **row}}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    paths = {"overview_plan_path": "relative/missing.md", "detailed_plan_path": {"ignored": True}}
    goal = storage.create("goals", {"title": row["title"], **paths})
    assert all(goal[key] is None for key in paths)
    assert len(writes) == 1 and all(key not in writes[0] for key in paths)
    assert storage.update("goals", 7, paths, expected_row_version=goal["row_version"]) == goal
    assert len(writes) == 1

    local = ProactiveStorage(tmp_path / "sqlite")
    local.initialize()
    with pytest.raises(ProactiveError) as failure:
        local.create("goals", {"title": row["title"], "overview_plan_path": paths["overview_plan_path"]})
    assert failure.value.code == "invalid_file_path"


def test_cloud_goal_list_survives_delete_between_page_ids_and_details(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)

    def request(method, path, body):
        assert (method, path) == ("POST", "/execute")
        if body["resultMode"] == "scalar":
            return {"value": 1}
        if "AS anchor_todo_id" in body["sql"]:
            return {"rows": [{"id": 7, "anchor_todo_id": None}]}
        return {"rows": []}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    runtime = ProactiveRunRuntime(storage)
    goals = GoalService(storage, JournalService(runtime))
    result = goals.listing()
    assert result["items"] == []
    with pytest.raises(ProactiveError) as failure:
        goals.detail(7)
    assert (failure.value.code, failure.value.status) == ("object_not_found", 404)


@pytest.mark.parametrize("parent_id", [7, 8, None], ids=["unchanged", "moved", "deleted"])
def test_cloud_goal_cards_check_todo_ownership_in_existing_responses(tmp_path, monkeypatch, parent_id):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    goals = GoalService(storage, JournalService(ProactiveRunRuntime(storage)))
    calls = []
    todo = {"id": 11, "parent_id": parent_id, "title": "Todo", "status": "todo"}
    responses = [
        ("SELECT DISTINCT g.id", [{"id": 7, "row_version": 3}]),
        ("AS card_goal_id", []),
        ("SELECT p.id,p.parent_id,p.status", [{"id": 11, "parent_id": 7, "status": "todo"}]),
        ("WHERE p.id IN", [todo] if parent_id is not None else []),
    ]

    def request(method, path, body):
        assert (method, path, body["resultMode"]) == ("POST", "/execute", "all")
        sql_fragment, rows = responses[len(calls)]
        assert sql_fragment in body["sql"]
        calls.append(body)
        return {"rows": rows}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    if parent_id == 7:
        card, = goals.listing(cards=True)["items"]
        assert card["todos"] == [todo]
        assert card["next_offset"] is None
    else:
        with pytest.raises(ProactiveError) as failure:
            goals.listing(cards=True)
        assert (failure.value.code, failure.value.status) == ("version_conflict", 409)
    assert len(calls) == len(responses)


@pytest.mark.parametrize("second_version", [3, 4], ids=["same-version", "mixed-versions"])
def test_cloud_goal_todos_check_each_batch_without_extra_version_requests(tmp_path, monkeypatch, second_version):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    goals = GoalService(storage, JournalService(ProactiveRunRuntime(storage)))
    calls = []

    def request(method, path, body):
        assert (method, path, body["resultMode"]) == ("POST", "/execute", "all")
        assert "g.row_version AS goal_version" in body["sql"]
        _, limit, offset = body["params"]
        calls.append((limit, offset))
        if limit == 2:
            raise ProactiveError("journal_result_too_large", "Fixture splits the page.", 413)
        return {"rows": [{"id": offset + 1, "goal_version": 3 if offset == 10 else second_version}]}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    if second_version == 3:
        assert goals.card_todos(7, version=3, limit=2, offset=10) == {
            "items": [{"id": 11}, {"id": 12}], "next_offset": 12,
        }
    else:
        with pytest.raises(ProactiveError) as failure:
            goals.card_todos(7, version=3, limit=2, offset=10)
        assert (failure.value.code, failure.value.status) == ("version_conflict", 409)
    assert calls == [(2, 10), (1, 10), (1, 11)]


def test_cloud_business_writes_use_persisted_columns_and_guard_the_previous_version():
    calls = []

    def request(method, path, body):
        calls.append((method, path, body))
        return {"affectedRows": 1, "id": 7} if "returning" in body else {"affectedRows": 0}

    db = CloudJournalDBService(request)
    assert insert_business_row(db, "goals", {
        "title": "Synthetic goal", "overview_plan_path": None, "detailed_plan_path": None,
    }) == 7
    assert calls[-1][2]["sql"] == "INSERT INTO goals (title) VALUES (?) RETURNING id"

    with pytest.raises(ProactiveError) as failure:
        update_business_row(db, "goal_progress", 7, {
            "progress_type": "todo", "title": "Synthetic todo", "estimated_hours": 1.5,
            "created_at": "2026-12-09 12:00:00", "row_version": 3,
        })
    assert failure.value.code == "version_conflict"
    assert calls[-1][2]["sql"] == "UPDATE goal_progress SET title=?,row_version=? WHERE id=? AND row_version=?"
    assert calls[-1][2]["params"] == ["Synthetic todo", 3, 7, 2]


def test_cloud_goal_completion_writes_only_the_versioned_goal(tmp_path, monkeypatch):
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    goals = GoalService(storage, JournalService(ProactiveRunRuntime(storage)))
    row = {
        "id": 7,
        **Goal(title="Synthetic goal", lifecycle="active", updated_at="2026-01-01 00:00:00").model_dump(),
    }
    writes = []

    def request(method, path, body):
        assert (method, path) == ("POST", "/execute")
        mode = body["resultMode"]
        if mode == "one":
            return {"row": dict(row)}
        if mode == "scalar":
            assert body["sql"] == "SELECT min(id) FROM goal_progress WHERE parent_id=?"
            return {"value": None}
        if mode == "all":
            assert "FROM goals g" in body["sql"]
            assert "g.source_type AS goal_source_type" in body["sql"]
            return {"rows": [{**{f"goal_{key}": value for key, value in row.items()},
                              "goal_source_type": "shared", "goal_collaborator": "alice",
                              "goal_collaboration_source_id": 2,
                              "todo_id": None, "tag_id": None, "relation_id": None, "relation_entry_id": None}]}
        assert mode == "write"
        assert body["sql"] == "UPDATE goals SET lifecycle=?,row_version=?,updated_at=? WHERE id=? AND row_version=?"
        lifecycle, new_version, updated_at, goal_id, previous_version = body["params"]
        assert (lifecycle, goal_id, previous_version) == ("completed", 7, row["row_version"])
        writes.append(body)
        row.update(lifecycle=lifecycle, updated_at=updated_at, row_version=new_version)
        return {"affectedRows": 1}

    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    command = GoalEdit(lifecycle="completed", expected_row_version=row["row_version"])
    saved = goals.edit(7, command)
    assert saved["goal"]["source_type"] == "shared"
    assert saved["goal"]["lifecycle"] == "completed"
    assert saved["goal"]["row_version"] == command.expected_row_version + 1
    with pytest.raises(ProactiveError) as failure:
        goals.edit(7, command)
    assert failure.value.code == "version_conflict"
    assert len(writes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("needs_question", [False, True])
async def test_cloud_text_save_reads_archived_history_and_persists_through_http(tmp_path, monkeypatch, needs_question):
    monkeypatch.setattr("siada.services.proactive.business_services.journal.get_conf_value",
                        lambda key, default: True if key == "journal.followup_before_save" else default)
    fixture = ProactiveStorage(tmp_path / "fixture")
    fixture.initialize()
    timestamp = "2026-12-09 12:00:00"
    key = "journal/synthetic-recording"
    archive = {"messages": [
        {"role": "user", "content": "History", "sequence": 1, "created_at": timestamp},
        {"role": "assistant", "content": "What changed?", "sequence": 2, "created_at": timestamp},
    ], "sourceIds": []}
    archives = {1: archive}
    posts = []
    with fixture.transaction() as db:
        db.write("INSERT INTO entries(record_type,content,tags,recording_session_path,create_time) VALUES (?,?,?,?,?)",
                 ("organized", "History", "[]", key, timestamp))

    def request(method, path, body):
        if method == "GET":
            if path.endswith("/attachment?metadata=true"):
                raise ProactiveError("attachment_not_found", "这条记录没有附件。", 404)
            resource, _, query = path.partition("?")
            assert resource.endswith("/recording")
            result = archives[int(resource.split("/")[2])]
            if query == "includeAttachment=true":
                return {**result, "attachment": None}
            assert not query
            return result
        if path == "/entries":
            posts.append(body)
            fields = dict(body["entry"])
            fields["recording_session_path"] = key if body["archive"] else None
            fields = fixture._sql_values("entries", fields)
            sql = f"INSERT INTO entries ({','.join(fields)}) VALUES ({','.join('?' for _ in fields)}) RETURNING id"
            with fixture.transaction() as db:
                entry_id = db.write(sql, tuple(fields.values()), returning="id")["id"]
                entry = db.one("SELECT * FROM entries WHERE id=?", (entry_id,))
            if body["archive"]:
                archives[entry_id] = body["archive"]
            return {"row": entry}

        assert path == "/execute"
        sql = body["sql"].replace("json_length(", "json_array_length(")
        mode = body["resultMode"]
        params = body["params"]
        with fixture.transaction(write=mode == "write") as db:
            if mode == "write":
                assert sql == "UPDATE entries SET occurred_time=? WHERE id=?"
                return db.write(sql, params)
            if mode == "all":
                return {"rows": db.all(sql, params)}
            if mode == "one":
                return {"row": db.one(sql, params)}
            return {"value": db.scalar(sql, params)}

    async def model(phase, messages, current_time, *, recent_records, **kwargs):
        if phase in {"deciding", "question"}:
            assert recent_records[0]["messages"] == archive["messages"]
        if phase == "deciding":
            return {"needsQuestion": needs_question}
        if phase == "question":
            if len(messages) == 1:
                return {"question": "What did you learn?"}
            return {"content": "Organized text", "occurred_time": timestamp}
        assert phase == "time"
        return {"occurred_time": timestamp}

    monkeypatch.setattr("siada.services.proactive.business_services.journal.configured_model", model)
    monkeypatch.setattr("siada.internal.services.journal_cloud.JournalDatabaseTransport", lambda **_: request)
    services = ProactiveWebServices(tmp_path / "client", enable_cloud=True)
    try:
        await services.initialize()
        services.journal.production = None
        services.runtime.start()
        app = create_app(locate_public_directory(), 80, lambda: {}, services.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers={"Origin": "http://localhost"}) as client:
            payload = {"requestId": "synthetic-cloud-save", "content": "New text"}
            response = await client.post("/api/entries", json=payload)
            assert response.status_code == 201, response.json()
            receipt = response.json()
            run_url = f"/api/recording-runs/{receipt['runId']}"

            async def wait_for_status(status):
                async with asyncio.timeout(3):
                    while True:
                        snapshot = (await client.get(run_url)).json()
                        if snapshot["status"] == status:
                            return snapshot
                        assert snapshot["status"] != "error", snapshot["error"]
                        await asyncio.sleep(0.01)

            if needs_question:
                assert receipt["entry"] is None
                pending = await wait_for_status("awaiting")
                reply = await client.post(f"{run_url}/answers", json={
                    "requestId": "synthetic-answer", "inputSequence": pending["inputSequence"],
                    "interactionId": pending["question"]["interactionId"], "answer": "I learned a useful method.",
                })
                assert reply.is_success, reply.json()
            else:
                assert receipt["entry"]["id"] == 2

            completed = await wait_for_status("complete")
            assert completed["result"]["entry"]["id"] == 2
            detail = await client.get("/api/entries/2")
            assert detail.status_code == 200, detail.json()
            assert detail.json()["entry"]["occurred_time"] == timestamp
            if needs_question:
                assert detail.json()["entry"]["record_type"] == "organized"
                assert [m["role"] for m in posts[0]["archive"]["messages"]] == ["user", "assistant", "user"]
            assert (await client.post("/api/entries", json=payload)).json()["runId"] == receipt["runId"]
        assert len(posts) == 1
        assert not services.runtime.storage.path.exists()
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_cloud_daily_review_reads_recording_archives(tmp_path, monkeypatch):
    fixture = ProactiveStorage(tmp_path / "fixture")
    fixture.initialize()
    day = "2026-12-09"
    timestamp = f"{day} 12:00:00"
    calls = []
    goal = fixture.create("goals", {"title": "Related goal"})
    with fixture.transaction() as db:
        for record_type, content, key in [
            ("raw", "Original note", None),
            ("organized", "Organized note", "journal/source-archive"),
            ("organized", "Separate note", "journal/separate-archive"),
        ]:
            db.write("INSERT INTO entries(record_type,content,recording_session_path,create_time) VALUES (?,?,?,?)",
                     (record_type, content, key, timestamp))
        db.write("INSERT INTO reviews(review_type,start_date,end_date,content,create_time) VALUES (?,?,?,?,?)",
                 ("daily", day, day, "# Existing daily review\n\n[First](#journal/1) [Again](#journal/1)", timestamp))
        for entry_id in (2, 1, 3):
            db.write("INSERT INTO application_entry_relations"
                     "(application_type,application_id,entry_id,created_at,updated_at) VALUES ('review',1,?,?,?)",
                     (entry_id, timestamp, timestamp))
        db.write("INSERT INTO application_entry_relations"
                 "(application_type,application_id,entry_id,created_at,updated_at) VALUES ('goal',?,1,?,?)",
                 (goal["id"], timestamp, timestamp))

    def request(method, path, body):
        calls.append((path, body["sql"] if body else None))
        if method == "GET":
            entry_id = {"/entries/2/recording": 2, "/entries/3/recording": 3}[path]
            return {"sourceIds": [1, 2] if entry_id == 2 else [], "messages": [
                {"role": "user", "content": f"Original text {entry_id}"},
                {"role": "assistant", "content": "Follow-up"},
            ]}
        assert (method, path) == ("POST", "/execute")
        sql, params, mode = body["sql"], body["params"], body["resultMode"]
        assert "json_each" not in sql
        with fixture.transaction(write=False) as db:
            return {{"all": "rows", "one": "row", "scalar": "value"}[mode]: getattr(db, mode)(sql, params)}

    monkeypatch.setattr("siada.internal.services.journal_cloud.JournalDatabaseTransport", lambda **_: request)
    services = ProactiveWebServices(tmp_path / "client", enable_cloud=True)
    try:
        await services.initialize()
        services.runtime.start()
        app = create_app(locate_public_directory(), 80, lambda: {}, services.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            dates = await client.get("/api/reviews/daily/dates", params={"start_date": day, "end_date": day})
            assert dates.status_code == 200, dates.json()
            assert dates.json() == {"dates": [day]}
            assert len(calls) == 1 and calls[0][1].startswith("SELECT start_date FROM reviews")
            listing = await client.get("/api/reviews?review_type=daily")
            assert listing.status_code == 200, listing.json()
            assert [item["start_date"] for item in listing.json()["items"]] == [day]
            detail = await client.get("/api/reviews/1")
            assert detail.status_code == 200, detail.json()
            assert detail.json()["statistics"]["entries"] == 2
            assert detail.json()["statistics"]["goals"] == 1
            assert detail.json()["source_entry_ids"] == [2, 1, 3]
            assert [entry["id"] for entry in detail.json()["sources"]] == [2, 1, 3]
            calls.clear()
            by_date = await client.get("/api/reviews/daily/by-date", params={"date": day})
            assert by_date.json() == {"review": detail.json()}
            assert [path for path, _ in calls if path != "/execute"] == ["/entries/2/recording", "/entries/3/recording"]
            assert len([sql for path, sql in calls if path == "/execute"]) == 5
            assert not any("recording_session_path FROM entries" in (sql or "") for _, sql in calls)
            sources = await client.get(f"/api/reviews/generation-sources?review_type=daily&date={day}")
            assert sources.status_code == 200, sources.json()
            assert {item["id"] for item in sources.json()["items"]} == {1, 2, 3}
        snapshot = await services.runtime.call(services.reviews.prepare_daily, DailyReviewGenerate(date=day))
        assert snapshot["user_messages"] == {"2": ["Original text 2"], "3": ["Original text 3"]}
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("direct", [False, True])
async def test_cloud_markdown_upload_and_archive_through_web(tmp_path, monkeypatch, synthetic_images, direct):
    key = "journal/6b722102-a23b-47dd-bae0-924050036f96"
    image = synthetic_images["flat"]
    original = "![chart](attachment:0)\n![again](attachment:0)"
    allow_organization = asyncio.Event()
    captured = {}
    database = ProactiveStorage(tmp_path / "fixture")
    database.initialize()

    def request(method, path, body):
        if path == "/entries/import":
            assert "imageRefs" not in body
            assert body["content"] == original
            assert [base64.b64decode(data) for data in body["images"]] == [image.read_bytes()]
            with database.transaction() as db:
                db.write("INSERT INTO entries(record_type,content,tags,images,create_time) VALUES(?,?,?,?,?)",
                         ("raw", original, "[]", json.dumps([key]), body["create_time"]))
            return {"id": 1}
        if method == "GET" and path == "/entries/1/recording?includeAttachment=true":
            return {**json.loads(json.dumps(captured["archive"])), "attachment": None}
        if method == "PUT" and path == "/entries/1/recording":
            assert body["archive"]["messages"][0]["images"] == [0]
            captured["archive"] = body["archive"]
            captured["archive"]["messages"][0]["images"] = [key]
            with database.transaction() as db:
                db.write("UPDATE entries SET record_type='organized',content=?,recording_session_path=? WHERE id=1",
                         (body["content"], "journal/session"))
            return {"id": 1}
        if path.endswith("/attachment?metadata=true"):
            raise ProactiveError("attachment_not_found", "No attachment", 404)
        if path.startswith("/entries/1/images/"):
            return {"data": base64.b64encode(image.read_bytes()).decode()}
        assert path == "/execute"
        with database.transaction(write=False) as db:
            sql = body["sql"].replace("json_length(", "json_array_length(")
            if body["resultMode"] == "one":
                return {"row": db.one(sql, body["params"])}
            if body["resultMode"] == "all":
                return {"rows": db.all(sql, body["params"])}
            return {"value": db.scalar(sql, body["params"])}

    async def model(phase, messages, current_time, **kwargs):
        assert messages[0]["images"][0].startswith("data:image/")
        await allow_organization.wait()
        if phase == "deciding":
            return {"needsQuestion": False}
        return {"content": "Organized chart", "occurred_time": None}

    monkeypatch.setattr("siada.internal.services.journal_cloud.JournalDatabaseTransport", lambda **_: request)
    services = ProactiveWebServices(tmp_path / "client", enable_cloud=True)
    try:
        await services.initialize()
        services.journal.model = model
        services.journal.production = None
        services.runtime.start()
        app = create_app(locate_public_directory(), 80, lambda: {}, services.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost",
                                     headers={"Origin": "http://localhost"}) as client:
            response = await client.post("/api/entries/with-images", json={
                "requestId": "test-cloud-markdown", "content": original,
                "images": [png_data_url(image)],
                **({"saveMode": "raw"} if direct else {}),
            })
            assert response.status_code == 201, response.text
            receipt = response.json()
            image_url, = receipt["entry"]["images"]
            assert (await client.get(image_url)).content == image.read_bytes()
            if direct:
                assert "runId" not in receipt
                fresh = JournalService(ProactiveRunRuntime(ProactiveStorage(tmp_path / "other-device", enable_cloud=True)))
                restored = fresh.detail(1)
                assert restored["entry"]["record_type"] == "raw"
                assert restored["entry"]["content"] == original
                assert restored["images"] == [image_url]
                assert restored["recording"] is None
                return
            pending = (await client.get("/api/entries/1")).json()
            assert pending["recording"]["messages"][0]["images"] == pending["images"] == [image_url]
            assert services.journal.snapshot(receipt["runId"])["messages"][0]["images"][0].startswith(
                "/api/recording-images/"
            )
            allow_organization.set()
            async with asyncio.timeout(5):
                while True:
                    run = services.journal.snapshot(receipt["runId"])
                    if run["status"] == "complete":
                        break
                    assert run["status"] != "error", run
                    await asyncio.sleep(0.01)
            detail = (await client.get("/api/entries/1")).json()
            assert detail["entry"]["images"] == [image_url]
            assert detail["recording"]["messages"][0]["images"] == [image_url]
            assert "markdownImport" not in detail
            assert detail["entry"]["content"] == "Organized chart"
            fresh = JournalService(ProactiveRunRuntime(ProactiveStorage(tmp_path / "other-device", enable_cloud=True)))
            restored = fresh.detail(1)
            assert restored["recording"]["messages"][0]["images"] == [image_url]
            assert restored["recording"]["messages"][0]["content"] == original
            assert fresh.cloud_image(1, key.split("/")[-1])[0] == image.read_bytes()
    finally:
        await services.close()


def test_journal_transaction_result_shapes(tmp_path):
    storage = ProactiveStorage(tmp_path, enable_cloud=False)
    storage.initialize()
    note = "An author's note with :named and ?"

    with storage.transaction() as db:
        assert isinstance(db, SQLiteJournalDBService)
        assert db.scalar("SELECT count(*) FROM entries") == 0
        assert db.scalar("SELECT id FROM entries") is None
        assert db.one("SELECT * FROM entries") is None
        assert db.all("SELECT * FROM entries") == []
        inserted = db.write(
            JournalSQL(
                sqlite="INSERT INTO entries(record_type,content,tags,create_time) "
                       "VALUES ('raw',:content,'[]','2026-01-01 10:00:00') RETURNING id",
                mysql="INSERT INTO journal_entries (content) VALUES (:content)",
            ),
            {"content": note},
            returning="id",
        )
        assert inserted == {"affectedRows": 1, "id": 1}
        assert db.write(
            "INSERT INTO tags(name,create_time,updated_at) VALUES (?,?,?) RETURNING id,name",
            ("Label", "2026-01-01 10:00:00", "2026-01-01 10:00:00"),
            returning="row",
        ) == {"affectedRows": 1, "row": {"id": 1, "name": "Label"}}
        assert db.write("UPDATE entries SET content=? WHERE id=?", (note, 999)) == {"affectedRows": 0}
        assert db.write("UPDATE entries SET content=? WHERE id=?", (note, inserted["id"])) == {"affectedRows": 1}
        assert db.scalar("SELECT content FROM entries WHERE id=?", (inserted["id"],)) == note

    with storage.transaction(write=False) as db:
        sql = "SELECT id AS entry_id, content AS body FROM entries"
        assert db.one(sql) == {"entry_id": 1, "body": note}
        rows = "WITH RECURSIVE ids(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM ids WHERE n<202) SELECT n FROM ids ORDER BY n"
        assert db.one(rows) == {"n": 1}
        assert db.all(rows, max_rows=201) == [{"n": n} for n in range(1, 202)]
        assert db.all(rows, max_rows=0) == []


def test_journal_write_result_precedes_commit(tmp_path):
    storage = ProactiveStorage(tmp_path, enable_cloud=False)
    storage.initialize()
    notifications = []
    storage.on_application_commit = lambda: notifications.append("committed")

    with pytest.raises(RuntimeError, match="rollback"):
        with storage.transaction() as db:
            result = db.write(
                "INSERT INTO tags(name,create_time,updated_at) VALUES (?,?,?) RETURNING id",
                ("Label", "2026-01-01 10:00:00", "2026-01-01 10:00:00"),
                returning="id",
            )
            assert result == {"affectedRows": 1, "id": 1}
            assert db.scalar("SELECT count(*) FROM tags") == 1
            assert not notifications
            raise RuntimeError("rollback")

    with storage.transaction(write=False) as db:
        assert db.scalar("SELECT count(*) FROM tags") == 0
    assert not notifications


@pytest.mark.asyncio
async def test_cloud_selection_does_not_open_sqlite(tmp_path, monkeypatch):
    def unexpected_sqlite(*args, **kwargs):
        pytest.fail("Cloud storage must not open SQLite")

    monkeypatch.setattr("siada.services.proactive.db.journal_db.sqlite3.connect", unexpected_sqlite)
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    storage.initialize()
    cloud_db = storage._open_journal_db()
    assert isinstance(cloud_db, CloudJournalDBService)
    monkeypatch.setattr(storage, "_open_journal_db", lambda: cloud_db)
    with storage.transaction(write=False) as db:
        assert db is cloud_db

    services = ProactiveWebServices(tmp_path, enable_cloud=True)
    try:
        await services.initialize()
        assert not storage.path.exists()
    finally:
        await services.close()


def test_cloud_operations_map_all_methods_to_independent_requests(tmp_path, monkeypatch):
    requests = []
    results = {
        "scalar": {"value": 1}, "one": {"row": {"id": 1}}, "all": {"rows": [{"id": 1}]},
        "write": {"affectedRows": 1, "id": 1}, "queryAgent": {"rows": [], "truncated": False},
    }

    def request(method, path, body):
        requests.append((method, path, body))
        if path.startswith("/schema"):
            return {"columns": [{"name": "id"}]}
        if path == "/entries/1/recording":
            assert method == "GET" and body is None
            return {"sourceIds": [2], "messages": [{"role": "user", "content": "source"}]}
        assert path == "/execute"
        return results[body["resultMode"]]

    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    notifications = []
    storage.on_application_commit = lambda: notifications.append("committed")
    with storage.transaction() as db:
        assert db.table_info("tags") == [{"name": "id"}]
        assert db.scalar(JournalSQL(sqlite="unused", mysql="SELECT COUNT(*) FROM tags")) == 1
        assert db.one("SELECT id FROM tags WHERE id=:id", {"id": 1}) == {"id": 1}
        assert db.all("SELECT id FROM tags", max_rows=1) == [{"id": 1}]
        assert db.write("INSERT INTO tags(name) VALUES (?)", ("note",), returning="id")["id"] == 1
        assert db.query_agent("SELECT id FROM tags", (), tables={"tags"})["rows"] == []
        assert db.recording(1)["sourceIds"] == [2]
        assert not notifications
    assert notifications == ["committed"]
    assert [path for _, path, _ in requests] == ["/schema?table=tags"] + ["/execute"] * 5 + ["/entries/1/recording"]
    assert requests[1][2]["sql"] == "SELECT COUNT(*) FROM tags"
    assert requests[2][2]["params"] == {"id": 1}
    assert requests[3][2]["maxRows"] == 1
    assert requests[4][2]["returning"] == "id"
    assert requests[5][2]["tables"] == ["tags"]


def test_cloud_listing_reads_attachment_metadata_in_one_sql_request(tmp_path, monkeypatch):
    fixture = ProactiveStorage(tmp_path / "fixture")
    fixture.initialize()
    ids = [fixture.create("entries", {"content": f"Card {number}"})["id"] for number in range(20)]
    topic = fixture.create("topics", {"name": "Topic"})
    goal = fixture.create("goals", {"title": "Goal"})
    todo = fixture.create("goal_progress", {"title": "Todo", "parent_id": goal["id"], "progress_type": "todo"},
                          expected_versions={("goals", goal["id"]): goal["row_version"]})
    fixture.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": ids[-1]})
    fixture.relate({"application_type": "todo", "application_id": todo["id"], "entry_id": ids[-1]},
                   expected_versions={
                       ("goals", goal["id"]): fixture.get("goals", goal["id"])["row_version"],
                       ("goal_progress", todo["id"]): todo["row_version"],
                   })
    with fixture.transaction() as db:
        db.write("INSERT INTO captured_notes VALUES (?, ?, ?, ?, ?, ?)",
                 (ids[-1], "fixture", "file", "note.txt", "text/plain", b"attachment"))

    requests = []

    def execute(method, path, body):
        assert (method, path) == ("POST", "/execute")
        sql = body["sql"]
        params = body["params"]
        requests.append((sql, params))
        with fixture.transaction(write=False) as db:
            if body["resultMode"] == "scalar":
                return {"value": db.scalar(sql, params)}
            assert body["resultMode"] == "all"
            rows = db.all(sql, params)
            if "FROM application_entry_relations" in sql:
                rows.append({"entry_id": ids[-1], "application_type": "topic", "application_id": topic["id"] + 1})
            return {"rows": rows}

    cloud = ProactiveStorage(tmp_path / "cloud", enable_cloud=True)
    monkeypatch.setattr(cloud, "_open_journal_db", lambda: CloudJournalDBService(execute))
    listing = JournalService(ProactiveRunRuntime(cloud)).listing(limit=20)
    assert len(listing["items"]) == 20
    assert [item["attachment"] for item in listing["items"] if "attachment" in item] == [
        {"kind": "file", "name": "note.txt", "media_type": "text/plain"},
    ]
    assert len(requests) == 8
    [attachment_query] = [(sql, params) for sql, params in requests if "FROM captured_notes" in sql]
    assert attachment_query[0].startswith("SELECT entry_id,kind,name,media_type FROM captured_notes")
    assert set(attachment_query[1]) == set(ids)


def test_cloud_pagination_retries_an_oversized_page_at_the_same_offset():
    entries = [{"id": entry_id} for entry_id in range(1, 351)]
    pages = []

    def request(method, path, body):
        assert (method, path) == ("POST", "/execute")
        assert body["sql"] == "SELECT id FROM topics ORDER BY id LIMIT ? OFFSET ?"
        size, offset = body["params"]
        pages.append((size, offset))
        if (size, offset) == (200, 200):
            raise ProactiveError("journal_result_too_large", "Result too large.", 422)
        return {"rows": entries[offset:offset + size]}

    assert read_all_pages(CloudJournalDBService(request), "SELECT id FROM topics ORDER BY id") == entries
    assert pages == [(200, 0), (200, 200), (100, 200), (100, 300)]


@pytest.mark.parametrize("prior_write_succeeded", [False, True])
def test_cloud_operation_reports_previous_write_when_a_later_step_fails(
    tmp_path, monkeypatch, prior_write_succeeded,
):
    requests = []

    def request(method, path, body):
        requests.append(path)
        if body["params"] == ["first"]:
            return {"affectedRows": 1}
        raise ProactiveError("constraint_violation", "write failed", 409)

    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    notifications = []
    storage.on_application_commit = lambda: notifications.append("committed")
    with pytest.raises(ProactiveError) as failure:
        with storage.transaction() as db:
            if prior_write_succeeded:
                db.write("INSERT INTO tags(name) VALUES (?)", ("first",))
            storage._local.pending_requests["test"] = {}
            db.write("INSERT INTO tags(name) VALUES (?)", ("bad",))
    assert failure.value.code == "constraint_violation"
    assert "test" not in storage._requests
    assert notifications == (["committed"] if prior_write_succeeded else [])
    assert requests == ["/execute"] * (2 if prior_write_succeeded else 1)


def test_cloud_read_only_context_rejects_writes_locally(tmp_path, monkeypatch):
    def request(*args):
        pytest.fail("Read-only context must not send a write")

    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(request))
    with storage.transaction(write=False) as db, pytest.raises(ProactiveError) as failure:
        db.write("INSERT INTO tags(name) VALUES (?)", ("note",))
    assert failure.value.code == "journal_read_only"


@pytest.mark.parametrize("override", [None, "https://dev.example/"])
def test_collaborator_search_and_send_use_one_origin(monkeypatch, override):
    journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")
    monkeypatch.setattr(journal_cloud, "_DEFAULT_ORIGIN", "https://default.example")
    monkeypatch.delenv("SIADA_JOURNAL_SERVER_URL", raising=False)
    if override:
        monkeypatch.setenv("SIADA_JOURNAL_SERVER_URL", override)
    origin = "https://dev.example" if override else "https://default.example"

    async def authenticate():
        return "alice", "synthetic-token"

    def respond(request):
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        if request.method == "GET":
            assert request.url == origin + "/siada/cli/journal/collaborators/search?keyword=bo&limit=8"
            return httpx.Response(200, json={"items": [{"user_id": "bob", "name": "Bob"}]})
        assert request.method == "POST"
        assert request.url == origin + "/siada/cli/journal/progress/17/collaboration"
        return httpx.Response(503, json={"error": "directory_unavailable"})

    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        db = CloudJournalDBService(journal_cloud.JournalDatabaseTransport(client=client))
        assert db.search_collaborators("bo", 8)["items"][0]["user_id"] == "bob"
        with pytest.raises(ProactiveError) as failure:
            db.share_todo(17, "bob")
        assert failure.value.code == "directory_unavailable"


@pytest.mark.parametrize("lose_response", [False, True])
def test_cloud_transport_authenticates_writes_and_does_not_retry(monkeypatch, lose_response):
    journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")

    async def authenticate():
        return "alice", "synthetic-token"

    calls = []

    def respond(request):
        calls.append(request)
        assert request.url == "https://journal.example/siada/cli/journal/execute"
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        assert request.headers["X-Siada-User-ID"] == "alice"
        assert request.read() == b'{"sql":"INSERT INTO tags(name) VALUES (?)","params":["note"],"resultMode":"write"}'
        if lose_response:
            raise httpx.ReadTimeout("response lost", request=request)
        return httpx.Response(200, json={"affectedRows": 1})

    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    monkeypatch.setattr(journal_cloud, "_base_url", lambda: "https://journal.example")
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(journal_cloud.httpx, "request", client.request)
        db = CloudJournalDBService(journal_cloud.JournalDatabaseTransport())
        if lose_response:
            with pytest.raises(ProactiveError) as failure:
                db.write("INSERT INTO tags(name) VALUES (?)", ("note",))
            assert failure.value.code == "journal_commit_unknown"
        else:
            assert db.write("INSERT INTO tags(name) VALUES (?)", ("note",)) == {"affectedRows": 1}
    assert len(calls) == 1


@pytest.mark.parametrize(("status", "code", "message"), [
    (400, "invalid_journal_user_id", "缺少有效的域账号"),
    (403, "journal_user_id_mismatch", "域账号与登录身份不一致"),
    (403, "internal_identity_required", "不在云端记事本的开放范围内"),
    (503, "identity_service_unavailable", "暂时无法验证"),
])
def test_cloud_transport_preserves_authentication_errors_on_write(monkeypatch, status, code, message):
    journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")

    async def authenticate():
        return "alice", "synthetic-token"

    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    monkeypatch.setattr(journal_cloud, "_base_url", lambda: "https://journal.example")
    transport = httpx.MockTransport(lambda request: httpx.Response(status, json={"error": code}))
    with httpx.Client(transport=transport) as client:
        db = CloudJournalDBService(journal_cloud.JournalDatabaseTransport(client=client))
        with pytest.raises(ProactiveError, match=message) as failure:
            db.write("INSERT INTO tags(name) VALUES (?)", ("note",))
    assert (failure.value.status, failure.value.code) == (status, code)


def test_cloud_transport_retries_once_after_401_invalid_token(monkeypatch):
    journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")

    tokens = iter(["stale-token", "fresh-token"])
    invalidations = []

    async def authenticate():
        return "alice", next(tokens)

    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    monkeypatch.setattr(
        "siada.internal.services.idaas.auth_store.invalidate_access_token",
        lambda: invalidations.append(True),
    )
    monkeypatch.setattr(journal_cloud, "_base_url", lambda: "https://journal.example")

    seen_auth = []

    def respond(request):
        seen_auth.append(request.headers["Authorization"])
        if request.headers["Authorization"] == "Bearer stale-token":
            return httpx.Response(401, json={"error": "invalid_token"})
        return httpx.Response(200, json={"rows": [{"id": 1}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        db = CloudJournalDBService(journal_cloud.JournalDatabaseTransport(client=client))
        assert db.all("SELECT id FROM entries") == [{"id": 1}]

    assert invalidations == [True]
    assert seen_auth == ["Bearer stale-token", "Bearer fresh-token"]