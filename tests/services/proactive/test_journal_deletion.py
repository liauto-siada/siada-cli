"""Deletion previews use real application relations and HTTP/storage boundaries."""

import sqlite3
import uuid

import httpx
import pytest

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.db.database import SCHEMA_VERSION
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.reviews import DailyReviewGenerate, ReviewEdit, ReviewService
from tests.services.proactive.test_reviews import write_review_snapshot


@pytest.mark.asyncio
async def test_reference_preview_and_delete_preserve_applications(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.start()
    try:
        store = services.journal.storage
        entry = store.create("entries", {
            "content": "一次阅读尝试", "occurred_time": "2026-10-20 12:00:00"})
        unused = store.create("entries", {
            "content": "同一天但没有应用引用", "occurred_time": "2026-10-20 12:00:00"})
        topic = store.create("topics", {"name": "阅读"})
        store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
        goal = store.create("goals", {"title": "学习"})
        todo = store.create("goal_progress", {
            "progress_type": "todo", "parent_id": goal["id"], "title": "试读一章",
        }, expected_versions={("goals", goal["id"]): goal["row_version"]})
        for relation_type in ("source", "evidence"):
            store.relate({
                "application_type": "todo", "application_id": todo["id"],
                "entry_id": entry["id"], "relation_type": relation_type,
            }, expected_versions={
                ("goals", goal["id"]): store.get("goals", goal["id"])["row_version"],
                ("goal_progress", todo["id"]): store.get("goal_progress", todo["id"])["row_version"],
            })
        content = f"阅读有了新的认识。[原文](#journal/{entry['id']})"
        daily = store.save_review({
            "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
            "content": content,
        }, [entry["id"]])
        weekly = store.save_review({
            "review_type": "weekly", "start_date": "2026-10-19", "end_date": "2026-10-25",
            "source_review_ids": [daily["id"]], "content": content,
        }, [])
        monthly = store.save_review({
            "review_type": "monthly", "start_date": "2026-10-01", "end_date": "2026-10-31",
            "source_review_ids": [weekly["id"]], "content": content,
        }, [])
        store.publish_file("topics", topic["id"], "content", f"# 阅读\n\n{content}")
        store.publish_file("goals", goal["id"], "overview", f"# 学习方案\n\n{content}",
                           expected_row_version=store.get("goals", goal["id"])["row_version"])
        store.publish_file("goals", goal["id"], "detailed", f"# 详细方案\n\n{content}",
                           expected_row_version=store.get("goals", goal["id"])["row_version"])
        before = {table: store.list(table) for table in ("topics", "goals", "goal_progress", "reviews")}
        files = {path: path.read_bytes() for path in store.root.rglob("*.md")}
        app = create_app(locate_public_directory(), 4173, lambda: {"business_ready": True},
                         services.configure_routes)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1:4173",
            headers={"Origin": "http://127.0.0.1:4173"},
        ) as client:
            response = await client.get(f"/api/entries/{entry['id']}/references")
            assert response.status_code == 200
            items = response.json()["items"]
            by_key = {(item["application_type"], item["application_id"]): item for item in items}
            assert len(items) == len(by_key) == 6
            assert by_key[("goal", goal["id"])]["title"] == "学习"
            assert by_key[("todo", todo["id"])]["title"] == "试读一章"
            assert by_key[("topic", topic["id"])]["title"] == "阅读"
            assert by_key[("review", daily["id"])]["indirect"] is False
            assert by_key[("review", weekly["id"])]["indirect"] is True
            assert by_key[("review", monthly["id"])]["indirect"] is True
            assert (await client.get(f"/api/entries/{unused['id']}/references")).json()["items"] == []
            assert (await client.get("/api/entries/99999/references")).status_code == 404
            listing = (await client.get("/api/entries")).json()
            assert {row["entry"]["id"]: row["application_references"] for row in listing["items"]} == {
                entry["id"]: items, unused["id"]: [],
            }
            detail = (await client.get(f"/api/entries/{entry['id']}")).json()
            assert detail["application_references"] == items
            # Previewing references leaves all records and relations intact.
            assert store.get("entries", entry["id"])["content"] == entry["content"]
            assert len(store.list("application_entry_relations")) == 5
            response = await client.request("DELETE", f"/api/entries/{entry['id']}", json={})
            assert response.status_code == 200
            assert (await client.get(f"/api/entries/{entry['id']}")).status_code == 404
            assert store.list("application_entry_relations") == []
            assert store.get("entries", unused["id"])["content"] == unused["content"]
            assert store.get("topics", topic["id"])["name"] == topic["name"]
            assert store.get("goals", goal["id"])["title"] == goal["title"]
            assert store.get("goal_progress", todo["id"])["title"] == todo["title"]
            assert {table: store.list(table) for table in before} == before
            assert {path: path.read_bytes() for path in files} == files
            for review in (daily, weekly, monthly):
                detail = (await client.get(f"/api/reviews/{review['id']}")).json()
                assert detail["content"] == content and detail["source_entry_ids"] == []
                assert detail["statistics"]["entries"] == 0
                assert (await client.get(f"/api/reviews/{review['id']}")).status_code == 200
    finally:
        await services.close()


