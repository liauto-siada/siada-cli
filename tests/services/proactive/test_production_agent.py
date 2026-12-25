"""Run the real SDK tool loop with a deterministic model and fresh contexts."""

import json

import httpx
import pytest
from agents import Model, ModelProvider, ModelResponse, RunContextWrapper
from agents.tool_context import ToolContext
from agents.usage import Usage
from openai.types.responses import ResponseFunctionToolCall, ResponseOutputMessage, ResponseOutputText
from openai.types.responses import ResponseApplyPatchToolCall

from siada.services.proactive.application_database import ApplicationDatabase
from siada.services.proactive.db.journal_db import CloudJournalDBService
from siada.services.proactive.runtime import ProactiveRunRuntime
from siada.services.proactive.storage import ProactiveStorage
from siada.services.proactive.production_agent import get_production_tools, run_production_agent
from siada.services.proactive.production_references import production_references
from siada.services.proactive.journal_prompts import (
    JOURNAL_TASK_PREFIX, goal_task, review_task, topic_task,
)


class DatabaseModel(Model):
    def __init__(self, submit=True):
        self.inputs = []
        self.system_instructions = []
        self.tools = []
        self.submit = submit

    async def get_response(self, *args, **kwargs):
        self.inputs.append(kwargs["input"])
        self.system_instructions.append(kwargs["system_instructions"])
        self.tools.append({tool.name for tool in kwargs["tools"]})
        phase = (len(self.inputs) - 1) % 3 if self.submit else 2
        if phase < 2:
            name = "application_database"
            request = ({"operation": "query", "sql": "SELECT * FROM entries"} if phase == 0 else
                       {"operation": "insert", "table": "topics",
                        "values": {"name": f"主题-{len(self.inputs)}"}})
            arguments = {"request_json": json.dumps(request)}
            output = [ResponseFunctionToolCall(type="function_call", name=name,
                arguments=json.dumps(arguments), call_id=f"call-{len(self.inputs)}")]
        else:
            output = [ResponseOutputMessage(type="message", id="message", status="completed",
                role="assistant", content=[ResponseOutputText(type="output_text", text="已完成", annotations=[])])]
        return ModelResponse(output=output, usage=Usage(), response_id="synthetic-response")

    async def stream_response(self, *args, **kwargs):
        raise AssertionError("This offline test uses the SDK's nonstreaming tool loop")
        yield


class Provider(ModelProvider):
    def __init__(self, model):
        self.model = model

    def get_model(self, model_name):
        return self.model

    def get_token_counting_info(self, model_name):
        from siada.provider.token_counting import token_counting_info_from_model
        return token_counting_info_from_model(self.model)


