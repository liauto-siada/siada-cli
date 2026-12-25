"""Shared retrieval uses real SDK, temporary FTS/SQLite and deterministic model responses."""

import asyncio
import json
import sqlite3
import threading
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from agents import ModelResponse
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText

from siada.models.model_run_config import ModelRunConfig
from siada.services.proactive.journal_prompts import JOURNAL_TASK_PREFIX
from siada.services.proactive.models import ProactiveError
from siada.services.proactive.production import ProductionExecution, ProductionMemoryContext, Trigger
from siada.services.proactive.production_agent import run_production_agent
from siada.services.proactive.production_memory_agent import run_production_memory_agent
from tests.services.proactive.test_production import engine, ready, content, settled
from tests.services.proactive.test_production_agent import DatabaseModel, Provider
from tests.services.proactive.test_production_logging import production_logs, events


@pytest.fixture
def memory_config(monkeypatch):
    config = {"enabled": True}
    monkeypatch.setattr("siada.config.conf_store.get_conf_section",
                        lambda section: config if section == "memory" else {})
    return config


@pytest.fixture
def loaded_reference(monkeypatch):
    from siada.services.proactive import production_references
    reference = {"memory": {"user": ["Synthetic preference"], "memory": ["Synthetic fact"]}}

    def load(*_, **kwargs):
        result = kwargs.get("reference")
        if result is None:
            result = {}
        result.update(deepcopy(reference))
        return result

    reader = AsyncMock(side_effect=load)
    monkeypatch.setattr(production_references, "production_references", reader)
    return reference, reader


@pytest.mark.asyncio
async def test_multiple_real_searches_return_agent_summary_with_sources(
    tmp_path, monkeypatch, work_log_directory, memory_config, engine, loaded_reference,
):
    from siada.provider import provider_factory
    from siada.services.memory import MemoryDatabase, MemorySearch
    from siada.tools.memory import memory_tool

    home = tmp_path / "home"
    directory = home / ".siada-cli/workspace/memory"
    sessions = directory / "session"
    sessions.mkdir(parents=True)
    paths = ["session/2026-01-01-alpha.md", "session/2026-01-02-beta.md"]
    for path, text in zip(paths, ("ProjectAlpha uses SharedRule.", "ProjectBeta also uses SharedRule.")):
        (directory / path).write_text(text)
    db = MemoryDatabase(directory / "memory.db", enable_chinese=False)
    try:
        assert db.fts_available
        for path in paths:
            assert db.index_file(directory / path)
    finally:
        db.close()

    class MemoryPath(type(Path())):
        @classmethod
        def home(cls):
            return cls(home)

    monkeypatch.setattr(memory_tool, "Path", MemoryPath)
    monkeypatch.setattr(memory_tool, "MemorySearch",
                        lambda: MemorySearch(directory / "memory.db", enable_chinese=False))
    monkeypatch.setattr(memory_tool, "get_global_cache", lambda _: None)
    summary_calls = []

    async def summarize(content, query, path, detail_level):
        summary_calls.append((query, path))
        return f"Supported history: {content}"

    # Replace only the history summarizer's model call; tool dispatch, FTS and file reads are real.
    monkeypatch.setattr(memory_tool, "_summarize_session", summarize)
    final = f"SharedRule applies to both projects. Sources: {paths[0]}, {paths[1]}."

    class MemoryModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            self.inputs.append(kwargs["input"])
            self.system_instructions.append(kwargs["system_instructions"])
            self.tools.append({tool.name for tool in kwargs["tools"]})
            phase = len(self.inputs)
            if "## Memory preparation" not in kwargs["system_instructions"]:
                assert final in kwargs["system_instructions"]
                assert "search_memory" not in self.tools[-1]
                assert final not in kwargs["input"][0]["content"]
                output = [ResponseOutputMessage(
                    type="message", id=f"production-{phase}", status="completed", role="assistant",
                    content=[ResponseOutputText(type="output_text", text="No data update needed", annotations=[])],
                )]
            elif phase <= 2:
                output = [ResponseFunctionToolCall(
                    type="function_call", name="search_memory", call_id=f"search-{phase}",
                    arguments=json.dumps({"query": "ProjectAlpha" if phase == 1 else "SharedRule",
                                          "detail_level": "brief"}),
                )]
            else:
                outputs = [item["output"] for item in kwargs["input"]
                           if item.get("type") == "function_call_output"]
                assert len(outputs) == 2
                assert paths[0] in outputs[0] and all(path in outputs[1] for path in paths)
                output = [ResponseOutputMessage(
                    type="message", id="summary", status="completed", role="assistant",
                    content=[ResponseOutputText(type="output_text", text=final, annotations=[])],
                )]
            return ModelResponse(output=output, usage=Usage(), response_id=f"response-{phase}")

    model = MemoryModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider="default")))
    engine.memory_agent = run_production_memory_agent
    engine.agent = run_production_agent
    entry = ready(engine, "Connect ProjectAlpha and ProjectBeta")
    ids = await engine.trigger("record_persisted", content([entry]))
    runs = await settled(engine, ids)
    assert all(run["status"] == "succeeded" for run in runs)
    assert all(engine._memory_contexts[run_id].reference["summary"] == final for run_id in ids)
    assert len(model.inputs) == 5 and all(tools == {"search_memory"} for tools in model.tools[:3])
    assert loaded_reference[1].await_count == 1
    for instructions in model.system_instructions:
        assert instructions.startswith(JOURNAL_TASK_PREFIX)
        assert instructions.count(JOURNAL_TASK_PREFIX) == 1
    assert summary_calls == [("ProjectAlpha", paths[0]), ("SharedRule", paths[0]), ("SharedRule", paths[1])]
    user_input = json.loads(model.inputs[0][0]["content"])
    assert user_input["trigger_content"]["content"][0]["content"] == entry["content"]
    assert user_input["reference_only"]["memory"]["user"] == ["Synthetic preference"]
    transcript = (work_log_directory / "proactive_agent.log").read_text()
    assert "agent=ProductionMemorySearch" in transcript and "ProductionMemorySearch:production" in transcript
    assert "Tool Calls: 2" in transcript and f"Final output: {final}" in transcript


