"""Short HTTP submission receipts track long production work without a model connection."""

import asyncio

import httpx
import pytest
from fastapi import FastAPI

from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.services.proactive.models import ProactiveError
from tests.services.proactive.test_review_summaries import write_generated_review
from tests.services.proactive.test_unified_review_generation import seed_review


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
async def test_short_submission_tracks_running_task_duplicate_and_completion(tmp_path, kind):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    target = await seed_review(services, kind)
    entered, release = asyncio.Event(), asyncio.Event()
    async def model(task, snapshot, database):
        entered.set()
        await release.wait()
        await write_generated_review(database, snapshot, "# Generated asynchronously")
    services.production.agent = model
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            body = {"date": "2026-10-20"}
            if kind != "daily":
                body.update(review_type=kind, source_dates=["2026-10-20" if kind == "weekly" else "2026-10-19"])
            response = await asyncio.wait_for(client.post("/api/reviews/generation-runs", json=body), 1)
            assert response.status_code == 202
            receipt = response.json()
            assert receipt["status"] == "queued"
            await asyncio.wait_for(entered.wait(), 3)
            status = await client.get("/api/reviews/generation-runs", params={"review_type": kind, "date": "2026-10-20"})
            assert status.json()["run"]["status"] == "running"
            duplicate = await client.post("/api/reviews/generation-runs", json=body)
            assert duplicate.status_code == 202 and duplicate.json()["run_id"] == receipt["run_id"]
            assert len(services.production._runs) == 1
            assert not {"input", "entries", "content"} & receipt.keys()
            release.set()
            await asyncio.wait_for(services.production._queue.join(), 3)
            result = (await client.get(f"/api/reviews/generation-runs/{receipt['run_id']}")).json()
            assert result["status"] == "succeeded" and result["review_id"] == target["id"]
            assert (await client.get(f"/api/reviews/{target['id']}")).json()["content"] == "# Generated asynchronously"
    finally:
        release.set()
        await services.close()


@pytest.mark.asyncio
async def test_failed_task_receipt_retry_and_invalid_queries(tmp_path):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    await seed_review(services, "daily")
    calls = 0
    async def model(task, snapshot, database):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise ProactiveError("invalid_review_output", "模型结果无效，请重试。")
        await write_generated_review(database, snapshot, "# Retry succeeded")
    services.production.agent = model
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            first = await client.post("/api/reviews/generation-runs", json={"date": "2026-10-20"})
            run_id = first.json()["run_id"]
            await asyncio.wait_for(services.production._queue.join(), 3)
            failed = (await client.get(f"/api/reviews/generation-runs/{run_id}")).json()
            assert failed["status"] == "failed" and failed["error"] == "invalid_review_output"
            assert failed["message"] == "模型结果无效，请重试。"
            retry = await client.post(f"/api/reviews/generation-runs/{run_id}/retry")
            assert retry.status_code == 202 and retry.json()["run_id"] == run_id
            await asyncio.wait_for(services.production._queue.join(), 3)
            assert (await client.get(f"/api/reviews/generation-runs/{run_id}")).json()["status"] == "succeeded"
            assert (await client.get("/api/reviews/generation-runs/missing")).status_code == 404
            assert (await client.get("/api/reviews/generation-runs", params={"review_type": "daily", "date": "bad"})).status_code == 422
            assert (await client.get("/api/reviews/generation-runs", params={"review_type": "daily", "date": "2026-10-21"})).json() == {"run": None}
    finally:
        await services.close()