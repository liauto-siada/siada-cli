"""Verify Journal cloud dispatch at the real SQLite and file boundaries."""

import json
import sqlite3
from base64 import b64decode
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.files import RECORDING_IMAGE_ROUTE
from siada.services.proactive.business_services.journal import JournalService
from siada.services.proactive.models import NoteAttachment
from siada.services.proactive.reviews import ReviewEdit, ReviewLink, ReviewService
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import BusinessTransaction, ProactiveStorage
from siada.services.proactive.tags import TagService

cloud_sync = pytest.importorskip("siada.internal.services.journal_cloud_sync")


@pytest.fixture
def store(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    return storage


@pytest.fixture
def events(store):
    changes = []

    def receive(committed):
        for change in committed:
            changes.append((*change[:2], json.loads(cloud_sync.prepare_change(store, change))))

    store.observe_write = cloud_sync.JournalChangeCapture(store, receive).observe_write
    return changes


def test_dispatch_covers_all_business_operations(store, events):
    entry = store.create("entries", {"content": "Original note", "occurred_time": "2026-10-20 12:00:00"})
    store.update("entries", entry["id"], {"important": True})
    database = ApplicationDatabase(SimpleNamespace(storage=store), {}, {"entries": [entry]})
    topic = database.execute({"operation": "insert", "table": "topics", "values": {"name": "Reading"}})["row"]
    database.execute({"operation": "update", "table": "topics", "id": topic["id"], "values": {"name": "Study"}})
    goal = database.execute({"operation": "insert", "table": "goals", "values": {"title": "Learn"}})["row"]
    todo = store.create("goal_progress", {"progress_type": "todo", "parent_id": goal["id"], "title": "Read one chapter"},
                        expected_versions={("goals", goal["id"]): goal["row_version"]})
    goal = store.get("goals", goal["id"])
    store.update("goal_progress", todo["id"], {"status": "done"}, expected_row_version=todo["row_version"],
                 expected_versions={("goals", goal["id"]): goal["row_version"]})
    assert events[-1][0:2] == ("goal", "update")
    assert events[-1][2]["lifecycle"] == "completed"
    store.relate({"application_type": "topic", "application_id": topic["id"], "entry_id": entry["id"]})
    review = store.save_review({
        "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20", "content": "# Review",
    }, [entry["id"]])
    reviews = ReviewService(store)
    edited = reviews.edit(review["id"], ReviewEdit(
        expected_row_version=reviews.detail(review["id"])["row_version"],
        content="# Revised", source_entry_ids=[entry["id"]],
    ))
    reviews.link(entry["id"], ReviewLink(
        review_id=None, expected_review_id=review["id"], updates={
            str(review["id"]): ReviewEdit(
                expected_row_version=edited["row_version"], content="", source_entry_ids=[],
            ),
        },
    ))

    tags = TagService(store)
    tag = tags.execute({"operation": "create", "name": "Books"})["tag"]
    tags.execute({"operation": "update", "id": tag["id"], "expected_name": "Books", "name": "Learning"})
    tags.execute({"operation": "link", "tag_id": tag["id"], "application_type": "goal", "application_id": goal["id"]})
    before = len(events)
    store.delete("goals", goal["id"], expected_row_version=store.get("goals", goal["id"])["row_version"])
    assert {(kind, operation) for kind, operation, _ in events[before:]} == {
        ("todo", "delete"), ("application_tag_relation", "delete"), ("goal", "delete"),
    }
    store.delete("topics", topic["id"])
    store.delete("entries", entry["id"])

    assert {(kind, operation) for kind, operation, _ in events} == {
        ("entry", "insert"), ("entry", "update"), ("entry", "delete"),
        ("topic", "insert"), ("topic", "update"), ("topic", "delete"),
        ("goal", "insert"), ("goal", "update"), ("goal", "delete"),
        ("todo", "insert"), ("todo", "update"), ("todo", "delete"),
        ("review", "insert"), ("review", "update"), ("review", "delete"),
        ("application_entry_relation", "insert"), ("application_entry_relation", "delete"),
        ("tag", "insert"), ("tag", "update"),
        ("application_tag_relation", "insert"), ("application_tag_relation", "delete"),
    }


def test_dispatch_only_sees_committed_final_rows(store, events, monkeypatch):
    visible = []

    def receive(committed):
        object_type, operation, data = committed[0]
        with store.transaction(write=False) as reader:
                visible.append(reader.scalar("SELECT content FROM entries WHERE id=?", (data["id"],)))
        events.append((object_type, operation, data))

    store.observe_write = cloud_sync.JournalChangeCapture(store, receive).observe_write
    with store.transaction() as db:
        tx = BusinessTransaction(store, db)
        entry = tx.create("entries", {"content": "Initial"})
        tx.update("entries", entry["id"], {"content": "Final"})
        assert events == []
    assert visible == ["Final"]
    assert [(kind, operation, data["content"]) for kind, operation, data in events] == [
        ("entry", "insert", "Final"),
    ]

    def fail_commit(db):
        raise sqlite3.OperationalError("synthetic commit failure")

    with monkeypatch.context() as patch:
        patch.setattr(store, "_commit", fail_commit)
        with pytest.raises(sqlite3.OperationalError, match="synthetic commit failure"):
            store.update("entries", entry["id"], {"content": "Rolled back"})
    assert len(events) == 1
    assert store.get("entries", entry["id"])["content"] == "Final"


def test_markdown_import_cloud_snapshot_keeps_original_and_image_mapping(store, events):
    original = "![figure](chart.png)"
    with store.transaction() as db:
        entry = BusinessTransaction(store, db).create("entries", {"content": original})
        db.write("INSERT INTO markdown_imports VALUES (?,?,?)", (entry["id"], original, '{"chart.png":0}'))
    store.update("entries", entry["id"], {"content": "Edited"})
    for _, _, data in events:
        assert data["markdownImport"] == {"content": original, "imageRefs": {"chart.png": 0}}
    assert len(events) == 2


def test_quick_capture_stays_local_and_recording_images_are_synced(store, events):
    journal = JournalService(ProactiveRunRuntime(store))
    attachment = NoteAttachment(kind="file", name="notes.txt", media_type="text/plain", data=b"\x00notes")
    entry_id = journal._save_raw_note("file-capture", "See attachment", attachment)
    assert len(events) == 1 and events[0][:2] == ("entry", "insert")
    data = events[0][2]
    assert data["id"] == entry_id
    assert data["content"] == "See attachment"
    assert data["attachments"] == []
    assert "captured_note" not in data
    assert journal.note_attachment(entry_id)["data"] == attachment.data
    with store.transaction() as db:
        db.write("UPDATE captured_notes SET name=? WHERE entry_id=?", ("local-name.txt", entry_id))
    assert len(events) == 1

    session_id = str(uuid4())
    image_ref = f"{session_id}/1.png"
    image_url = RECORDING_IMAGE_ROUTE + image_ref
    store.files.save_recording_image(image_ref, b"synthetic PNG")
    store.append_recording(session_id, "user", "About this image", 1, images=[image_url])
    snapshot = store.snapshot_recording(session_id)
    store.files.save_sources(snapshot, [entry_id])
    store.create("entries", {
        "record_type": "organized", "content": "Organized note",
        "recording_session_path": str(snapshot), "images": [image_url],
    })
    data = events[-1][2]
    assert data["source_ids"] == [entry_id]
    assert data["recording_messages"][0]["content"] == "About this image"
    assert len(data["attachments"]) == 1
    assert data["attachments"][0]["media_type"] == "image/png"
    assert b64decode(data["attachments"][0]["data_base64"]) == b"synthetic PNG"


def test_markdown_dispatch_reads_topic_path_and_skips_local_plans(store, events, monkeypatch):
    from siada.services.proactive import storage

    monkeypatch.setattr(storage, "now", lambda: "2026-10-20 12:00:00")
    topic = store.create("topics", {"name": "Study"})
    initial = store.publish_file("topics", topic["id"], "content", "# Old")
    goal = store.create("goals", {"title": "Learn"})
    assert "overview_plan_path" not in events[-1][2]
    assert "detailed_plan_path" not in events[-1][2]
    events.clear()
    goal = store.publish_file("goals", goal["id"], "overview", "# Overview",
                              expected_row_version=goal["row_version"])
    store.publish_file("goals", goal["id"], "detailed", "# Detailed", expected_row_version=goal["row_version"])
    assert events == []

    store.publish_file("topics", topic["id"], "content", "# New")
    assert len(events) == 1 and events[0][:2] == ("topic", "update")
    data = events[0][2]
    assert Path(initial["content_path"]).read_text() == "# New"
    assert data["content"] == "# New"
    assert "content_path" not in data
    assert data["has_interactive_page"] is False
    assert data["interactive_page_url"] is None


@pytest.mark.parametrize(("table", "kind"), [("topics", "topic"), ("reviews", "review")])
def test_page_only_updates_sync_the_local_route_and_clear_it(store, events, table, kind):
    if table == "topics":
        row = store.create("topics", {"name": "Study"})
    else:
        entry = store.create("entries", {"content": "Source", "occurred_time": "2026-10-20 12:00:00"})
        row = store.save_review({
            "review_type": "daily", "start_date": "2026-10-20", "end_date": "2026-10-20",
            "content": "# Review",
        }, [entry["id"]])
    events.clear()
    route = f"/api/interactive-pages/{kind}/{row['id']}/{'a' * 32}/index.html"
    with store.transaction() as db:
        db.write(f"UPDATE {table} SET has_interactive_page=1,interactive_page_url=? WHERE id=?",
                   (route, row["id"]))
    with store.transaction() as db:
        db.write(f"UPDATE {table} SET has_interactive_page=0,interactive_page_url=NULL WHERE id=?",
                   (row["id"],))

    assert [(object_type, op, data["has_interactive_page"], data["interactive_page_url"])
            for object_type, op, data in events] == [
        (kind, "update", True, route),
        (kind, "update", False, None),
    ]