@pytest.mark.asyncio
async def test_summary_without_search_is_rejected(tmp_path, monkeypatch, memory_config):
    from siada.provider import provider_factory
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(DatabaseModel(submit=False)))
    task = {"work_dir": str(tmp_path), "trigger_reason": "record_persisted",
            "trigger_content": {"type": "user_note", "content": []}}
    with pytest.raises(ValueError, match="must search"):
        await run_production_memory_agent(task, {})


@pytest.mark.asyncio
@pytest.mark.parametrize("search_state", ["unavailable", "query_error", "unreadable", "no_match"])
async def test_search_outcome_reaches_engine_through_real_sdk(
    tmp_path, monkeypatch, memory_config, engine, loaded_reference, search_state,
):
    from siada.provider import provider_factory
    from siada.services.memory import MemoryDatabase, MemorySearch
    from siada.tools.memory import memory_tool

    home = tmp_path / "home"
    directory = home / ".siada-cli/workspace/memory"
    directory.mkdir(parents=True)
    db_path = directory / "memory.db"
    if search_state == "query_error":
        # This table is detected as initialized, but cannot execute an FTS query.
        with sqlite3.connect(db_path) as db:
            db.execute("CREATE TABLE chunks_fts (text TEXT)")
    elif search_state != "unavailable":
        db = MemoryDatabase(db_path, enable_chinese=False)
        try:
            assert db.fts_available
            if search_state == "unreadable":
                path = directory / "session/synthetic.md"
                path.parent.mkdir()
                path.write_text("SyntheticProject history")
                assert db.index_file(path)
                path.unlink()
        finally:
            db.close()

    class MemoryPath(type(Path())):
        @classmethod
        def home(cls):
            return cls(home)

    monkeypatch.setattr(memory_tool, "Path", MemoryPath)
    monkeypatch.setattr(memory_tool, "MemorySearch",
                        lambda: MemorySearch(db_path, enable_chinese=False))
    monkeypatch.setattr(memory_tool, "get_global_cache", lambda _: None)

    class SearchModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            self.inputs.append(kwargs["input"])
            if len(self.inputs) == 1:
                output = [ResponseFunctionToolCall(
                    type="function_call", name="search_memory", call_id="synthetic-search",
                    arguments=json.dumps({"query": "SyntheticProject", "detail_level": "brief"}),
                )]
            else:
                tool_outputs = [item["output"] for item in kwargs["input"]
                                if item.get("type") == "function_call_output"]
                assert len(tool_outputs) == 1
                if search_state == "no_match":
                    assert "No results found" in tool_outputs[0]
                else:
                    assert "error" in tool_outputs[0].lower()
                # A nonempty final answer cannot hide an unavailable search.
                output = [ResponseOutputMessage(
                    type="message", id="summary", status="completed", role="assistant",
                    content=[ResponseOutputText(type="output_text", text="Synthetic summary", annotations=[])],
                )]
            return ModelResponse(output=output, usage=Usage(), response_id="synthetic-response")

    model = SearchModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider="default")))
    engine.memory_agent = run_production_memory_agent
    engine.agent = AsyncMock()
    entry = ready(engine, "SyntheticProject new record")
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert all(run["status"] == "succeeded" for run in runs)
    assert len(model.inputs) == 2 and engine.agent.await_count == 2
    expected = {**loaded_reference[0], "search_status": "failed"}
    if search_state == "no_match":
        expected.update(search_status="succeeded", summary="Synthetic summary")
    assert all(call.args[0]["reference"] == expected for call in engine.agent.await_args_list)
    assert loaded_reference[1].await_count == 1

    # Existing callers keep their textual error/no-match behavior.
    legacy = await memory_tool._search_memory_impl_v2(None, "SyntheticProject", "brief")
    assert isinstance(legacy, str)
    assert ("not available" if search_state == "unavailable" else "No results found") in legacy


