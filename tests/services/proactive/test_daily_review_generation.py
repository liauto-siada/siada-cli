"""Manual daily generation exercises production source selection, HTTP and SQLite."""

import asyncio
import json
import sqlite3

import httpx
import pytest
from fastapi import FastAPI

from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.journal_prompts import review_task
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.reviews import DailyReviewGenerate, ReviewService
from tests.services.proactive.test_review_summaries import store
from tests.services.proactive.test_reviews import ready, saved, prose, edit_body, write_review_snapshot


def test_daily_generation_replaces_identity_and_uses_all_eligible_records(store):
    service = ReviewService(store)
    first = ready(store)
    old = saved(store, first)
    second = ready(store, "当天补记")
    ready(store, "其他日期", "2026-10-21")
    claimed = ready(store, "已分配到其他回顾")
    saved(store, claimed, "weekly")
    pending = store.create("entries", {"content": "未完成整理", "occurred_time": "2026-10-20 12:00:00"})
    store.submit("pending-daily", "journal_create", {}, run_kind="recording", scope="pending",
                 run_input={"phase": "tags", "sourceIds": [pending["id"]]})
    snapshot = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    assert {entry["id"] for entry in snapshot["entries"]} == {first["id"], second["id"]}
    assert service.generation_sources("daily", "2026-10-20")["existing_review_id"] == old["id"]
    result = write_review_snapshot(store, snapshot, {"content": prose(first, "全新日报") + prose(second)})
    assert result["id"] == old["id"] and result["create_time"] == old["create_time"]
    assert result["statistics"]["entries"] == 2
    assert result["source_review_ids"] == []
    assert result["source_entry_ids"] == [first["id"], second["id"]]
    assert json.loads(review_task("2026-10-20", old).split("## Current daily review\n")[1])["content"] == old["content"]


@pytest.mark.parametrize("change", ["target", "source", "new_record", "ownership"])
def test_daily_generation_rejects_changes_during_model_call(store, change):
    service = ReviewService(store)
    entry = ready(store)
    old = saved(store, entry)
    extra = ready(store, "未关联的记录")
    snapshot = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    if change == "target":
        service.edit(old["id"], edit_body(old, "人工编辑"))
    elif change == "source":
        store.update("entries", extra["id"], {"content": "新事实"})
    elif change == "new_record":
        ready(store, "生成期间补记")
    else:
        saved(store, extra, "weekly")
    latest = service.detail(old["id"])
    with pytest.raises(ProactiveError) as error:
        write_review_snapshot(store, snapshot, {"content": "过期生成结果"})
    assert error.value.status == 409
    assert service.detail(old["id"]) == latest


@pytest.mark.parametrize("proposal", [{"content": ""}, {"content": []}, {"content": "[错误](#journal/999)"}, {"cards": []}])
def test_invalid_daily_output_keeps_old_review(store, proposal):
    service = ReviewService(store)
    old = saved(store, ready(store))
    snapshot = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    with pytest.raises(ProactiveError):
        write_review_snapshot(store, snapshot, proposal)
    assert service.detail(old["id"]) == old


def test_empty_date_and_invalid_date_do_not_generate(store):
    for day in ("2026-10-20", "invalid"):
        with pytest.raises(ProactiveError):
            ReviewService(store).prepare_daily(DailyReviewGenerate(date=day))


def test_daily_uses_recording_date_and_shared_page_refresh_behavior(store):
    service = ReviewService(store)
    entry = ready(store, day=None, create_time="2026-10-20 12:00:00")
    old = saved(store, entry)
    with store.transaction() as db:
        db.write("UPDATE reviews SET has_interactive_page=1,interactive_page_url=? WHERE id=?",
                   ("/api/interactive-pages/review/1/old/index.html", old["id"]))
    snapshot = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    assert snapshot["entries"][0]["occurred_time"] is None
    result = write_review_snapshot(store, snapshot, {"content": prose(entry)})
    assert result["id"] == old["id"] and result["has_interactive_page"]
    assert result["interactive_page_url"] == "/api/interactive-pages/review/1/old/index.html"


