"""Use the real engine, SDK Agent/tool loop and SQLite; replace only model responses."""

import json
from types import SimpleNamespace

import httpx
import pytest
from agents import ModelResponse
from agents.usage import Usage
from fastapi import FastAPI
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from siada.agent_hub.proactive.web.services import ProactiveWebServices
from siada.models.model_run_config import ModelRunConfig
from siada.services.proactive.journal_prompts import JOURNAL_TASK_PREFIX, review_task
from siada.services.proactive.reviews import DailyReviewGenerate
from tests.services.proactive.test_production_agent import DatabaseModel, Provider
from tests.services.proactive.test_review_summaries import summarize
from tests.services.proactive.test_reviews import ready, saved


class ReviewModel(DatabaseModel):
    """Return tool calls while retaining the actual wire input for assertions."""

    def __init__(self):
        super().__init__()
        self.tasks = []
        self.fail_before_write = False
        self.fail_after_write = False

    async def get_response(self, *args, **kwargs):
        self.inputs.append(kwargs["input"])
        self.system_instructions.append(kwargs["system_instructions"])
        self.tools.append({tool.name for tool in kwargs["tools"]})
        items = kwargs["input"]
        message = next(item["content"] for item in items
                       if item.get("role") == "user" and isinstance(item.get("content"), str)
                       and "## Task data\n" in item["content"])
        task = json.loads(message.split("## Task data\n", 1)[1])["task"]
        task["instructions"] = message.split("\n\n## Task data\n", 1)[0]
        phase = sum(item.get("type") == "function_call_output" for item in items)
        if phase == 0:
            self.tasks.append(task)
            if self.fail_before_write:
                raise RuntimeError("Synthetic model failure before write")
            request = {"operation": "query", "sql": "SELECT * FROM reviews ORDER BY id"}
        elif phase in {1, 2}:
            if phase == 2 and self.fail_after_write:
                raise RuntimeError("Synthetic model failure after committed write")
            current = json.loads(task["instructions"].split(f"## Current {task['review_type']} review\n")[1])
            # These tests start with a saved review and perform two committed updates.
            request = {
                "operation": "update", "table": "reviews", "id": current["id"],
                "values": {"content": f"# Agent update {phase}\n\n[依据](#journal/{task['allowed_entry_ids'][0]})"},
                "source_entry_ids": task["allowed_entry_ids"],
            }
        else:
            return ModelResponse(output=[ResponseOutputMessage(
                type="message", id="done", status="completed", role="assistant",
                content=[ResponseOutputText(type="output_text", text="已保存", annotations=[])],
            )], usage=Usage(), response_id="synthetic-final")
        return ModelResponse(output=[ResponseFunctionToolCall(
            type="function_call", name="application_database", call_id=f"review-{phase}",
            arguments=json.dumps({"request_json": json.dumps(request)}),
        )], usage=Usage(), response_id=f"synthetic-review-{phase}")


@pytest.fixture
def review_model(monkeypatch):
    from siada.provider import provider_factory
    from siada.services.proactive import production, production_agent
    model = ReviewModel()
    monkeypatch.setattr(production, "run_production_agent", production_agent.run_production_agent)
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider="default")))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {})
    return model


async def seed_review(services, kind):
    store = services.runtime.storage
    entry = await services.runtime.call(ready, store, "本期记录", "2026-10-20")
    daily = await services.runtime.call(saved, store, entry)
    if kind == "daily":
        target = daily
    else:
        weekly = await services.runtime.call(
            summarize, store, "weekly", "2026-10-20", ["2026-10-20"], "# Existing weekly review")
        target = weekly if kind == "weekly" else await services.runtime.call(
            summarize, store, "monthly", "2026-10-20", ["2026-10-19"], "# Existing monthly review")
    await services.runtime.call(ready, store, "历史背景记录", "2026-09-01")
    return target


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["daily", "weekly", "monthly"])
async def test_manual_period_uses_memory_old_review_and_real_sdk_tools(tmp_path, review_model, production_memory_boundaries, kind):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    target = await seed_review(services, kind)
    app = FastAPI()
    services.configure_routes(app)
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
            body = {"date": "2026-10-20"}
            endpoint = "/api/reviews/daily/generate"
            if kind != "daily":
                body.update(review_type=kind, source_dates=["2026-10-20" if kind == "weekly" else "2026-10-19"])
                endpoint = "/api/reviews/generate"
            response = await client.post(endpoint, json=body)
        assert response.status_code == 200, response.text
        result = response.json()
        assert result["id"] == target["id"] and result["content"].startswith("# Agent update 2")
        assert result["source_review_ids"] == target["source_review_ids"]
        assert len(review_model.inputs) == 4
        assert production_memory_boundaries.await_count == 1
        task = review_model.tasks[0]
        assert task["application_type"] == "review" and task["review_type"] == kind
        current = json.loads(task["instructions"].split(f"## Current {kind} review\n")[1])
        assert current["content"] == target["content"]
        for instructions, tools in zip(review_model.system_instructions, review_model.tools):
            assert instructions.startswith(JOURNAL_TASK_PREFIX) and instructions.count(JOURNAL_TASK_PREFIX) == 1
            assert "No relevant synthetic history." in instructions
            assert "历史背景记录" in instructions
            assert {"application_database", "run_cmd", "todo_write"}.issubset(tools)
        if kind == "daily":
            assert task["instructions"] == review_task("2026-10-20", target)
        else:
            assert task["selected_reviews"][0]["source_entry_ids"] == result["source_entry_ids"]
        assert len(services.production._runs) == 1
        assert next(iter(services.production._runs.values()))["status"] == "succeeded"
    finally:
        await services.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("after_write", [False, True])
async def test_manual_review_uses_production_retry_and_committed_write_semantics(
    tmp_path, review_model, production_memory_boundaries, after_write,
):
    services = ProactiveWebServices(tmp_path)
    await services.initialize()
    services.runtime.start()
    target = await seed_review(services, "daily")
    review_model.fail_before_write = not after_write
    review_model.fail_after_write = after_write
    try:
        with pytest.raises(Exception, match="回顾生成失败"):
            await services.production.generate_review(DailyReviewGenerate(date="2026-10-20"))
        run = next(iter(services.production._runs.values()))
        assert run["status"] == "failed" and run["input"]["attempts"] == (1 if after_write else 3)
        assert production_memory_boundaries.await_count == 1
        current = await services.runtime.call(services.reviews.detail, target["id"])
        assert current["content"] == ("# Agent update 1\n\n[依据](#journal/1)" if after_write else target["content"])
        assert not services.production.generation_status()["review"]["generating"]
    finally:
        await services.close()