@pytest.mark.asyncio
async def test_engine_prepares_once_and_shares_final_summary_across_retries(
    engine, memory_config, loaded_reference,
):
    reference, reader = loaded_reference
    memory = AsyncMock(return_value="Consolidated result with source session/synthetic.md")
    engine.memory_agent = memory
    entry = ready(engine, "New supported intention")
    observed = []
    attempts = 0

    async def agent(task, snapshot, database):
        nonlocal attempts
        observed.append((task["application_type"], deepcopy(task["reference"])))
        assert task["reference"]["summary"] == memory.return_value
        # One production task must not mutate the shared cache used by its siblings.
        task["reference"]["summary"] = "Mutated local copy"
        if task["application_type"] == "topic" and attempts == 0:
            attempts += 1
            raise RuntimeError("Retry this task")

    engine.agent = agent
    ids = await engine.trigger("record_persisted", content([entry]))
    runs = await settled(engine, ids)
    assert all(run["status"] == "succeeded" for run in runs)
    assert [kind for kind, _ in observed] == ["goal", "topic", "topic"]
    assert all(value == {**reference, "summary": memory.return_value, "search_status": "succeeded"}
               for _, value in observed)
    assert memory.await_count == reader.await_count == 1
    assert memory.call_args.args[0]["trigger_content"]["content"][0]["id"] == entry["id"]
    assert "instructions" not in memory.call_args.args[0] and "strategy" not in memory.call_args.args[0]
    assert await engine.trigger("record_persisted", content([entry])) == ids
    await engine._queue.join()
    assert memory.await_count == 1
    assert all("reference" not in run["input"]["task"] for run in runs)
    assert len({id(engine._memory_contexts[i]) for i in ids}) == 1


@pytest.mark.asyncio
async def test_manual_retry_reuses_summary_and_new_trigger_searches_again(engine, memory_config, loaded_reference):
    memory = AsyncMock(side_effect=["First summary", "Second summary"])
    engine.memory_agent = memory
    first = ready(engine, "First record")

    async def fail_goal(task, snapshot, database):
        if task["application_type"] == "goal":
            raise ProactiveError("invalid_goal", "Synthetic failure", 400)

    engine.agent = fail_goal
    runs = await settled(engine, await engine.trigger("record_persisted", content([first])))
    goal = next(run for run in runs if run["input"]["task"]["application_type"] == "goal")
    topic = next(run for run in runs if run["input"]["task"]["application_type"] == "topic")
    assert goal["status"] == "failed" and memory.await_count == 1
    assert topic["error"] == "goal_generation_pending" and topic["input"]["attempts"] == 1
    observed = []

    async def agent(task, snapshot, database):
        observed.append(task["reference"]["summary"])

    engine.agent = agent
    await engine.retry(goal["run_id"])
    assert all(run["status"] == "succeeded" for run in await settled(engine, [goal["run_id"], topic["run_id"]]))
    assert memory.await_count == 1 and observed == ["First summary", "First summary"]
    second = ready(engine, "Different record")
    assert all(run["status"] == "succeeded" for run in await settled(
        engine, await engine.trigger("record_persisted", content([second]))))
    assert memory.await_count == 2 and observed == ["First summary"] * 2 + ["Second summary"] * 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [RuntimeError("Unavailable"), "", None, "timeout"])