def test_daily_commit_failure_preserves_content_and_page(store, monkeypatch):
    service = ReviewService(store)
    old = saved(store, ready(store))
    with store.transaction() as db:
        db.write("UPDATE reviews SET has_interactive_page=1,interactive_page_url=? WHERE id=?",
                   ("/api/interactive-pages/review/1/old/index.html", old["id"]))
    old = service.detail(old["id"])
    snapshot = service.prepare_daily(DailyReviewGenerate(date="2026-10-20"))
    commit = store._commit
    def fail(db):
        if db.total_changes:
            raise sqlite3.OperationalError("synthetic commit failure")
        commit(db)
    monkeypatch.setattr(store, "_commit", fail)
    with pytest.raises(sqlite3.OperationalError):
        write_review_snapshot(store, snapshot, {"content": "新日报"})
    monkeypatch.setattr(store, "_commit", commit)
    assert service.detail(old["id"]) == old


@pytest.mark.asyncio
async def test_daily_http_failure_retry_and_duplicate_submission(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    entry = await services.runtime.call(ready, services.runtime.storage)
    old = await services.runtime.call(saved, services.runtime.storage, entry)
    started, finish = asyncio.Event(), asyncio.Event()
    fail = True
    async def model(task, snapshot, database):
        started.set()
        await finish.wait()
        if fail:
            raise RuntimeError("synthetic model failure")
        await database({
            "operation": "update", "table": "reviews", "id": snapshot["current"]["id"],
            "values": {"content": prose(entry, "页面生成结果")},
            "source_entry_ids": [entry["id"]],
        })
    services.production.agent = model
    services.production.memory_agent = lambda task, reference: asyncio.sleep(0, result="Synthetic memory")
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            body = {"date": "2026-10-20"}
            first = asyncio.create_task(client.post("/api/reviews/daily/generate", json=body))
            await started.wait()
            assert services.production.generation_status()["review"]["generating"]
            duplicate = await client.post("/api/reviews/daily/generate", json=body)
            assert duplicate.status_code == 409
            finish.set()
            assert (await first).status_code == 502
            assert (await client.get(f"/api/reviews/{old['id']}")).json() == old
            fail = False
            result = await client.post("/api/reviews/daily/generate", json=body)
            assert result.status_code == 200 and result.json()["id"] == old["id"]
            assert "页面生成结果" in result.json()["content"]
            assert not services.production.generation_status()["review"]["generating"]
    finally:
        await services.close()


@pytest.mark.asyncio
async def test_shutdown_resolves_running_and_queued_manual_reviews(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    store = services.runtime.storage
    await services.runtime.call(ready, store, "第一天", "2026-10-20")
    await services.runtime.call(ready, store, "第二天", "2026-10-21")
    entered = asyncio.Event()
    async def agent(task, snapshot, database):
        entered.set()
        await asyncio.Event().wait()
    services.production.agent = agent
    first = asyncio.create_task(services.production.generate_review(DailyReviewGenerate(date="2026-10-20")))
    await asyncio.wait_for(entered.wait(), 3)
    second = asyncio.create_task(services.production.generate_review(DailyReviewGenerate(date="2026-10-21")))
    async def wait_for_queue():
        while len(services.production._review_waiters) != 2:
            await asyncio.sleep(0)
    await asyncio.wait_for(wait_for_queue(), 3)
    assert sorted(run["status"] for run in services.production._runs.values()) == ["queued", "running"]
    await services.close()
    outcomes = await asyncio.wait_for(asyncio.gather(first, second, return_exceptions=True), 3)
    assert all(isinstance(outcome, ProactiveError) for outcome in outcomes)
    assert all(run["status"] == "interrupted" for run in services.production._runs.values())
    assert services.production._review_waiters == services.production._manual_review_runs == {}