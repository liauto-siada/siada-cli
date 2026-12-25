"""Real SQLite and HTTP review prose tests; only model generation is replaced."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
from fastapi import FastAPI

from siada.agent_hub.proactive.web.app import create_app
from siada.agent_hub.proactive.web.resources import locate_public_directory
from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.reviews import ReviewService, ReviewEdit, ReviewLink, period
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.test_production import mark_finalized


@pytest.fixture
def store(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    return storage


def ready(store, text="一次生活中的尝试", day="2026-10-20", **values):
    entry = store.create("entries", {
        "content": text, "occurred_time": day + " 12:00:00" if day else None, **values})
    mark_finalized(store, entry)
    return entry


def prose(entry, title="想记住的一次经历", summary=None):
    return f"## {title}\n\n{summary or entry['content']}\n\n[原文](#journal/{entry['id']})"


def saved(store, entry, kind="daily", day="2026-10-20"):
    start, end = period(kind, day)
    with store.transaction() as db:
        return ReviewService(store)._write(db, {
            "review_type": kind, "start_date": start, "end_date": end}, prose(entry), [entry["id"]])


def edit_body(review, content=None, sources=None):
    return ReviewEdit(expected_row_version=review["row_version"],
                      content=review["content"] if content is None else content,
                      source_entry_ids=review["source_entry_ids"] if sources is None else sources)

def write_review_snapshot(store, snapshot, values):
    """Save through the production database boundary using prepared sources."""
    from types import SimpleNamespace
    database = ApplicationDatabase(SimpleNamespace(storage=store), {"application_type": "review"}, snapshot)
    current = snapshot["current"]
    return database.execute({
        "operation": "update" if current else "insert", "table": "reviews",
        **({"id": current["id"]} if current else {}),
        "values": values | ({key: snapshot[key] for key in ("review_type", "start_date", "end_date")}
                           if not current else {}),
        "source_entry_ids": [entry["id"] for entry in snapshot["entries"]],
    })["row"]


def generate(store, entry_ids=None):
    from types import SimpleNamespace
    runtime = SimpleNamespace(storage=store)
    service = ReviewService(store)
    snapshots = service.prepare(entry_ids or [e["id"] for e in store.list("entries")])
    results = []
    for snapshot in snapshots:
        database = ApplicationDatabase(runtime, {"application_type": "review"}, snapshot)
        response = database.execute({
            "operation": "update" if snapshot["current"] else "insert", "table": "reviews",
            **({"id": snapshot["current"]["id"]} if snapshot["current"] else {}),
            "values": {"content": "\n\n".join(prose(e) for e in snapshot["entries"]),
                       **({k: snapshot[k] for k in ("review_type", "start_date", "end_date")}
                          if not snapshot["current"] else {})},
            "source_entry_ids": [e["id"] for e in snapshot["entries"]],
        })
        results.append(service.detail(response["row"]["id"]))
    return results


@pytest.mark.parametrize("kind,day,expected", [
    ("daily", "2026-10-20", ("2026-10-20", "2026-10-20")),
    ("weekly", "2026-11-01", ("2026-10-26", "2026-11-01")),
    ("monthly", "2024-02-29", ("2024-02-01", "2024-02-29")),
])
def test_calendar_periods(kind, day, expected):
    assert period(kind, day) == expected


def test_generation_updates_identity_and_keeps_independent_statistics(store):
    a = ready(store)
    old = generate(store)[0]
    ReviewService(store).edit(old["id"], edit_body(old, "# 我的理解\n\n自由组织的一段文字"))
    b = ready(store, text="补记")
    updated = generate(store)[0]
    assert updated["id"] == old["id"] and updated["create_time"] == old["create_time"]
    assert a["content"] in updated["content"] and b["content"] in updated["content"]
    assert updated["statistics"]["entries"] == 2
    assert "cards" not in updated and "blocks" not in updated


def test_free_prose_roundtrip_conflict_and_invalid_inputs_preserve_original(store):
    entry = ready(store)
    old = saved(store, entry)
    service = ReviewService(store)
    text = "# 一整天\n\n多件事可以放在同一段。\n\n- 一个想法\n- 一个问题\n\n> 原话待核实"
    edited = service.edit(old["id"], edit_body(old, text))
    assert edited["content"] == text
    restarted = ProactiveStorage(store.root.parent)
    restarted.initialize()
    assert ReviewService(restarted).detail(old["id"]) == edited
    unrelated = ready(store, text="未关联的经历")
    for content in (" ", "\x00", f"[错误来源](#journal/{unrelated['id']})"):
        with pytest.raises(ProactiveError):
            service.edit(old["id"], edit_body(edited, content))
        assert service.detail(old["id"]) == edited
    with pytest.raises(ProactiveError) as conflict:
        service.edit(old["id"], edit_body(old, "过期文字"))
    assert conflict.value.status == 409


def test_future_and_other_review_sources_rejected(store):
    a = ready(store)
    old = saved(store, a)
    future = ready(store, day="2026-10-21")
    with pytest.raises(ProactiveError, match="after its period"):
        ReviewService(store).edit(old["id"], edit_body(old, prose(future), [future["id"]]))
    b = ready(store, text="别的经历")
    other = saved(store, b, "weekly")
    with pytest.raises(ProactiveError):
        ReviewService(store).edit(other["id"], edit_body(other, prose(a), [a["id"]]))


def test_link_move_unlink_and_commit_failure_are_atomic(store, monkeypatch):
    a, b = ready(store), ready(store, text="另一件事")
    first, second = saved(store, a), saved(store, b, "weekly")
    service = ReviewService(store)
    command = ReviewLink(review_id=second["id"], expected_review_id=first["id"], updates={
        str(first["id"]): edit_body(first, "", []),
        str(second["id"]): edit_body(second, prose(a) + "\n\n" + prose(b), [a["id"], b["id"]]),
    })
    commit = store._commit
    monkeypatch.setattr(store, "_commit", lambda db: (_ for _ in ()).throw(sqlite3.OperationalError("failure")))
    with pytest.raises(sqlite3.OperationalError):
        service.link(a["id"], command)
    monkeypatch.setattr(store, "_commit", commit)
    assert service.detail(first["id"]) == first
    service.link(a["id"], command)
    current = service.detail(second["id"])
    service.link(a["id"], ReviewLink(review_id=None, expected_review_id=second["id"],
        updates={str(second["id"]): edit_body(current, prose(b), [b["id"]])}))
    assert service.detail(second["id"])["source_entry_ids"] == [b["id"]]


def test_competing_links_have_one_winner(store):
    entry, a, b = ready(store), ready(store), ready(store)
    targets = [saved(store, a), saved(store, b, "weekly")]
    def link(target):
        try:
            ReviewService(store).link(entry["id"], ReviewLink(review_id=target["id"],
                expected_review_id=None, updates={str(target["id"]): edit_body(
                    target, target["content"] + "\n\n" + prose(entry),
                    target["source_entry_ids"] + [entry["id"]])}))
            return True
        except ProactiveError as exc:
            assert exc.status == 409
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(link, targets)) == 1


@pytest.mark.parametrize("operation", ["edit", "delete"])
def test_source_edits_flag_evidence_and_deletion_preserves_prose(store, operation):
    a, b = ready(store), ready(store, text="另一条")
    with store.transaction() as db:
        old = ReviewService(store)._write(db, {"review_type": "daily", "start_date": "2026-10-20",
            "end_date": "2026-10-20"}, prose(a) + "\n\n" + prose(b), [a["id"], b["id"]])
    if operation == "edit":
        store.update("entries", a["id"], {"content": "修改"})
    else:
        store.delete("entries", a["id"])
    current = ReviewService(store).detail(old["id"])
    assert b["content"] in current["content"] and a["content"] in current["content"]
    if operation == "edit":
        assert "重新核实" in current["content"]
    else:
        assert current["content"] == old["content"]
    assert current["source_entry_ids"] == [b["id"]]
    assert current["row_version"] != old["row_version"]


@pytest.mark.asyncio
async def test_http_prose_edit_and_export_data(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    entry = ready(services.runtime.storage)
    old = saved(services.runtime.storage, entry)
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            response = await client.patch(f"/api/reviews/{old['id']}",
                json=edit_body(old, "# 自由正文\n\n几件事情可以合并书写。").model_dump())
            assert response.status_code == 200
            detail = (await client.get(f"/api/reviews/{old['id']}")).json()
            assert detail["content"] == "# 自由正文\n\n几件事情可以合并书写。"
            assert detail["statistics"]["entries"] == 1 and detail["sources"][0]["id"] == entry["id"]
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_daily_read_routes_return_only_requested_dates_and_existing_detail(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    try:
        store = services.runtime.storage
        for day in ("2026-10-25", "2026-10-26", "2026-11-05", "2026-12-06", "2026-12-07"):
            saved(store, ready(store, day=day), day=day)
        weekly_day = "2026-11-09"
        saved(store, ready(store, day=weekly_day), kind="weekly", day=weekly_day)
        review_id = ReviewService(store).listing("daily", "2026-11-05")["items"][0]["id"]
        app = create_app(locate_public_directory(), 80, lambda: {}, services.configure_routes)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://localhost") as client:
            dates = await client.get("/api/reviews/daily/dates",
                                     params={"start_date": "2026-10-26", "end_date": "2026-12-06"})
            assert dates.status_code == 200, dates.json()
            assert dates.json() == {"dates": ["2026-10-26", "2026-11-05", "2026-12-06"]}
            detail = await client.get("/api/reviews/daily/by-date", params={"date": "2026-11-05"})
            assert detail.json() == {"review": (await client.get(f"/api/reviews/{review_id}")).json()}
            missing = await client.get("/api/reviews/daily/by-date", params={"date": weekly_day})
            assert missing.status_code == 200
            assert missing.json() == {"review": None}
            invalid = await client.get("/api/reviews/daily/dates",
                                       params={"start_date": "2026-12-06", "end_date": "2026-10-26"})
            assert invalid.status_code == 422
            assert invalid.json()["code"] == "invalid_period"
    finally:
        await services.close()


@pytest.mark.parametrize("link", ['[原文](#journal/{id} "标题")', '[原文][ref]\n\n[ref]: #journal/{id}'])
def test_source_deletion_preserves_markdown_link_titles_and_reference_links(store, link):
    entry = ready(store)
    old = saved(store, entry)
    edited = ReviewService(store).edit(old["id"], edit_body(old, "用户校正\n\n" + link.format(id=entry["id"])))
    store.delete("entries", entry["id"])
    current = ReviewService(store).detail(old["id"])
    assert "用户校正" in current["content"]
    assert current["content"] == edited["content"]


def test_daily_detail_distinguishes_deleted_and_unrelated_existing_links(store):
    entry = ready(store)
    unrelated = ready(store, text="Unrelated")
    review = saved(store, entry)
    deleted_id = unrelated["id"] + 1
    body = f"{review['content']}\n\n[Deleted](#journal/{deleted_id}) [Other](#journal/{unrelated['id']})"
    # Simulate a persisted report containing a source no longer linked to it.
    with store.transaction() as db:
        db.write("UPDATE reviews SET content=? WHERE id=?", (body, review["id"]))
    service = ReviewService(store)
    with pytest.raises(ProactiveError) as error:
        service.daily_detail(review["start_date"])
    assert error.value.code == "unknown_source"

    store.delete("entries", unrelated["id"])
    assert service.daily_detail(review["start_date"])["review"]["content"] == body