async def test_failed_memory_preparation_is_shared_and_business_still_runs(
    engine, memory_config, loaded_reference, monkeypatch, failure, production_logs,
):
    from siada.services.proactive import production
    if failure == "timeout":
        async def wait(*args):
            await asyncio.Event().wait()
        memory = AsyncMock(side_effect=wait)
        monkeypatch.setattr(production, "MEMORY_SEARCH_TIMEOUT_SECONDS", 0.01)
    else:
        memory = AsyncMock(side_effect=failure) if isinstance(failure, Exception) else AsyncMock(return_value=failure)
    engine.memory_agent = memory
    observed = []

    async def agent(task, snapshot, database):
        observed.append(task["reference"])

    engine.agent = agent
    entry = ready(engine, "Synthetic record")
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert all(run["status"] == "succeeded" for run in runs)
    assert memory.await_count == 1 and len(observed) == 2
    assert all(value == {**loaded_reference[0], "search_status": "failed"} for value in observed)
    assert len(events(production_logs[0], "memory_preparation_failed")) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["memory", "async_profile", "sync_profile"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_reference_load_timeout_keeps_completed_reads_and_unblocks_business(
    engine, memory_config, monkeypatch, stage, enabled, production_logs,
):
    from siada.services.proactive import production, production_references

    memory_config["enabled"] = enabled
    monkeypatch.setattr(production, "MEMORY_SEARCH_TIMEOUT_SECONDS", 0.05)
    release = threading.Event()
    started = threading.Event()
    finished = threading.Event()
    cancelled = asyncio.Event()
    loaded = {"user": ["Synthetic preference"], "memory": ["Synthetic fact"]}

    def memory_reader():
        if stage == "memory":
            started.set()
            release.wait(3)
            finished.set()
        return deepcopy(loaded)

    async def async_profile():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    def sync_profile():
        started.set()
        release.wait(3)
        finished.set()
        return "Late profile must not enter the cache"

    monkeypatch.setattr(production_references, "memory_references", memory_reader)
    if stage != "memory":
        engine.profile_reader = async_profile if stage == "async_profile" else sync_profile
    engine.memory_agent = AsyncMock()
    engine.agent = AsyncMock()
    entry = ready(engine, "Synthetic record")
    try:
        ids = await engine.trigger("record_persisted", content([entry]))
        runs = await settled(engine, ids)
        assert started.is_set()
        assert all(run["status"] == "succeeded" for run in runs)
        assert engine.agent.await_count == 2
        engine.memory_agent.assert_not_awaited()
        expected = {"search_status": "failed"}
        if stage != "memory":
            expected["memory"] = loaded
        assert all(call.args[0]["reference"] == expected for call in engine.agent.await_args_list)
        assert all(engine._memory_contexts[i].reference == expected for i in ids)
        failures = events(production_logs[0], "memory_preparation_failed")
        assert len(failures) == 1 and 'error_type="TimeoutError"' in failures[0].getMessage()
        if stage == "async_profile":
            assert cancelled.is_set()
    finally:
        release.set()
    # Thread completion cannot publish a late read into shared reference state.
    if stage != "async_profile":
        assert await asyncio.to_thread(finished.wait, 3)
    assert all(engine._memory_contexts[i].reference == expected for i in ids)


@pytest.mark.asyncio
async def test_disabled_memory_skips_retrieval(engine, memory_config, loaded_reference):
    memory_config["enabled"] = False
    memory = AsyncMock(side_effect=AssertionError("Disabled memory must not search"))
    engine.memory_agent = memory
    observed = []

    async def agent(task, snapshot, database):
        observed.append(task["reference"]["search_status"])

    engine.agent = agent
    entry = ready(engine, "Synthetic record")
    runs = await settled(engine, await engine.trigger("record_persisted", content([entry])))
    assert all(run["status"] == "succeeded" for run in runs)
    assert observed == ["disabled"] * 2
    memory.assert_not_awaited()


@pytest.mark.asyncio
async def test_engine_shutdown_cancels_retrieval_before_any_business_agent(
    engine, memory_config, loaded_reference,
):
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def memory(task, reference):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    engine.memory_agent = memory
    engine.agent = AsyncMock()
    entry = ready(engine, "Synthetic record")
    ids = await engine.trigger("record_persisted", content([entry]))
    await asyncio.wait_for(started.wait(), 3)
    await engine.close()
    assert cancelled.is_set()
    assert all(engine.run(i)["status"] == "interrupted" for i in ids)
    assert engine._memory_contexts == {}
    engine.agent.assert_not_awaited()


@pytest.mark.asyncio
async def test_cancelled_preparation_is_not_cached_and_can_be_prepared_again(
    engine, memory_config, loaded_reference,
):
    entry = ready(engine, "Synthetic record")
    task = next(iter(engine.strategies.values())).build_task(
        Trigger(trigger_reason="record_persisted", trigger_content=content([entry])))
    context = ProductionExecution({"run_id": "synthetic-run", "input": {"task": task}})
    started = asyncio.Event()

    async def waiting(*args):
        started.set()
        await asyncio.Event().wait()

    engine.memory_agent = waiting
    operation = asyncio.create_task(engine._prepare_memory(context, task))
    await asyncio.wait_for(started.wait(), 3)
    operation.cancel()
    with pytest.raises(asyncio.CancelledError):
        await operation
    assert engine._memory_contexts["synthetic-run"].reference is None
    engine.memory_agent = AsyncMock(return_value="Prepared after cancellation")
    await engine._prepare_memory(context, task)
    assert engine._memory_contexts["synthetic-run"].reference["summary"] == "Prepared after cancellation"


@pytest.mark.asyncio
async def test_retention_releases_evicted_memory_contexts(engine, memory_config, loaded_reference):
    for index in range(1001):
        key = f"old-{index}"
        engine._runs[key] = {"status": "succeeded"}
        engine._memory_contexts[key] = ProductionMemoryContext(reference={"summary": "Old context"})
    engine.agent = AsyncMock()
    entry = ready(engine, "Synthetic record")
    ids = await engine.trigger("record_persisted", content([entry]))
    await settled(engine, ids)
    assert len(engine._runs) <= 1000
    assert set(engine._memory_contexts) == set(engine._runs)


@pytest.mark.asyncio
async def test_concurrent_preparation_of_sibling_contexts_runs_only_one_agent(
    engine, memory_config, loaded_reference,
):
    shared = ProductionMemoryContext()
    task = {"trigger_reason": "record_persisted", "trigger_content": {"type": "user_note", "content": []}}
    contexts = [ProductionExecution({"run_id": str(i), "input": {"task": task}}) for i in range(3)]
    for context in contexts:
        engine._memory_contexts[context.run["run_id"]] = shared

    async def summarize(*args):
        await asyncio.sleep(0)
        return "Shared summary"

    engine.memory_agent = AsyncMock(side_effect=summarize)
    await asyncio.gather(*(engine._prepare_memory(context, task) for context in contexts))
    assert engine.memory_agent.await_count == 1
    assert loaded_reference[1].await_count == 1
    assert shared.reference["summary"] == "Shared summary"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["default", "li"])