@pytest.mark.asyncio
async def test_real_sdk_loop_updates_database_and_native_markdown(tmp_path, monkeypatch, work_log_directory):
    from siada.provider import provider_factory
    from siada.services.proactive import production_references as reference_module
    from siada.models.model_run_config import ModelRunConfig
    from types import SimpleNamespace

    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    database = ApplicationDatabase(runtime, {"application_type": "topic"}, {})
    target = runtime.storage.root / "topics/SDK主题.md"

    class NativeTopicModel(DatabaseModel):
        async def get_response(self, *args, **kwargs):
            self.inputs.append(kwargs["input"])
            phase = len(self.inputs) - 1
            if phase == 0:
                request = {"operation": "insert", "table": "topics", "values": {"name": "SDK主题"}}
            elif phase == 1:
                assert runtime.storage.get("topics", 1)["name"] == "SDK主题"
                output = [ResponseApplyPatchToolCall(
                    id="patch-create", type="apply_patch_call", call_id="create-markdown", status="completed",
                    operation={"type": "create_file", "path": str(target), "diff": "+# SDK主题\n+原生文件更新\n"},
                )]
                return ModelResponse(output=output, usage=Usage(), response_id="synthetic-patch")
            elif phase == 2:
                assert target.read_text().strip() == "# SDK主题\n原生文件更新"
                request = {"operation": "update", "table": "topics", "id": 1,
                           "values": {"content_path": str(target)}}
            elif phase == 3:
                request = {"operation": "list"}
            elif phase == 4:
                request = {"operation": "create", "name": "学习"}
            elif phase == 5:
                request = {"operation": "link", "tag_id": 1, "application_type": "topic", "application_id": 1}
            else:
                assert runtime.storage.get("topics", 1)["content_path"] == str(target)
                return ModelResponse(output=[ResponseOutputMessage(
                    type="message", id="done", status="completed", role="assistant",
                    content=[ResponseOutputText(type="output_text", text="已保存", annotations=[])],
                )], usage=Usage(), response_id="synthetic-done")
            return ModelResponse(output=[ResponseFunctionToolCall(
                type="function_call", name="application_database" if phase < 3 else "application_tags",
                call_id=f"db-{phase}",
                arguments=json.dumps({"request_json": json.dumps(request)}),
            )], usage=Usage(), response_id=f"synthetic-{phase}")

    model = NativeTopicModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda _: Provider(model))
    monkeypatch.setattr(ModelRunConfig, "get_default_config", staticmethod(
        lambda: SimpleNamespace(model_name="gpt-5.4", provider="default")))
    monkeypatch.setattr("siada.config.conf_store.get_conf_section", lambda _: {})
    async def references(profile_reader=None):
        return {}
    monkeypatch.setattr(reference_module, "production_references", references)
    try:
        result = await run_production_agent(
            {"work_dir": str(runtime.storage.root), "storage": await runtime.call(database.description),
             "application_type": "topic", "instructions": topic_task()}, {}, database)
        assert result["topicIds"] == [1]
        assert runtime.storage.read_file("topics", 1, "content").strip() == "# SDK主题\n原生文件更新"
        assert len(model.inputs) == 7
        transcript = (work_log_directory / "proactive_agent.log").read_text()
        assert "TRACE STARTED" in transcript and "TRACE ENDED" in transcript
        assert "Model Calls: 7" in transcript and "Tool Calls: 6" in transcript
        assert "Function: application_database" in transcript
        assert "Function: application_tags" in transcript
        assert "Function: apply_patch" in transcript
        assert "Tool finished: apply_patch call_id=create-markdown status=completed" in transcript
        assert f"'path': '{target}'" in transcript and "'diff': '+# SDK主题" in transcript
        assert "Input: None" not in transcript
        assert '"operation": "insert"' in transcript and '"content_path"' in transcript
        assert "原生文件更新" in transcript and "Final output: 已保存" in transcript
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_sdk_database_writes_use_production_tools_and_fresh_task_input(tmp_path, monkeypatch):
    from siada.provider import provider_factory
    model = DatabaseModel()
    monkeypatch.setattr(provider_factory, "get_provider", lambda name: Provider(model))
    reference = {"memory": {"memory": ["Reference information only"]},
                 "summary": "Consolidated retrieved context (session/synthetic.md)",
                 "search_status": "succeeded"}
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    tasks = [
        {"strategy": "TopicStrategy", "instructions": topic_task()},
        {"strategy": "GoalStrategy", "instructions": goal_task()},
        {"strategy": "ReviewStrategy", "instructions": review_task()},
        {"strategy": "ReviewStrategy", "instructions": review_task(),
         "repair_errors": ["Invalid source"]},
    ]
    try:
        for index, task in enumerate(tasks):
            database = ApplicationDatabase(runtime, task, {"entries": []})
            task["work_dir"] = str(runtime.storage.root)
            task["storage"] = await runtime.call(database.description)
            task["reference"] = reference
            original_task = dict(task)
            result = await run_production_agent(task, {"entries": []}, database)
            assert result["topicIds"] == [index + 1]
            assert task == original_task
            for instructions in model.system_instructions[-3:]:
                assert instructions.startswith(JOURNAL_TASK_PREFIX)
                assert instructions.count(JOURNAL_TASK_PREFIX) == 1
                assert task["instructions"] not in instructions
                assert str(runtime.storage.path) in instructions
                assert "goal_progress" in instructions and "topics.content_path" in instructions
                assert "Produce Chinese" not in instructions
                assert "Reference information only" in instructions
                assert reference["summary"] in instructions
            user_text = model.inputs[-3][0]["content"]
            assert user_text.startswith(task["instructions"])
            user_input = json.loads(user_text.split("\n\n## Task data\n", 1)[1])
            assert "instructions" not in user_input["task"] and "storage" not in user_input["task"]
            assert "reference" not in user_input["task"]
            assert set(user_input) == {"task"}
            assert "work_dir" not in user_input["task"]
            assert user_input["task"]["strategy"] == task["strategy"]
    finally:
        await runtime.close()
    assert len(model.inputs) == 12
    assert all(len(model.inputs[index]) == 1 for index in (0, 3, 6, 9))
    assert json.loads(model.inputs[9][0]["content"].split("\n\n## Task data\n", 1)[1])["task"]["repair_errors"] == ["Invalid source"]
    assert reference["summary"] not in model.inputs[0][0]["content"]
    required = {"application_database", "run_cmd", "regex_search_files"}
    assert required.issubset(model.tools[0])
    assert "run_subtask" not in model.tools[0]
    assert all("list_code_definition_names" not in tools for tools in model.tools)
    assert all(not {"read_application_data", "propose_application_update"} & tools for tools in model.tools)
    assert {"edit_file", "apply_patch"} & model.tools[0]