def test_upgrade_removes_topic_deletion_trigger_atomically(tmp_path, monkeypatch):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    entry = store.create("entries", {"content": "保留的记录"})
    topic = store.create("topics", {"name": "保留的主题"})
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    store.publish_file("topics", topic["id"], "content", "# 保留正文")
    from tests.services.proactive.legacy_runtime import sqlite_fixture

    with sqlite_fixture(store) as db:
        db.execute("""CREATE TRIGGER invalidate_topic_source_delete BEFORE DELETE ON entries BEGIN
            UPDATE topics SET content_path=NULL WHERE id IN (
                SELECT application_id FROM application_entry_relations
                WHERE application_type='topic' AND entry_id=OLD.id); END""")
        db.execute("PRAGMA user_version=15")
    original = store.get("topics", topic["id"])
    connect = sqlite3.connect

    def deny_version_update(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_authorizer(lambda action, name, value, *_: sqlite3.SQLITE_DENY
                          if action == sqlite3.SQLITE_PRAGMA and name == "user_version" and value == "16"
                          else sqlite3.SQLITE_OK)
        return db

    with monkeypatch.context() as patch:
        patch.setattr("siada.services.proactive.db.database.sqlite3.connect", deny_version_update)
        with pytest.raises(sqlite3.DatabaseError):
            store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 15
        assert db.execute("SELECT 1 FROM sqlite_master WHERE name='invalidate_topic_source_delete'").fetchone()
    store.initialize()
    store.initialize()
    with sqlite_fixture(store, write=False) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='invalidate_topic_source_delete'").fetchone()
    store.delete("entries", entry["id"])
    assert store.get("topics", topic["id"]) == original
    assert store.read_file("topics", topic["id"], "content") == "# 保留正文"


def test_deleted_recording_ancestor_does_not_block_review_reads_or_writes(tmp_path):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    raw = store.create("entries", {
        "content": "原始经历", "occurred_time": "2026-10-20 12:00:00"})
    session_id = str(uuid.uuid4())
    store.append_recording(session_id, "user", raw["content"], 1)
    snapshot = store.snapshot_recording(session_id)
    store.files.save_sources(snapshot, [raw["id"]])
    organized = store.create("entries", {
        "record_type": "organized", "content": "整理后的认识", "recording_session_path": str(snapshot),
        "occurred_time": "2026-10-20 12:00:00",
    })
    content = f"整理后的认识。[原文](#journal/{raw['id']})"
    review = store.save_review({
        "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
        "content": content,
    }, [organized["id"]])
    store.delete("entries", raw["id"])
    current = ReviewService(store).detail(review["id"])
    assert current["content"] == content
    assert current["source_entry_ids"] == [organized["id"]]
    assert store.get("reviews", review["id"]) == review
    service = ReviewService(store)
    edited = service.edit(review["id"], ReviewEdit(
        expected_row_version=current["row_version"], content=content + "\n\n人工补充。",
        source_entry_ids=current["source_entry_ids"],
    ))
    assert edited["content"] == content + "\n\n人工补充。"
    assert edited["source_entry_ids"] == [organized["id"]]
    prepared = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    assert [entry["id"] for entry in prepared["entries"]] == [organized["id"]]
    generated = write_review_snapshot(store, prepared, {
        "content": f"重新生成。[原文](#journal/{organized['id']})",
    })
    assert generated["id"] == review["id"]
    assert service.detail(review["id"])["source_entry_ids"] == [organized["id"]]
    with pytest.raises(ProactiveError, match="does not exist"):
        store.save_review({
            "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
            "content": "无效来源。",
        }, [raw["id"]])
    current = service.detail(review["id"])
    with pytest.raises(ProactiveError, match="does not exist"):
        service.edit(review["id"], ReviewEdit(
            expected_row_version=current["row_version"], content="无效来源。",
            source_entry_ids=[raw["id"]],
        ))
    assert service.detail(review["id"]) == current
    with pytest.raises(ProactiveError, match="正文原文链接必须属于回顾来源"):
        store.save_review({
            "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
            "content": content,
        }, [organized["id"]])
    assert service.detail(review["id"]) == current


@pytest.mark.parametrize("keep_source", [False, True])
def test_edit_preserves_deleted_citations_and_source_free_reviews(tmp_path, keep_source):
    store = ProactiveStorage(tmp_path)
    store.initialize()
    deleted = store.create("entries", {
        "content": "已删除的经历", "occurred_time": "2026-10-20 12:00:00",
    })
    remaining = store.create("entries", {
        "content": "保留的经历", "occurred_time": "2026-10-20 12:00:00",
    })
    content = f"已有认识。[原文](#journal/{deleted['id']})"
    daily = store.save_review({
        "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
        "content": content,
    }, [deleted["id"], remaining["id"]])
    weekly = store.save_review({
        "review_type": "weekly", "start_date": "2026-10-19", "end_date": "2026-10-25",
        "source_review_ids": [daily["id"]], "content": content,
    }, [])
    monthly = store.save_review({
        "review_type": "monthly", "start_date": "2026-10-01", "end_date": "2026-10-31",
        "source_review_ids": [weekly["id"]], "content": content,
    }, [])
    store.delete("entries", deleted["id"])
    if not keep_source:
        store.delete("entries", remaining["id"])
    service = ReviewService(store)
    for review in (daily, weekly, monthly):
        current = service.detail(review["id"])
        edited = service.edit(review["id"], ReviewEdit(
            expected_row_version=current["row_version"], content=content + "\n\n人工补充。",
            source_entry_ids=current["source_entry_ids"],
        ))
        assert edited["id"] == review["id"]
        assert edited["create_time"] == review["create_time"]
        assert edited["content"] == content + "\n\n人工补充。"
        assert edited["source_entry_ids"] == ([remaining["id"]] if keep_source else [])
        assert edited["source_review_ids"] == review["source_review_ids"]
        without_links = service.edit(review["id"], ReviewEdit(
            expected_row_version=edited["row_version"], content="人工补充。",
            source_entry_ids=edited["source_entry_ids"],
        ))
        assert without_links["id"] == review["id"]
        assert without_links["content"] == "人工补充。"
    store.initialize()
    for review in (daily, weekly, monthly):
        assert service.detail(review["id"])["content"] == "人工补充。"