"""Inspect serialized production HTTP bodies without contacting model services."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from openai import AsyncOpenAI

from siada.models.model_run_config import ModelRunConfig
from tests.services.proactive.test_production_agent import Provider
from siada.provider.default.responses_transport import DefaultResponsesTransport
from siada.provider.responses.responses_model import ResponsesModel
from siada.services.proactive.journal_prompts import JOURNAL_TASK_PREFIX, review_task
from siada.services.proactive.production import GoalStrategy, ReviewStrategy, TopicStrategy, Trigger
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["default", "li"])
@pytest.mark.parametrize("kind", ["topic", "goal", "topic_edit", "goal_edit", "daily", "daily_update", "review_repair"])
async def test_production_system_prefix_reaches_http_body(tmp_path, monkeypatch, provider_name, kind):
    from siada.provider import provider_factory
    from siada.services.proactive import production_references as reference_module
    from siada.services.proactive.reviews import ReviewService

    application = kind.removesuffix("_edit")
    previous_content = "## 首次尝试\n\n旧记录正文" if kind.endswith("_edit") else None
    strategy = TopicStrategy() if application == "topic" else GoalStrategy() if application == "goal" else ReviewStrategy()
    trigger = Trigger(trigger_reason="record_persisted",
                      trigger_content={"type": "user_note", "content": [
                          {"id": 1, "record_type": "raw", "content": "一次尝试", "tags": []}],
                          **({"previous_content": previous_content} if previous_content else {})}).checked()
    task = strategy.build_task(trigger)
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    task["work_dir"] = str(runtime.storage.root)
    trigger_entry = await runtime.call(runtime.storage.create, "entries", {
        "content": "一次尝试", "occurred_time": "2026-11-04 10:00:00",
    })
    background_content = "Full background note\n" + "record text " * 200 + "\nUntruncated ending"
    background_entry = await runtime.call(runtime.storage.create, "entries", {
        "content": background_content, "occurred_time": "2026-11-04 09:00:00",
    })
    background_topic = await runtime.call(runtime.storage.create, "topics", {"name": "Existing topic"})
    background_goal = await runtime.call(runtime.storage.create, "goals", {"title": "Existing goal"})
    snapshot = {"entries": [trigger_entry, background_entry]}
    current_review = None
    if application not in {"topic", "goal"}:
        if kind in {"daily_update", "review_repair"}:
            def save_existing_review():
                with runtime.storage.transaction() as db:
                    return ReviewService(runtime.storage)._write(db, {
                        "review_type": "daily", "start_date": "2026-11-04", "end_date": "2026-11-04",
                    }, "# Existing daily reflection\n\nPreviously saved review content", [background_entry["id"]])
            await runtime.call(save_existing_review)
        snapshot = (await runtime.call(ReviewService(runtime.storage).prepare, [trigger_entry["id"]]))[0]
        current_review = snapshot["current"]
        task.update({key: snapshot[key] for key in ("review_type", "start_date", "end_date")})
        task["allowed_entry_ids"] = sorted(entry["id"] for entry in snapshot["entries"])
        task["completed_actions"] = snapshot["statistics"]["actions"]
        task["instructions"] = review_task("2026-11-04", current_review)
    database = ApplicationDatabase(runtime, task, snapshot)
    task["storage"] = await runtime.call(database.description)
    task["reference"] = {"summary": "Shared consolidated context (session/synthetic.md)",
                         "memory": {"user": ["Synthetic preference"]}, "search_status": "succeeded"}
    if kind == "review_repair":
        task["repair_errors"] = ["Invalid source"]
    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        tool_names = {tool.get("name", tool["type"]) for tool in body["tools"]}
        assert "list_code_definition_names" not in tool_names
        assert "application_database" in tool_names
        assert "search_memory" not in tool_names
        assert not {"read_application_data", "propose_application_update"} & tool_names
        database_tool = next(tool for tool in body["tools"] if tool.get("name") == "application_database")
        description = database_tool["description"]
        assert 'operation:"query"' in description and 'operation:"insert"|"update"|"delete"' in description
        assert "limited to 200 rows" in description and "expected_row_version" in description
        assert "Each write commits before returning" in description
        assert "Progress status is todo/done" in description
        assert "Follow Application storage fields in the system prompt" in description
        assert "update_fields" not in description
        instructions = body["instructions"]
        assert instructions.startswith(JOURNAL_TASK_PREFIX)
        assert instructions.count(JOURNAL_TASK_PREFIX) == 1
        assert task["reference"]["summary"] in instructions
        assert "Synthetic preference" in instructions
        assert task["instructions"] not in instructions
        memory_section = instructions.split("\n## Relevant memory\n", 1)[1].split(
            "\n## Recent background\n", 1,
        )[0]
        assert "records of the user's work with the coding agent" in memory_section
        assert "profile, work habits, preferences and recent work context" in memory_section
        assert "retrieved and consolidated for the current notebook logs" in memory_section
        assert "explicit statements in the current logs take precedence" in memory_section
        background_section = instructions.split("\n## Recent background\n", 1)[1]
        assert "logs the user recently saved through the notebook feature" in background_section
        assert "recent thinking, ongoing work and experiences" in background_section
        assert "names of existing notebook topics and goals" in background_section
        background = json.loads(background_section.splitlines()[-1])
        assert background["entries"] == [{"id": background_entry["id"], "content": background_content}]
        assert background["topics"] == [{"id": background_topic["id"], "name": "Existing topic"}]
        assert background["goals"] == [{"id": background_goal["id"], "title": "Existing goal"}]
        assert "Update existing applications of the current type first" in instructions
        assert "Create an application only when none fits" in instructions
        assert "duplicates existing content or adds no" in instructions
        database_section = instructions.split("## Database storage and editing\n", 1)[1].split(
            "\n## Application files", 1,
        )[0]
        assert 'operation:"query"' not in database_section
        assert "expected_row_version" not in database_section
        assert "status is todo/done" not in database_section
        assert "source identifies a content basis" in database_section
        assert "Preserve these owners" in database_section
        field_section = instructions.split("## Application storage fields\n", 1)[1].split(
            "\n## Application storage\n", 1,
        )[0]
        assert instructions.count("## Application storage fields\n") == 1
        assert 'only for operation="update"' in field_section
        assert "not an insert-parameter" in field_section
        assert "complete Markdown in values.content" in field_section
        assert "source_entry_ids" in field_section
        assert "card_schema" not in instructions and "Six block types" not in instructions
        assert "targets do not guarantee that files exist" in field_section
        assert "at most 20 recently updated topics" in field_section
        file_section = instructions.split("## Application files\n", 1)[1].split(
            "\n## Review content\n", 1,
        )[0]
        file_section = " ".join(file_section.split())
        assert "insert it without file references" in file_section
        assert "then register their absolute paths" in file_section
        assert "After renaming an object" in file_section
        request_text = instructions + task["instructions"] + description
        for rule in (
            "duplicates existing content or adds no",
            "Read registered files with native file tools before editing",
            "Review source relationships are maintained automatically",
            "Use this prepared context without repeating the memory search",
        ):
            assert request_text.count(rule) == 1
        assert "Application data writing principles" not in instructions
        assert "If the supplied records add no new information" not in task["instructions"]
        assert "insert it without file references" not in field_section
        assert "change review sources" not in description.lower()
        storage = json.loads(instructions.split("\n## Application storage\n", 1)[1].split(
            "\n## Relevant memory\n", 1,
        )[0])
        assert storage["application_paths"]["goals"][0]["title"] == "Existing goal"
        assert "name" not in storage["application_paths"]["goals"][0]
        assert "run_status" not in storage["vocabulary"]
        assert "Each run generates or updates only the application type selected by task.application_type." in instructions
        assert "do not modify their rows, files or relationships" in instructions
        assert "## Task background" in instructions
        assert "task.application_type" in instructions and "task.trigger_content.content" in instructions
        assert "after notebook records are finalized or the user requests a calendar review" in instructions
        assert "Only note IDs returned by the business" not in instructions
        assert "topic_changed" not in instructions
        assert 'operation:"delete"' not in instructions
        if application == "goal":
            assert "goals.overview_plan_path" in instructions
            assert "parent_id" in instructions and "goal_progress" in instructions
        assert str(runtime.storage.path) in instructions
        assert str(runtime.storage.root / "topics") in instructions
        first_text = body["input"][0]["content"]
        assert first_text.startswith(task["instructions"])
        if application == "goal":
            assert "Do not create a goal if the record does not support a concrete todo." in first_text
            assert "The tool creates the goal, first todo and source links together." in description
        first_input = json.loads(first_text.split("\n\n## Task data\n", 1)[1])
        trigger_content = first_input["task"]["trigger_content"]
        assert trigger_content["content"][0]["content"] == trigger_entry["content"]
        if previous_content is not None:
            assert trigger_content["previous_content"] == previous_content
            assert "The user edited and saved an existing notebook record." in first_text
            assert "Focus updates\non meaningful additions, corrections and removals." in first_text
        else:
            assert "previous_content" not in trigger_content
            assert "## Edited notebook record" not in first_text
        assert set(first_input) == {"task"}
        assert "work_dir" not in first_input["task"]
        assert "instructions" not in first_input["task"]
        assert "reference" not in first_input["task"]
        assert task["reference"]["summary"] not in first_text
        assert trigger_entry["content"] not in instructions
        assert first_text.count(trigger_entry["content"]) == 1
        assert background_content not in first_text
        if application not in {"topic", "goal"}:
            assert "daily review for 2026-11-04" in first_text
            assert first_input["task"]["allowed_entry_ids"] == sorted(
                entry["id"] for entry in snapshot["entries"])
            assert first_input["task"]["completed_actions"] == snapshot["statistics"]["actions"]
            review_input = json.loads(task["instructions"].split("\n## Current daily review\n", 1)[1])
            if current_review:
                assert review_input == {key: current_review[key] for key in
                                        ("id", "review_type", "start_date", "end_date", "content")}
                assert "Previously saved review content" in first_text
            else:
                assert review_input is None
        if kind == "review_repair":
            assert first_input["task"]["repair_errors"] == ["Invalid source"]
        phase = len(requests) - 1
        if phase < 2:
            name = "application_database"
            arguments = {"request_json": json.dumps({"operation": "query", "sql": "SELECT * FROM topics"})}
            output = [{"type": "function_call", "name": name, "arguments": json.dumps(arguments),
                       "call_id": f"call-{phase}", "id": f"fc-{phase}", "status": "completed"}]
        else:
            output = [{"type": "message", "id": "msg-synthetic", "role": "assistant",
                       "status": "completed", "content": [
                           {"type": "output_text", "text": "已提交提案", "annotations": []}]}]
        return httpx.Response(200, json={
            "id": f"resp-synthetic-{phase}", "created_at": 1, "object": "response",
            "model": "gpt-5.4", "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [], "output": output,
        })

    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider=provider_name)))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda section: {
        "llm_config": {"model": "gpt-5.4", "provider": provider_name},
        "memory": {"enabled": False},
    }.get(section, {}))
    monkeypatch.setattr(reference_module, "production_references", AsyncMock(return_value={}))

    async with AsyncOpenAI(
        api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
    ) as client:
        if provider_name == "li":
            module = pytest.importorskip("siada.internal.provider.li.responses_transport")
            monkeypatch.setattr(module, "AsyncOpenAI", lambda **kwargs: client)
            monkeypatch.setattr(module, "ensure_valid_auth", AsyncMock())
            transport = module.LiProxyResponsesTransport(
                "gpt-5.4", endpoint=("https://responses.example/v1", "openai"))
            monkeypatch.setattr(transport, "_build_headers", lambda *args: {})
        else:
            transport = DefaultResponsesTransport()
            monkeypatch.setattr(transport, "_get_client", lambda: client)
        model = ResponsesModel("gpt-5.4", transport)
        monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
        assert not any((await run_production_agent(task, snapshot, database)).values())
    await runtime.close()
    assert len(requests) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["default", "li"])
async def test_daily_completed_actions_reach_model_request(tmp_path, monkeypatch, provider_name):
    from siada.provider import provider_factory
    from siada.services.proactive import production_references as reference_module
    from siada.services.proactive.business_services.goals import GoalService
    from siada.services.proactive.business_services.journal import JournalService
    from siada.services.proactive.production import ProductionEngine
    from siada.services.proactive.reviews import DailyReviewGenerate
    from tests.services.proactive.production_helpers import save_review
    from tests.services.proactive.test_storage import parents

    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    journal = JournalService(runtime)
    async def agent(task, snapshot, database):
        await run_production_agent(task, snapshot, database)
        await save_review(database, snapshot, "# Synthetic daily review")

    engine = ProductionEngine(runtime, GoalService(runtime.storage, journal), agent=agent)
    store = runtime.storage
    days = ["2026-11-04", "2026-11-05", "2026-11-06"]
    entries = [await runtime.call(store.create, "entries", {
        "content": f"Thinking recorded on {day}", "occurred_time": day + " 12:00:00",
    }) for day in days]
    goal = await runtime.call(store.create, "goals", {"title": "Independent goal"})
    goal_database = ApplicationDatabase(runtime, {"application_type": "goal"}, {})
    todos = []
    for title, completed_at in (
        ("Completed at day start", "2026-11-04 00:00:00"),
        ("Completed at day end", "2026-11-04 23:59:59"),
        ("Completed on next day", "2026-11-05 00:00:00"),
        ("Still pending", None),
    ):
        todo = await runtime.call(store.create, "goal_progress", {
            "progress_type": "todo", "parent_id": goal["id"], "title": title,
        }, expected_versions=await runtime.call(parents, store, goal["id"]))
        if completed_at:
            response = await goal_database({
                "operation": "update", "table": "goal_progress", "id": todo["id"],
                "expected_row_version": todo["row_version"],
                "values": {"status": "done", "completed_at": completed_at},
            })
            todo = response["row"]
        todos.append(todo)

    expected = {
        days[0]: [{key: todo[key] for key in ("id", "title", "completed_at")}
                  | {"goal_id": goal["id"]} for todo in todos[:2]],
        days[1]: [{key: todos[2][key] for key in ("id", "title", "completed_at")}
                  | {"goal_id": goal["id"]}],
        days[2]: [],
    }
    requests = {}

    def respond(request):
        body = json.loads(request.content)
        task = json.loads(body["input"][0]["content"].split("\n\n## Task data\n", 1)[1])["task"]
        day = task["start_date"]
        assert task["completed_actions"] == expected[day]
        assert task["allowed_entry_ids"] == [entries[days.index(day)]["id"]]
        assert "Still pending" not in body["input"][0]["content"]
        assert "task.completed_actions" in body["input"][0]["content"]
        requests[day] = task["completed_actions"]
        return httpx.Response(200, json={
            "id": f"resp-{day}", "created_at": 1, "object": "response", "model": "gpt-5.4",
            "status": "completed", "parallel_tool_calls": False, "tool_choice": "auto", "tools": [],
            "output": [{"type": "message", "id": f"msg-{day}", "role": "assistant",
                        "status": "completed", "content": [
                            {"type": "output_text", "text": "Done", "annotations": []}]}],
        })

    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider=provider_name)))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda section: {
        "llm_config": {"model": "gpt-5.4", "provider": provider_name},
        "memory": {"enabled": False},
    }.get(section, {}))
    monkeypatch.setattr(reference_module, "production_references", AsyncMock(return_value={}))
    try:
        async with AsyncOpenAI(
            api_key="synthetic-key", base_url="https://responses.example/v1", max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(respond)),
        ) as client:
            if provider_name == "li":
                module = pytest.importorskip("siada.internal.provider.li.responses_transport")
                monkeypatch.setattr(module, "AsyncOpenAI", lambda **kwargs: client)
                monkeypatch.setattr(module, "ensure_valid_auth", AsyncMock())
                transport = module.LiProxyResponsesTransport(
                    "gpt-5.4", endpoint=("https://responses.example/v1", "openai"))
                monkeypatch.setattr(transport, "_build_headers", lambda *args: {})
            else:
                transport = DefaultResponsesTransport()
                monkeypatch.setattr(transport, "_get_client", lambda: client)
            model = ResponsesModel("gpt-5.4", transport)
            monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
            async with asyncio.timeout(10):
                for day in days:
                    await engine.generate_review(DailyReviewGenerate(date=day))
        assert requests == expected
    finally:
        await engine.close()
        await journal.close()
        await runtime.close()