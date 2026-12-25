"""Manual summaries use saved prose and evidence through real runtime and SQLite."""

import asyncio
import sqlite3

import httpx
import pytest
from fastapi import FastAPI

from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.journal_prompts import (
    weekly_review_task, monthly_review_task,
)
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.reviews import ReviewGenerate, ReviewService
from siada.services.proactive.storage import ProactiveStorage
from tests.services.proactive.test_reviews import ready, saved, prose, edit_body, write_review_snapshot


@pytest.fixture
def store(tmp_path):
    storage = ProactiveStorage(tmp_path)
    storage.initialize()
    return storage


def summarize(store, kind, day, dates, content):
    service = ReviewService(store)
    snapshot = service.prepare_summary(ReviewGenerate(review_type=kind, date=day, source_dates=dates))
    return write_review_snapshot(store, snapshot, {"content": content})

async def write_generated_review(database, snapshot, content):
    """Execute the database tool contract from a deterministic model boundary."""
    return await database({
        "operation": "update" if snapshot["current"] else "insert", "table": "reviews",
        **({"id": snapshot["current"]["id"]} if snapshot["current"] else {}),
        "values": {"content": content,
                   **({key: snapshot[key] for key in ("review_type", "start_date", "end_date")}
                      if not snapshot["current"] else {})},
        "source_entry_ids": [entry["id"] for entry in snapshot["entries"]],
    })


def test_summaries_replace_prose_preserve_owners_and_restart(store):
    a = ready(store, day="2026-10-19")
    b = ready(store)
    daily_a, daily_b = saved(store, a, day="2026-10-19"), saved(store, b)
    weekly = summarize(store, "weekly", "2026-10-20", ["2026-10-19", "2026-10-20"], "# 一周\n\n几件事共同的认识")
    replacement = summarize(store, "weekly", "2026-10-21", ["2026-10-20"], prose(b, "新的周报"))
    assert replacement["id"] == weekly["id"] and replacement["create_time"] == weekly["create_time"]
    assert replacement["source_review_ids"] == [daily_b["id"]]
    monthly = summarize(store, "monthly", "2026-10-01", ["2026-10-19"], "# 月份认识")
    assert monthly["source_entry_ids"] == [b["id"]]
    assert monthly["statistics"]["entries"] == 1
    with store.transaction(write=False) as db:
        assert {(r["entry_id"], r["application_id"]) for r in db.all(
            "SELECT * FROM application_entry_relations WHERE application_type='review'")} == {
                (a["id"], daily_a["id"]), (b["id"], daily_b["id"])}
    restarted = ProactiveStorage(store.root.parent)
    restarted.initialize()
    assert ReviewService(restarted).detail(monthly["id"]) == monthly


def test_monthly_crossing_week_sources_keep_scope_and_statistics(store):
    a = ready(store, day="2026-10-31")
    b = ready(store, day="2026-11-01")
    saved(store, a, day="2026-10-31")
    saved(store, b, day="2026-11-01")
    summarize(store, "weekly", "2026-10-31", ["2026-10-31", "2026-11-01"], prose(a) + prose(b))
    monthly = summarize(store, "monthly", "2026-10-01", ["2026-10-26"], prose(a) + prose(b))
    assert monthly["statistics"]["entries"] == 1
    assert set(monthly["source_entry_ids"]) == {a["id"], b["id"]}


@pytest.mark.parametrize("dates", [["2026-10-21"], ["2026-10-20", "2026-10-20"], ["2026-10-27"]])
def test_invalid_selection_rejected(store, dates):
    saved(store, ready(store))
    with pytest.raises(ProactiveError):
        ReviewService(store).prepare_summary(ReviewGenerate(
            review_type="weekly", date="2026-10-20", source_dates=dates))


def test_invalid_content_source_and_commit_failure_preserve_summary(store, monkeypatch):
    entry = ready(store)
    saved(store, entry)
    old = summarize(store, "weekly", "2026-10-20", ["2026-10-20"], prose(entry))
    service = ReviewService(store)
    for proposal in ({"cards": []}, {"content": ""}, {"content": []}, {"content": "[bad](#journal/999)"}):
        snapshot = service.prepare_summary(ReviewGenerate(review_type="weekly",
            date="2026-10-20", source_dates=["2026-10-20"]))
        with pytest.raises(ProactiveError):
            write_review_snapshot(store, snapshot, proposal)
        assert service.detail(old["id"]) == old
    snapshot = service.prepare_summary(ReviewGenerate(review_type="weekly",
        date="2026-10-20", source_dates=["2026-10-20"]))
    commit = store._commit
    def fail(db):
        if db.total_changes:
            raise sqlite3.OperationalError("synthetic commit failure")
        commit(db)
    monkeypatch.setattr(store, "_commit", fail)
    with pytest.raises(sqlite3.OperationalError):
        write_review_snapshot(store, snapshot, {"content": "不会保存"})
    monkeypatch.setattr(store, "_commit", commit)
    assert service.detail(old["id"]) == old