@pytest.mark.parametrize("model_name", ["gpt-5.4", "claude-sonnet-5"])
def test_production_tool_registration_preserves_model_settings(
    monkeypatch, model_name,
):
    monkeypatch.setattr(
        "siada.tools.coder.run_powershell.get_run_powershell_tool_if_available", lambda: None,
    )

    async def read(*args):
        return {"entries": []}

    names = {tool.name for tool in get_production_tools(model_name, read)}
    expected = {"regex_search_files", "run_cmd", "todo_write",
                "application_database", "application_tags"}
    expected.update({"read_file", "apply_patch"} if model_name == "gpt-5.4" else {"edit_file"})
    assert names == expected


@pytest.mark.asyncio
async def test_production_database_tool_guides_cloud_query_repair(tmp_path, monkeypatch):
    journal_cloud = pytest.importorskip("siada.internal.services.journal_cloud")
    goals_sql = "SELECT id FROM goals WHERE id=?"
    topics_sql = "SELECT id FROM topics WHERE id=?"
    rejected_sql = f"{goals_sql} UNION ALL {topics_sql}"
    requests = []

    async def authenticate():
        return "alice", "synthetic-token"

    def respond(request):
        body = json.loads(request.read())
        requests.append(body["sql"])
        assert request.url.path == "/siada/cli/journal/execute"
        assert request.headers["Authorization"] == "Bearer synthetic-token"
        assert request.headers["X-Siada-User-ID"] == "alice"
        assert body["resultMode"] == "queryAgent"
        if body["sql"] == rejected_sql:
            assert body["params"] == [1, 2]
            return httpx.Response(400, json={"error": "invalid_query"})
        assert (body["sql"], body["params"]) in [(goals_sql, [1]), (topics_sql, [2])]
        return httpx.Response(200, json={"rows": [{"id": body["params"][0]}], "truncated": False})

    monkeypatch.setattr("siada.internal.services.idaas.auth_store.ensure_valid_auth", authenticate)
    monkeypatch.setattr(journal_cloud, "_base_url", lambda: "https://journal.example")
    storage = ProactiveStorage(tmp_path, enable_cloud=True)
    runtime = ProactiveRunRuntime(storage)
    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(storage, "_open_journal_db", lambda: CloudJournalDBService(
            journal_cloud.JournalDatabaseTransport(client=client),
        ))
        await runtime.initialize()
        runtime.start()
        try:
            database = ApplicationDatabase(runtime, {}, {})
            tool = next(tool for tool in get_production_tools("gpt-5.4", database)
                        if tool.name == "application_database")
            assert "Cloud query syntax" in tool.description
            assert "UNION/UNION ALL" in tool.description and "WITH/CTEs" in tool.description

            async def query(sql, params):
                arguments = json.dumps({"request_json": json.dumps({
                    "operation": "query", "sql": sql, "parameters": params,
                })})
                context = ToolContext.from_agent_context(
                    RunContextWrapper(context=None), f"query-{len(requests)}",
                    tool_name=tool.name, tool_arguments=arguments,
                )
                return await tool.on_invoke_tool(context, arguments)

            error = await query(rejected_sql, [1, 2])
            assert "invalid_query" in error and "one read-only SELECT" in error
            assert "Split UNION/UNION ALL or independent lookups into separate calls" in error
            assert json.loads(await query(goals_sql, [1])) == {"rows": [{"id": 1}], "truncated": False}
            assert json.loads(await query(topics_sql, [2])) == {"rows": [{"id": 2}], "truncated": False}
            assert requests == [rejected_sql, goals_sql, topics_sql]
        finally:
            await runtime.close()


@pytest.mark.asyncio
async def test_final_prose_returns_empty_write_receipt(tmp_path, monkeypatch):
    from siada.provider import provider_factory
    from siada.services.proactive import production_references as reference_module
    monkeypatch.setattr(provider_factory, "get_provider", lambda name: Provider(DatabaseModel(submit=False)))
    async def reference(profile_reader=None):
        return {}
    monkeypatch.setattr(reference_module, "production_references", reference)
    runtime = ProactiveRunRuntime(ProactiveStorage(tmp_path))
    await runtime.initialize()
    runtime.start()
    database = ApplicationDatabase(runtime, {}, {})
    try:
        result = await run_production_agent(
            {"work_dir": str(runtime.storage.root), "storage": await runtime.call(database.description)}, {}, database)
        assert not any(result.values())
        assert runtime.storage.list("topics") == []
    finally:
        await runtime.close()


@pytest.mark.asyncio
async def test_optional_profile_reference_is_not_a_required_dependency(monkeypatch):
    from siada.services.proactive import production_references as module
    monkeypatch.setattr(module, "memory_references", lambda: {"user": ["A reading preference"]})
    async def profile():
        return "Optional profile context"
    assert (await production_references(profile))["profile"] == "Optional profile context"
    async def unavailable():
        raise RuntimeError("Unavailable optional adapter")
    result = await production_references(unavailable)
    assert "profile" not in result and result["memory"] == {"user": ["A reading preference"]}