async def test_memory_agent_prefix_and_single_registered_tool_reach_http(
    tmp_path, monkeypatch, memory_config, provider_name,
):
    import httpx
    from openai import AsyncOpenAI
    from siada.provider import provider_factory
    from siada.provider.default.responses_transport import DefaultResponsesTransport
    from siada.provider.responses.responses_model import ResponsesModel
    from siada.tools.memory import memory_tool

    requests = []
    summary = "Consolidated context from session/synthetic.md"

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        assert body["instructions"].startswith(JOURNAL_TASK_PREFIX)
        assert body["instructions"].count(JOURNAL_TASK_PREFIX) == 1
        assert {tool.get("name") for tool in body["tools"]} == {"search_memory"}
        if len(requests) == 1:
            first_input = json.loads(body["input"][0]["content"])
            assert first_input["trigger_content"]["content"][0]["id"] == 4
            output = [{"type": "function_call", "name": "search_memory", "call_id": "search-1",
                       "id": "fc-1", "status": "completed",
                       "arguments": json.dumps({"query": "Project history", "detail_level": "brief"})}]
        else:
            assert any(item.get("call_id") == "search-1" for item in body["input"])
            output = [{"type": "message", "id": "summary", "role": "assistant", "status": "completed",
                       "content": [{"type": "output_text", "text": summary, "annotations": []}]}]
        return httpx.Response(200, json={
            "id": f"response-{len(requests)}", "created_at": 1, "object": "response",
            "model": "gpt-5.4", "status": "completed", "parallel_tool_calls": False,
            "tool_choice": "auto", "tools": [], "output": output,
        })

    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider=provider_name)))
    monkeypatch.setattr(memory_tool, "_search_memory_impl_v2", AsyncMock(return_value="Synthetic history"))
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
        task = {"work_dir": str(tmp_path), "trigger_reason": "record_persisted",
                "trigger_content": {"type": "user_note", "content": [
                    {"id": 4, "content": "New project note", "tags": []}]}}
        assert await run_production_memory_agent(task, {}) == summary
    assert len(requests) == 2