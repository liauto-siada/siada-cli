"""Manual topic content saves use real transactional storage without models."""

from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.db.journal_db import CloudJournalDBService, SQLiteJournalDBService
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.business_services.topics import TopicContentEdit, TopicPreviewBatch, TopicService


@pytest.fixture
def topics(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    topic = storage.create("topics", {"name": "Original"})
    storage.publish_file("topics", topic["id"], "content", "# Original\n\nExisting text.")
    return TopicService(storage), topic["id"]


def edit_body(snapshot, **changes):
    return TopicContentEdit(
        **{"name": snapshot["topic"]["name"], "content": snapshot["content"],
           "expected_name": snapshot["topic"]["name"],
           "expected_updated_at": snapshot["topic"]["updated_at"],
           "expected_content_hash": snapshot["contentHash"], **changes}
    )


def test_save_title_and_body_preserves_identity_and_sources(topics):
    service, topic_id = topics
    storage = service.storage
    entry = storage.create("entries", {"content": "Original source"})
    storage.relate({"application_type": "topic", "application_id": topic_id, "entry_id": entry["id"]})
    before = service.content(topic_id)
    saved = service.save_content(topic_id, edit_body(before, name="Edited", content="# Edited\n\nUser text."))
    assert saved["topic"]["id"] == topic_id
    assert saved["topic"]["name"] == "Edited"
    assert saved["topic"]["create_time"] == before["topic"]["create_time"]
    assert saved["content"] == "# Edited\n\nUser text."
    assert saved["sourceIds"] == [str(entry["id"])]
    assert storage.get("entries", entry["id"])["content"] == entry["content"]
    assert Path(saved["topic"]["content_path"]).name == "Edited.md"
    assert not Path(before["topic"]["content_path"]).exists()
    storage.initialize()
    assert service.content(topic_id) == saved


def test_content_hash_rejects_same_second_stale_save(topics, monkeypatch):
    from siada.services.proactive import storage as storage_module
    service, topic_id = topics
    before = service.content(topic_id)
    monkeypatch.setattr(storage_module, "now", lambda: before["topic"]["updated_at"])
    saved = service.save_content(topic_id, edit_body(before, content="First save"))
    assert saved["topic"]["updated_at"] == before["topic"]["updated_at"]
    with pytest.raises(ProactiveError, match="主题已更新") as error:
        service.save_content(topic_id, edit_body(before, content="Stale save"))
    assert error.value.status == 409
    assert service.content(topic_id)["content"] == "First save"
    assert service.save_content(topic_id, edit_body(saved, content="Second save"))["content"] == "Second save"


@pytest.mark.parametrize("name,content", [("Original", "  "), ("../escape", "Updated"), ("Taken", "Updated")])
def test_invalid_content_or_title_leaves_both_unchanged(topics, name, content):
    service, topic_id = topics
    service.storage.create("topics", {"name": "Taken"})
    before = service.content(topic_id)
    with pytest.raises(ProactiveError):
        service.save_content(topic_id, edit_body(before, name=name, content=content))
    assert service.content(topic_id) == before


def test_failed_commit_restores_title_path_and_body(topics, monkeypatch):
    service, topic_id = topics
    before = service.content(topic_id)
    original_commit = service.storage._commit
    failed = False

    def fail_final_commit(db):
        nonlocal failed
        row = db.execute("SELECT name FROM topics WHERE id=?", (topic_id,)).fetchone()
        if not failed and row and row["name"] == "Edited":
            failed = True
            raise RuntimeError("Injected publication failure")
        original_commit(db)

    monkeypatch.setattr(service.storage, "_commit", fail_final_commit)
    with pytest.raises(RuntimeError, match="Injected publication failure"):
        service.save_content(topic_id, edit_body(before, name="Edited", content="Changed body"))
    assert failed
    assert service.content(topic_id) == before
    assert not (service.storage.root / "topics" / "Edited.md").exists()
    service.storage.initialize()
    assert service.content(topic_id) == before


def test_missing_content_can_be_saved(topics):
    service, topic_id = topics
    other = service.storage.create("topics", {"name": "Empty"})
    before = service.content(other["id"])
    assert before["contentHash"] is None
    saved = service.save_content(other["id"], edit_body(before, content="User-created content"))
    assert saved["status"] == "ready"
    assert saved["content"] == "User-created content"


def test_preview_prefers_saved_body_and_falls_back_to_latest_record(topics):
    service, _ = topics
    storage = service.storage
    topic_id = storage.create("topics", {"name": "Preview"})["id"]
    assert service.preview(topic_id) == {"content": None}
    for text, occurred in (("Latest linked note", "2026-12-02 12:00:00"),
                           ("Older note linked later", "2026-12-01 12:00:00")):
        entry = storage.create("entries", {"content": text, "occurred_time": occurred})
        storage.relate({"application_type": "topic", "application_id": topic_id, "entry_id": entry["id"]})
    assert service.preview(topic_id) == {"content": "Latest linked note"}

    body = "# Preview\n\n" + "主题正文。 " * 1000
    storage.publish_file("topics", topic_id, "content", body)
    assert service.preview(topic_id) == {"content": body[:4096]}
    saved = service.content(topic_id)
    assert saved["content"] == body
    Path(saved["topic"]["content_path"]).unlink()
    assert service.preview(topic_id) == {"content": "Latest linked note"}


def test_batch_previews_use_two_queries_for_saved_missing_and_empty_topics(topics, monkeypatch):
    service, saved = topics
    fallback = service.storage.create("topics", {"name": "Fallback"})["id"]
    empty = service.storage.create("topics", {"name": "Empty"})["id"]
    for content in ("Earlier ID", "Latest ID"):
        note = service.storage.create("entries", {"content": content, "occurred_time": "2026-12-02 12:00:00"})
        service.storage.relate({"application_type": "topic", "application_id": fallback, "entry_id": note["id"]})
    calls = []
    execute = SQLiteJournalDBService._execute

    def trace(db, sql, params):
        calls.append(sql)
        return execute(db, sql, params)

    monkeypatch.setattr(SQLiteJournalDBService, "_execute", trace)
    result = service.previews(TopicPreviewBatch(topicIds=[fallback, saved, empty, saved, 999]))
    assert result == {"previews": {saved: "# Original\n\nExisting text.", fallback: "Latest ID", empty: None}}
    assert len(calls) == 2
    assert "IN (?,?)" in calls[-1]


@pytest.mark.parametrize("legacy_cloud", [False, True])
def test_cloud_previews_use_one_batch_call_and_support_older_servers(tmp_path, monkeypatch, legacy_cloud):
    calls = []

    def request(method, path, body):
        calls.append((method, path, body))
        if path == "/topics/previews":
            if legacy_cloud:
                raise ProactiveError("journal_storage_unavailable", "Batch route unavailable.", 404)
            return {"previews": {"3": "Cloud Markdown"}}
        if path == "/execute":
            return {"row": {"id": 3, "has_interactive_page": 0, "content_path": "journal/key"}}
        assert path == "/topics/3/content"
        return {"content": "Cloud Markdown"}

    store = ProactiveStorage(tmp_path, enable_cloud=True)
    monkeypatch.setattr(store, "_open_journal_db", lambda: CloudJournalDBService(request))
    result = TopicService(store).previews(TopicPreviewBatch(topicIds=[3, 3]))
    assert {str(key): value for key, value in result["previews"].items()} == {"3": "Cloud Markdown"}
    assert calls[0] == ("POST", "/topics/previews", {"topicIds": [3]})
    assert [call[1] for call in calls[1:]] == (["/execute", "/topics/3/content"] if legacy_cloud else [])


@pytest.mark.asyncio
async def test_cloud_topic_body_is_available_to_content_and_search_routes(tmp_path, monkeypatch):
    markdown = "# Topic\n\nCloud-only text."
    topic = {
        "id": 3, "name": "Topic", "content_path": "journal/synthetic-object",
        "create_time": "2026-12-09 10:00:00", "updated_at": "2026-12-09 10:00:00",
        "has_interactive_page": False, "interactive_page_url": None,
    }
    todo = {"id": 5, "parent_id": 4, "title": "Topic todo", "content": "Cloud todo text.",
            "status": "todo", "scheduled_date": None, "updated_at": topic["updated_at"]}
    fetched = []

    def request(method, path, body):
        if method == "GET":
            fetched.append(path)
            assert path == "/topics/3/content"
            return {"content": markdown}
        assert path == "/execute"
        sql = body["sql"]
        if sql.startswith("SELECT count(*) FROM topics"):
            return {"value": 1}
        if "SELECT count(*) FROM application_entry_relations" in sql:
            return {"value": 2}
        if "JOIN application_tag_relations" in sql:
            return {"rows": [{"id": 5, "name": "Cloud label"}]}
        if sql.startswith("SELECT entry_id FROM application_entry_relations"):
            return {"rows": [{"entry_id": 10}, {"entry_id": 11}]}
        if sql.startswith("SELECT * FROM topics WHERE id="):
            return {"row": topic}
        if " AS title," in sql and "AS date FROM topics" in sql:
            rows = [{"id": topic["id"], "title": topic["name"], "date": topic["updated_at"]}]
            return {"rows": rows if body["params"] == ["Topic", 7, 0] else []}
        if sql.startswith("SELECT * FROM goal_progress WHERE id="):
            assert body["params"] == [5]
            return {"row": todo}
        if sql.startswith("SELECT * FROM goals WHERE id="):
            assert body["params"] == [4]
            return {"row": {"id": 4, "title": "Topic goal"}}
        if "FROM goal_progress" in sql:
            assert body["params"] == ["Topic", "Topic", 7, 0]
            return {"rows": [{"id": todo["id"], "title": todo["title"], "date": todo["updated_at"]}]}
        if "FROM goals" in sql:
            assert "LEFT JOIN goal_progress" in sql
            assert body["params"] == ["Topic"] * 4 + [7, 0]
            return {"rows": [{"id": 4, "title": "Topic goal", "date": topic["updated_at"]}]}
        if " AS title," in sql:
            return {"rows": []}
        if sql.startswith("SELECT * FROM topics"):
            return {"rows": [topic]}
        if "SELECT substr(e.content" in sql:
            assert body["params"] == [4096, topic["id"]]
            return {"value": "Cloud linked note."}
        assert "JOIN application_entry_relations" in sql, sql
        return {"rows": []}

    monkeypatch.setattr("siada.internal.services.journal_cloud.JournalDatabaseTransport", lambda **_: request)
    services = ProactiveWebServices(tmp_path, enable_cloud=True)
    try:
        await services.initialize()
        services.runtime.start()
        app = create_app(locate_public_directory(), 80, lambda: {}, services.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            body = await client.get("/api/topics/3/content")
            assert body.status_code == 200
            assert body.json()["content"] == markdown
            assert body.json()["status"] == "ready"
            assert body.json()["contentHash"] == sha256(markdown.encode()).hexdigest()
            preview = await client.get("/api/topics/3/preview")
            assert preview.status_code == 200
            assert preview.json() == {"content": markdown}
            search = await client.get("/api/journal/search", params={"type": "topic", "query": "Cloud-only"})
            assert search.status_code == 200
            assert search.json()["items"][0]["content"] == markdown
            mentions = await client.get("/api/journal/mentions", params={"query": "Topic"})
            assert mentions.status_code == 200
            assert [candidate["reference"] for candidate in mentions.json()["items"]] == [
                "＠目标#4「Topic goal」", "＠记事本#3「Topic」", "＠待办#5「Topic todo」",
            ]
            resolved_todo = await client.get("/api/journal/mentions/todo/5")
            assert resolved_todo.status_code == 200
            assert resolved_todo.json() == {
                "id": "5", "type": "todo", "goal_id": "4", "title": "Topic todo",
                "content": "Cloud todo text.", "status": "todo", "scheduled_date": None,
            }
            resolved = await client.get("/api/journal/mentions/topic/3")
            assert resolved.status_code == 200
            assert resolved.json()["content"] == markdown
            topic.update(has_interactive_page=True, interactive_page_url="/api/interactive-pages/topic/3/"
                         + "a" * 32 + "/index.html")
            reading = await client.get("/api/topics/3/reading")
            assert reading.status_code == 200
            assert reading.json() == {
                "topic": {**topic, "entryCount": 2}, "tags": [{"id": 5, "name": "Cloud label"}],
            }
            sources = await client.get("/api/topics/3/sources")
            assert sources.json() == {"sourceIds": ["10", "11"]}
            assert (await client.get("/api/topics/3/interactive-page?status_only=true")).json() == {"status": "idle"}
            assert (await client.get("/api/topics/3/supplements?status_only=true")).json() == {"items": []}
            assert fetched == ["/topics/3/content"] * 4
            text = await client.get("/api/topics/3/reading?view=text&include_tags=false")
            assert text.json()["content"] == markdown
            assert "entries" not in text.json()["topic"]
            assert "tags" not in text.json()
            topic["content_path"] = None
            fallback = await client.get("/api/topics/3/preview")
            assert fallback.status_code == 200
            assert fallback.json() == {"content": "Cloud linked note."}
        assert fetched == ["/topics/3/content"] * 5
        assert not services.runtime.storage.path.exists()
    finally:
        await services.close()