@pytest.mark.parametrize("changed", ["source", "target"])
def test_concurrent_edit_rejects_stale_generation(store, changed):
    entry = ready(store)
    daily = saved(store, entry)
    weekly = summarize(store, "weekly", "2026-10-20", ["2026-10-20"], prose(entry))
    service = ReviewService(store)
    snapshot = service.prepare_summary(ReviewGenerate(review_type="weekly",
        date="2026-10-20", source_dates=["2026-10-20"]))
    target = daily if changed == "source" else weekly
    current = service.edit(target["id"], edit_body(target, "生成期间人工修改"))
    with pytest.raises(ProactiveError) as error:
        write_review_snapshot(store, snapshot, {"content": "过期生成"})
    assert error.value.status == 409 and service.detail(target["id"]) == current


def test_rollup_prompt_and_input_include_prose_and_evidence_without_schema(store):
    entry = ready(store)
    saved(store, entry)
    snapshot = ReviewService(store).prepare_summary(ReviewGenerate(
        review_type="weekly", date="2026-10-20", source_dates=["2026-10-20"]))
    assert snapshot["source_reviews"][0]["sources"][0]["content"] == entry["content"]
    assert isinstance(snapshot["source_reviews"][0]["content"], str)
    for prompt in (weekly_review_task("2026-10-19", "2026-10-25"),
                   monthly_review_task("2026-10-01", "2026-10-31")):
        assert "complete Markdown review prose" in prompt and "application_database" in prompt
        assert "Current " in prompt and "Return only JSON" not in prompt


@pytest.mark.parametrize("operation", ["record_edit", "review_delete", "unlink"])
def test_invalidated_evidence_and_removed_lower_reviews_preserve_readable_summaries(store, operation):
    from siada.services.proactive.reviews import ReviewLink
    entry = ready(store)
    daily = saved(store, entry)
    weekly = summarize(store, "weekly", "2026-10-20", ["2026-10-20"], prose(entry))
    monthly = summarize(store, "monthly", "2026-10-01", ["2026-10-19"], prose(entry))
    if operation == "record_edit":
        store.update("entries", entry["id"], {"content": "修改后的事实"})
    elif operation == "review_delete":
        store.delete("reviews", daily["id"])
    else:
        ReviewService(store).link(entry["id"], ReviewLink(review_id=None, expected_review_id=daily["id"],
            updates={str(daily["id"]): edit_body(daily, "", [])}))
    for review in (weekly, monthly):
        current = ReviewService(store).detail(review["id"])
        assert entry["content"] in current["content"]
        assert "重新核实" in current["content"] and current["source_entry_ids"] == []


@pytest.mark.asyncio
async def test_http_summary_generation_failure_and_replacement(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    entry = ready(services.runtime.storage)
    saved(services.runtime.storage, entry)
    calls = []
    async def model(task, snapshot, database):
        calls.append(snapshot)
        if 2 <= len(calls) <= 4:
            raise RuntimeError("model failure")
        await write_generated_review(database, snapshot, f"# 汇总{len(calls)}\n\n新的认识")
    services.production.agent = model
    services.production.memory_agent = lambda task, reference: asyncio.sleep(0, result="Synthetic memory")
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            body = {"review_type": "weekly", "date": "2026-10-23", "source_dates": ["2026-10-20"]}
            first = await client.post("/api/reviews/generate", json=body)
            assert first.status_code == 200
            old = first.json()
            assert (await client.post("/api/reviews/generate", json=body)).status_code == 502
            assert (await client.get(f"/api/reviews/{old['id']}")).json() == old
            replacement = await client.post("/api/reviews/generate", json=body)
            assert replacement.json()["id"] == old["id"]
            assert replacement.json()["content"].startswith("# 汇总5")
    finally:
        await services.close()